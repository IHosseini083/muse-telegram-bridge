"""Hardened Telegram Bot API HTTP client.

Security invariants:
- Bot token NEVER touches disk or code: interpolated from dynamic_credentials surrogate
  into the URL path UNESCAPED (percent-encoding ':' breaks Telegram with 404).
- HTTP redirects are strictly refused so a redirect can never leak the credential URL.
- Hard owner-only firewall: EVERY method carrying `chat_id` or `from_chat_id` is checked
  against `StateStore.is_chat_allowed` before any network I/O.
- Error messages and logs are scrubbed so credential surrogates never leak.
"""

from __future__ import annotations

import importlib
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from telegram_bridge.config import (
    DEFAULT_CONNECTOR_BIN_DIR,
    SEND_METHODS,
    BridgeConfig,
    validate_api_host,
)
from telegram_bridge.errors import (
    ERROR_POLICIES,
    CircuitBreaker,
    ErrorClass,
    SecurityError,
    TransportError,
    ValidationError,
    classify_api_error,
    classify_exception,
    compute_backoff_s,
)
from telegram_bridge.logging_utils import (
    contains_secret_in_outbound,
    get_logger,
    log_event,
    scrub_secrets,
)
from telegram_bridge.presentation.html_render import strip_html
from telegram_bridge.presentation.keyboards import strip_keyboard_styles
from telegram_bridge.presentation.rich_render import rich_to_plain_text
from telegram_bridge.state.locking import set_private_mode
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, CredentialProvider
from telegram_bridge.tz import is_in_clock_window, resolve_owner_timezone

_DOWNLOAD_CHUNK_SIZE = 64 * 1024
_LOGGER = get_logger("telegram_bridge.transport")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP redirects so authenticated URLs can never be forwarded."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise SecurityError("HTTP redirect refused on authenticated Telegram request")


class DynamicCredentialProvider:
    """Loads egress credential surrogates from Muse's dynamic_credentials module."""

    def __init__(self, connector_bin_dir: str = DEFAULT_CONNECTOR_BIN_DIR) -> None:
        self._connector_bin_dir = connector_bin_dir
        self._module: Any = None

    def _load(self) -> Any:
        if self._module is not None:
            return self._module
        if self._connector_bin_dir not in sys.path:
            sys.path.insert(0, self._connector_bin_dir)
        try:
            self._module = importlib.import_module("dynamic_credentials")
        except Exception as exc:
            log_event(
                _LOGGER,
                logging.ERROR,
                "api_error",
                method="dynamic_credentials",
                error_class=ErrorClass.AUTH.value,
                error=str(exc),
            )
            raise TransportError(f"dynamic_credentials unavailable: {exc}") from exc
        return self._module

    def get_surrogate(self, credential_id: str) -> str:
        mod = self._load()
        entry = mod.dynamic_credential_entry(credential_id)
        surrogate = str(entry["surrogate"]).strip()
        if not surrogate:
            raise TransportError("empty credential surrogate")
        return surrogate

    def read_json_response(self, response: Any) -> ApiResponse:
        mod = self._load()
        data = mod.read_json_response(response)
        if isinstance(data, dict):
            return data
        return {
            "ok": False,
            "error_class": ErrorClass.MALFORMED_UPDATE.value,
            "description": "non-object JSON response from Telegram",
        }


def is_quiet_time(
    settings: Mapping[str, Any],
    *,
    default_tz: str,
    now_dt: datetime | None = None,
) -> bool:
    """Return True if quiet hours are enabled and current local time falls in [from, to)."""
    if not settings.get("quiet"):
        return False
    quiet_from = str(settings.get("quiet_from") or "")
    quiet_to = str(settings.get("quiet_to") or "")
    tz, _tz_name, _err = resolve_owner_timezone(settings, default_tz)
    current = now_dt.astimezone(tz) if now_dt is not None else datetime.now(tz)
    return is_in_clock_window(current, quiet_from, quiet_to)


def sanitize_upload_filename(raw_name: str, fallback: str = "file.bin") -> str:
    """Strip path segments, quotes, and control characters from multipart filenames."""
    base = os.path.basename(raw_name.replace("\\", "/"))
    cleaned = re.sub(r'[\x00-\x1f\x7f"\\/;:]', "_", base).strip(" .")
    return cleaned[:120] if cleaned else fallback


def validate_telegram_file_path(file_path: str) -> str:
    """Validate Telegram getFile `file_path` against path traversal and URL injection."""
    if not file_path or file_path.startswith(("/", "\\")) or "://" in file_path:
        raise SecurityError("invalid Telegram file_path")
    parts = file_path.replace("\\", "/").split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise SecurityError("path traversal detected in Telegram file_path")
    if any(ord(ch) < 32 or ch.isspace() for ch in file_path):
        raise SecurityError("control characters in Telegram file_path")
    return "/".join(parts)


def _extract_reply_to_message_id(payload: Mapping[str, Any]) -> int | None:
    reply_params = payload.get("reply_parameters")
    if isinstance(reply_params, Mapping):
        mid = reply_params.get("message_id")
        if isinstance(mid, int) and not isinstance(mid, bool) and mid > 0:
            return mid
    mid = payload.get("reply_to_message_id")
    if isinstance(mid, int) and not isinstance(mid, bool) and mid > 0:
        return mid
    return None


@dataclass(frozen=True, slots=True)
class MethodSchema:
    """Strict payload schema for one allowlisted Telegram Bot API method."""

    required: frozenset[str] = frozenset()
    fields: Mapping[str, str] = ()  # type: ignore[assignment]
    one_of: tuple[tuple[str, ...], ...] = ()
    require_message_id_with_chat_id: bool = False


_COMMON_SEND_FIELDS: dict[str, str] = {
    "chat_id": "chat_id",
    "message_thread_id": "int",
    "disable_notification": "bool",
    "reply_parameters": "mapping",
    "reply_to_message_id": "int",
    "reply_markup": "mapping",
    "protect_content": "bool",
}

_COMMON_MEDIA_FIELDS: dict[str, str] = {
    **_COMMON_SEND_FIELDS,
    "caption": "str",
    "parse_mode": "str",
}

ALLOWED_API_METHODS: dict[str, MethodSchema] = {
    "answerCallbackQuery": MethodSchema(
        required=frozenset({"callback_query_id"}),
        fields={
            "callback_query_id": "str",
            "text": "str",
            "show_alert": "bool",
            "url": "str",
            "cache_time": "int",
        },
    ),
    "answerInlineQuery": MethodSchema(
        required=frozenset({"inline_query_id", "results"}),
        fields={
            "inline_query_id": "str",
            "results": "seq",
            "cache_time": "int",
            "is_personal": "bool",
            "next_offset": "str",
            "button": "mapping",
        },
    ),
    "copyMessage": MethodSchema(
        required=frozenset({"chat_id", "from_chat_id", "message_id"}),
        fields={
            **_COMMON_MEDIA_FIELDS,
            "from_chat_id": "chat_id",
            "message_id": "int",
        },
    ),
    "createForumTopic": MethodSchema(
        required=frozenset({"chat_id", "name"}),
        fields={
            "chat_id": "chat_id",
            "name": "str",
            "icon_color": "int",
            "icon_custom_emoji_id": "str",
        },
    ),
    "deleteEphemeralMessage": MethodSchema(
        required=frozenset({"chat_id", "receiver_user_id", "ephemeral_message_id"}),
        fields={
            "chat_id": "chat_id",
            "receiver_user_id": "int",
            "ephemeral_message_id": "int",
        },
    ),
    "deleteMessage": MethodSchema(
        required=frozenset({"chat_id", "message_id"}),
        fields={"chat_id": "chat_id", "message_id": "int"},
    ),
    "deleteWebhook": MethodSchema(
        fields={"drop_pending_updates": "bool"},
    ),
    "editEphemeralMessageText": MethodSchema(
        required=frozenset({"chat_id", "receiver_user_id", "ephemeral_message_id"}),
        one_of=(("text", "rich_message"),),
        fields={
            "chat_id": "chat_id",
            "receiver_user_id": "int",
            "ephemeral_message_id": "int",
            "text": "str",
            "rich_message": "mapping",
            "parse_mode": "str",
            "reply_markup": "mapping",
        },
    ),
    "editForumTopic": MethodSchema(
        required=frozenset({"chat_id", "message_thread_id"}),
        fields={
            "chat_id": "chat_id",
            "message_thread_id": "int",
            "name": "str",
            "icon_custom_emoji_id": "str",
        },
    ),
    "editMessageCaption": MethodSchema(
        one_of=(("chat_id", "inline_message_id"),),
        require_message_id_with_chat_id=True,
        fields={
            "chat_id": "chat_id",
            "message_id": "int",
            "inline_message_id": "str",
            "caption": "str",
            "parse_mode": "str",
            "reply_markup": "mapping",
            "show_caption_above_media": "bool",
        },
    ),
    "editMessageReplyMarkup": MethodSchema(
        one_of=(("chat_id", "inline_message_id"),),
        require_message_id_with_chat_id=True,
        fields={
            "chat_id": "chat_id",
            "message_id": "int",
            "inline_message_id": "str",
            "reply_markup": "mapping",
        },
    ),
    "editMessageText": MethodSchema(
        one_of=(("chat_id", "inline_message_id"), ("text", "rich_message")),
        require_message_id_with_chat_id=True,
        fields={
            "chat_id": "chat_id",
            "message_id": "int",
            "inline_message_id": "str",
            "text": "str",
            "rich_message": "mapping",
            "parse_mode": "str",
            "reply_markup": "mapping",
            "link_preview_options": "mapping",
        },
    ),
    "forwardMessage": MethodSchema(
        required=frozenset({"chat_id", "from_chat_id", "message_id"}),
        fields={
            "chat_id": "chat_id",
            "from_chat_id": "chat_id",
            "message_id": "int",
            "message_thread_id": "int",
            "disable_notification": "bool",
            "protect_content": "bool",
        },
    ),
    "getChat": MethodSchema(
        required=frozenset({"chat_id"}),
        fields={"chat_id": "chat_id"},
    ),
    "getFile": MethodSchema(
        required=frozenset({"file_id"}),
        fields={"file_id": "str"},
    ),
    "getMe": MethodSchema(fields={}),
    "getMyCommands": MethodSchema(
        fields={"scope": "mapping", "language_code": "str"},
    ),
    "getUpdates": MethodSchema(
        fields={
            "offset": "int",
            "limit": "int",
            "timeout": "int",
            "allowed_updates": "seq",
        },
    ),
    "sendAnimation": MethodSchema(
        required=frozenset({"chat_id", "animation"}),
        fields={
            **_COMMON_MEDIA_FIELDS,
            "animation": "str",
            "has_spoiler": "bool",
            "show_caption_above_media": "bool",
            "duration": "int",
            "width": "int",
            "height": "int",
        },
    ),
    "sendChatAction": MethodSchema(
        required=frozenset({"chat_id", "action"}),
        fields={"chat_id": "chat_id", "action": "str", "message_thread_id": "int"},
    ),
    "sendDocument": MethodSchema(
        required=frozenset({"chat_id", "document"}),
        fields={
            **_COMMON_MEDIA_FIELDS,
            "document": "str",
            "disable_content_type_detection": "bool",
        },
    ),
    "sendMediaGroup": MethodSchema(
        required=frozenset({"chat_id", "media"}),
        fields={
            "chat_id": "chat_id",
            "media": "seq",
            "message_thread_id": "int",
            "disable_notification": "bool",
            "reply_parameters": "mapping",
            "reply_to_message_id": "int",
            "protect_content": "bool",
        },
    ),
    "sendMessage": MethodSchema(
        required=frozenset({"chat_id", "text"}),
        fields={
            **_COMMON_SEND_FIELDS,
            "text": "str",
            "parse_mode": "str",
            "link_preview_options": "mapping",
            "message_effect_id": "str",
            "ephemeral_message_parameters": "mapping",
        },
    ),
    "sendMessageDraft": MethodSchema(
        required=frozenset({"chat_id", "draft_id", "text"}),
        fields={
            "chat_id": "chat_id",
            "draft_id": "int",
            "text": "str",
            "message_thread_id": "int",
            "parse_mode": "str",
            "can_stop": "bool",
            "keep_on_stop": "bool",
        },
    ),
    "sendPhoto": MethodSchema(
        required=frozenset({"chat_id", "photo"}),
        fields={
            **_COMMON_MEDIA_FIELDS,
            "photo": "str",
            "has_spoiler": "bool",
            "show_caption_above_media": "bool",
        },
    ),
    "sendPoll": MethodSchema(
        required=frozenset({"chat_id", "question", "options"}),
        fields={
            **_COMMON_SEND_FIELDS,
            "question": "str",
            "options": "seq",
            "is_anonymous": "bool",
            "type": "str",
            "allows_multiple_answers": "bool",
            "correct_option_id": "int",
            "explanation": "str",
            "explanation_parse_mode": "str",
            "open_period": "int",
            "close_date": "int",
            "is_closed": "bool",
        },
    ),
    "sendRichMessage": MethodSchema(
        required=frozenset({"chat_id", "rich_message"}),
        fields={
            **_COMMON_SEND_FIELDS,
            "rich_message": "mapping",
            "message_effect_id": "str",
            "ephemeral_message_parameters": "mapping",
        },
    ),
    "sendRichMessageDraft": MethodSchema(
        required=frozenset({"chat_id", "draft_id", "rich_message"}),
        fields={
            "chat_id": "chat_id",
            "draft_id": "int",
            "rich_message": "mapping",
            "message_thread_id": "int",
            "can_stop": "bool",
            "keep_on_stop": "bool",
        },
    ),
    "sendVideo": MethodSchema(
        required=frozenset({"chat_id", "video"}),
        fields={
            **_COMMON_MEDIA_FIELDS,
            "video": "str",
            "has_spoiler": "bool",
            "show_caption_above_media": "bool",
            "supports_streaming": "bool",
            "duration": "int",
            "width": "int",
            "height": "int",
        },
    ),
    "sendWidget": MethodSchema(
        required=frozenset({"chat_id", "html"}),
        fields={
            **_COMMON_SEND_FIELDS,
            "html": "str",
            "chat_data": "str",
        },
    ),
    "setChatMenuButton": MethodSchema(
        fields={"chat_id": "chat_id", "menu_button": "mapping"},
    ),
    "setMessageReaction": MethodSchema(
        required=frozenset({"chat_id", "message_id"}),
        fields={
            "chat_id": "chat_id",
            "message_id": "int",
            "reaction": "seq",
            "is_big": "bool",
        },
    ),
    "setMyCommands": MethodSchema(
        required=frozenset({"commands"}),
        fields={"commands": "seq", "scope": "mapping", "language_code": "str"},
    ),
    "setMyDescription": MethodSchema(
        fields={"description": "str", "language_code": "str"},
    ),
    "setMySettings": MethodSchema(
        fields={
            "supports_inline_queries": "bool",
            "inline_query_placeholder": "str",
            "can_join_groups": "bool",
            "can_read_all_group_messages": "bool",
            "has_topics_enabled": "bool",
            "has_topic_sidebar": "bool",
            "allows_users_to_create_topics": "bool",
        },
    ),
    "setMyShortDescription": MethodSchema(
        fields={"short_description": "str", "language_code": "str"},
    ),
}


def _matches_field_type(value: Any, expected: str) -> bool:
    if expected == "chat_id":
        return (isinstance(value, int) and not isinstance(value, bool)) or isinstance(value, str)
    if expected == "int":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "str":
        return isinstance(value, str)
    if expected == "bool":
        return isinstance(value, bool)
    if expected == "mapping":
        return isinstance(value, Mapping)
    if expected == "seq":
        return isinstance(value, (list, tuple))
    return False


def validate_api_method_payload(
    method: str,
    payload: Mapping[str, Any],
    *,
    upload_field: str | None = None,
) -> str | None:
    """Validate Telegram API method name and payload keys/types before any HTTP call."""
    schema = ALLOWED_API_METHODS.get(method)
    if schema is None:
        return f"API method not allowed: {method}"

    if upload_field is not None and upload_field not in schema.fields:
        return f"unexpected upload field {upload_field!r} for {method}"

    unknown = sorted(k for k in payload if k not in schema.fields)
    if unknown:
        return f"unexpected payload field(s) for {method}: {', '.join(unknown)}"

    missing = sorted(
        k for k in schema.required if k != upload_field and (k not in payload or payload[k] is None)
    )
    if missing:
        return f"missing required field(s) for {method}: {', '.join(missing)}"

    for group in schema.one_of:
        if not any(k in payload and payload[k] is not None for k in group):
            return f"{method} requires one of: {', '.join(group)}"

    if (
        schema.require_message_id_with_chat_id
        and "chat_id" in payload
        and payload.get("message_id") is None
        and payload.get("inline_message_id") is None
    ):
        return f"{method} requires message_id when chat_id is provided"

    for key, value in payload.items():
        if value is None:
            continue
        expected = schema.fields[key]
        if not _matches_field_type(value, expected):
            return f"invalid type for {method}.{key}: expected {expected}"

    return None


class TelegramClient:
    """Production Telegram Bot API transport with firewall, retries, circuit breaker, and logs."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        credentials: CredentialProvider | None = None,
        *,
        sleep_fn: Any = time.sleep,
        metrics: MetricsStore | None = None,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.credentials: CredentialProvider = credentials or DynamicCredentialProvider()
        self._sleep = sleep_fn
        self._opener = urllib.request.build_opener(_NoRedirectHandler())
        self.metrics = metrics
        self.breaker = breaker or CircuitBreaker()

    def _build_url(self, method_or_path: str, *, is_file: bool = False) -> str:
        # CRITICAL: Surrogate MUST be interpolated unescaped (encoding ':' causes 404).
        host = validate_api_host(self.config.api_host, self.config.allowed_api_hosts)
        surrogate = self.credentials.get_surrogate(self.config.credential_id)
        prefix = "file/" if is_file else ""
        return f"https://{host}/{prefix}bot{surrogate}/{method_or_path}"

    def _make_https_request(
        self,
        url: str,
        *,
        data: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        method: str = "POST",
    ) -> urllib.request.Request:
        if not url.startswith("https://"):
            raise SecurityError("only https Telegram Bot API URLs are permitted")
        return urllib.request.Request(  # noqa: S310 - scheme strictly verified above
            url,
            data=data,
            headers=dict(headers or {}),
            method=method,
        )

    def _is_owner_only_ephemeral(self, payload: Mapping[str, Any]) -> bool:
        ephem = payload.get("ephemeral_message_parameters")
        if not isinstance(ephem, Mapping):
            return False
        recv = ephem.get("receiver_user_id")
        return (
            self.config.is_owner_configured
            and not isinstance(recv, bool)
            and str(recv) == str(self.config.owner_id)
        )

    def _check_secret_guard(
        self,
        method: str,
        payload: Mapping[str, Any],
        *,
        filenames: Sequence[str] = (),
    ) -> ApiResponse | None:
        if contains_secret_in_outbound(method, payload, filenames=filenames):
            log_event(_LOGGER, logging.WARNING, "secret_blocked", surface=f"transport:{method}")
            return {
                "ok": False,
                "secret_blocked": True,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": "outbound content blocked by secret policy",
            }
        return None

    def _check_chat_guard(self, method: str, payload: Mapping[str, Any]) -> ApiResponse | None:
        has_chat = "chat_id" in payload
        has_from = "from_chat_id" in payload
        reply_to = _extract_reply_to_message_id(payload) if method in SEND_METHODS else None
        ok, reason = self.store.verify_outbound_chat(
            payload.get("chat_id"),
            from_chat_id=payload.get("from_chat_id"),
            has_chat_id=has_chat,
            has_from_chat_id=has_from,
            require_group_reply_to=reply_to,
            check_group_reply=(method in SEND_METHODS and has_chat),
            owner_only_ephemeral=self._is_owner_only_ephemeral(payload),
        )
        if ok:
            return None
        if reason in ("chat_id", "from_chat_id"):
            return {
                "ok": False,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": f"{reason} not allowed (owner-only bridge)",
            }
        log_event(
            _LOGGER,
            logging.WARNING,
            "group_reply_unbound",
            method=method,
            chat_id=payload.get("chat_id"),
            reply_to=reply_to,
        )
        return {
            "ok": False,
            "error_class": ErrorClass.FORBIDDEN.value,
            "description": "group reply must bind to an active owner invocation",
        }

    def _record_error_outcome(self, method: str, res: ApiResponse) -> ApiResponse:
        if res.get("ok"):
            if self.breaker.record_success():
                log_event(_LOGGER, logging.INFO, "circuit_closed", method=method)
            return res

        err_class = classify_api_error(res)
        enriched: ApiResponse = {**res, "error_class": err_class.value}
        if self.metrics is not None:
            self.metrics.inc_labeled("api_errors", err_class.value)
        policy = ERROR_POLICIES[err_class]
        if policy.circuit_break and method != "getUpdates":
            if self.breaker.record_failure():
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "circuit_open",
                    method=method,
                    error_class=err_class.value,
                    cooldown_s=round(self.breaker.remaining_cooldown_s(), 1),
                )
        elif not policy.circuit_break and method != "getUpdates" and self.breaker.record_success():
            log_event(_LOGGER, logging.INFO, "circuit_closed", method=method)
        log_level = (
            logging.DEBUG
            if method == "getUpdates" and err_class == ErrorClass.NETWORK_TIMEOUT
            else logging.WARNING
        )
        log_event(
            _LOGGER,
            log_level,
            "api_error",
            method=method,
            error_class=err_class.value,
            error_code=enriched.get("error_code"),
            description=str(enriched.get("description") or "")[:200],
        )
        return enriched

    def _raw_json_call(self, method: str, payload: Mapping[str, Any], timeout: int) -> ApiResponse:
        guard_error = self._check_chat_guard(method, payload)
        if guard_error is not None:
            return guard_error
        try:
            url = self._build_url(method)
        except Exception as exc:
            err_class = classify_exception(exc)
            log_event(
                _LOGGER,
                logging.ERROR,
                "api_error",
                method=method,
                error_class=err_class.value,
                error=str(exc),
                exc_info=True,
            )
            return {
                "ok": False,
                "error_class": err_class.value,
                "description": scrub_secrets(f"{type(exc).__name__}: {exc}"),
            }
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = self._make_https_request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return self._execute_json_request(req, timeout, method=method)

    def _execute_json_request(
        self, req: urllib.request.Request, timeout: int, *, method: str = "request"
    ) -> ApiResponse:
        try:
            with self._opener.open(req, timeout=timeout) as response:
                return self.credentials.read_json_response(response)
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", errors="replace")
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    if "description" in parsed and isinstance(parsed["description"], str):
                        parsed["description"] = scrub_secrets(parsed["description"])
                    parsed.setdefault("error_code", exc.code)
                    parsed["error_class"] = classify_api_error(parsed).value
                    return parsed
            except (OSError, json.JSONDecodeError, ValueError):
                pass
            err_class = classify_api_error({"error_code": exc.code, "description": str(exc.reason)})
            return {
                "ok": False,
                "error_code": exc.code,
                "error_class": err_class.value,
                "description": scrub_secrets(f"HTTP {exc.code}: {exc.reason}"),
            }
        except Exception as exc:
            err_class = classify_exception(exc)
            return {
                "ok": False,
                "error_class": err_class.value,
                "description": scrub_secrets(f"{type(exc).__name__}: {exc}"),
            }

    def _maybe_retry_transient(
        self,
        method: str,
        res: ApiResponse,
        retry_call: Callable[[], ApiResponse],
    ) -> ApiResponse:
        if not self.config.cli_mode or res.get("ok"):
            return res
        for attempt in range(self.config.timing.retry_429_max_attempts):
            err_class = classify_api_error(res)
            policy = ERROR_POLICIES[err_class]
            if not policy.retryable:
                break
            params = res.get("parameters")
            retry_after_raw = params.get("retry_after") if isinstance(params, dict) else None
            retry_after: float | None = None
            if retry_after_raw is not None:
                try:
                    retry_after = float(retry_after_raw)
                except (TypeError, ValueError):
                    retry_after = None
            elif err_class == ErrorClass.RATE_LIMIT:
                break
            delay = compute_backoff_s(
                attempt,
                policy.backoff_base_s,
                float(self.config.timing.retry_429_cap_s),
                retry_after=retry_after,
            )
            log_event(
                _LOGGER,
                logging.INFO,
                "api_retry",
                method=method,
                attempt=attempt + 1,
                delay_s=round(delay, 2),
                error_class=err_class.value,
            )
            self._sleep(delay)
            res = retry_call()
            if res.get("ok"):
                break
        return res

    def _apply_quiet_hours(self, method: str, payload: dict[str, Any]) -> None:
        if method not in SEND_METHODS:
            return
        if str(payload.get("chat_id")) != str(self.config.owner_id):
            return
        if "disable_notification" in payload:
            return
        if is_quiet_time(self.store.get_settings(), default_tz=self.config.timezone):
            payload["disable_notification"] = True

    def _check_breaker_gate(self, method: str) -> ApiResponse | None:
        if method == "getUpdates" or self.breaker.allow_request():
            return None
        rem = round(self.breaker.remaining_cooldown_s(), 1)
        log_event(
            _LOGGER,
            logging.WARNING,
            "api_error",
            method=method,
            error_class=ErrorClass.TELEGRAM_5XX.value,
            circuit_open=True,
            remaining_s=rem,
        )
        return {
            "ok": False,
            "error_class": ErrorClass.TELEGRAM_5XX.value,
            "description": f"Telegram circuit breaker open ({rem}s remaining)",
        }

    def call(
        self,
        method: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: int | None = None,
        no_log: bool = False,
    ) -> ApiResponse:
        body: dict[str, Any] = dict(payload or {})
        if method not in ALLOWED_API_METHODS:
            log_event(_LOGGER, logging.WARNING, "api_method_blocked", method=method)
            return {
                "ok": False,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": f"API method not allowed: {method}",
            }
        guard_error = self._check_chat_guard(method, body)
        if guard_error is not None:
            return guard_error

        schema_error = validate_api_method_payload(method, body)
        if schema_error is not None:
            log_event(
                _LOGGER,
                logging.WARNING,
                "api_schema_rejected",
                method=method,
                reason=schema_error,
            )
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": schema_error,
            }

        secret_error = self._check_secret_guard(method, body)
        if secret_error is not None:
            return secret_error

        gate_error = self._check_breaker_gate(method)
        if gate_error is not None:
            return gate_error

        self._apply_quiet_hours(method, body)
        effective_timeout = timeout if timeout is not None else self.config.timing.http_timeout_s

        recorded = False
        try:
            res = self._raw_json_call(method, body, effective_timeout)
            res = self._maybe_retry_transient(
                method, res, lambda: self._raw_json_call(method, body, effective_timeout)
            )

            # Graceful degradation for (may vary) inline button `style` / `icon_custom_emoji_id`.
            if (
                not res.get("ok")
                and isinstance(body.get("reply_markup"), Mapping)
                and _is_style_rejection(res)
            ):
                body["reply_markup"] = strip_keyboard_styles(body["reply_markup"])
                res = self._raw_json_call(method, body, effective_timeout)

            res = self._record_error_outcome(method, res)
            recorded = True
            self._after(method, body, res, no_log=no_log)
            return res
        finally:
            if not recorded and method != "getUpdates":
                self.breaker.release_probe()

    def upload_file(
        self,
        method: str,
        chat_id: int | str,
        field_name: str,
        file_path: Path,
        fields: Mapping[str, Any] | None = None,
        *,
        no_log: bool = False,
    ) -> ApiResponse:
        upload_payload = {**(fields or {}), "chat_id": chat_id}
        if method not in ALLOWED_API_METHODS:
            log_event(_LOGGER, logging.WARNING, "api_method_blocked", method=method)
            return {
                "ok": False,
                "error_class": ErrorClass.FORBIDDEN.value,
                "description": f"API method not allowed: {method}",
            }
        guard_error = self._check_chat_guard(method, upload_payload)
        if guard_error is not None:
            return guard_error
        schema_error = validate_api_method_payload(method, upload_payload, upload_field=field_name)
        if schema_error is not None:
            log_event(
                _LOGGER,
                logging.WARNING,
                "api_schema_rejected",
                method=method,
                reason=schema_error,
            )
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": schema_error,
            }
        safe_name = sanitize_upload_filename(file_path.name)
        secret_error = self._check_secret_guard(
            method,
            upload_payload,
            filenames=(file_path.name, safe_name),
        )
        if secret_error is not None:
            return secret_error
        try:
            self._validate_upload_size(file_path)
            raw_bytes = file_path.read_bytes()
        except ValidationError as exc:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": str(exc),
            }
        except OSError as exc:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": f"cannot read file: {exc}",
            }

        all_fields: dict[str, Any] = dict(fields or {})
        all_fields["chat_id"] = chat_id
        self._apply_quiet_hours(method, all_fields)

        boundary, body = _encode_multipart(all_fields, [(field_name, safe_name, raw_bytes)])

        def _send() -> ApiResponse:
            recheck_err = self._check_chat_guard(method, all_fields)
            if recheck_err is not None:
                return recheck_err
            try:
                url = self._build_url(method)
            except Exception as exc:
                err_class = classify_exception(exc)
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "api_error",
                    method=method,
                    error_class=err_class.value,
                    error=str(exc),
                    exc_info=True,
                )
                return {
                    "ok": False,
                    "error_class": err_class.value,
                    "description": scrub_secrets(f"{type(exc).__name__}: {exc}"),
                }
            req = self._make_https_request(
                url,
                data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                method="POST",
            )
            return self._execute_json_request(
                req, self.config.timing.upload_timeout_s, method=method
            )

        gate_error = self._check_breaker_gate(method)
        if gate_error is not None:
            return gate_error

        recorded = False
        try:
            res = _send()
            res = self._maybe_retry_transient(method, res, _send)
            res = self._record_error_outcome(method, res)
            recorded = True
            self._after(method, all_fields, res, no_log=no_log)
            return res
        finally:
            if not recorded:
                self.breaker.release_probe()

    def upload_album(
        self,
        chat_id: int | str,
        media: Sequence[Mapping[str, Any]],
        file_paths: Sequence[Path],
        extra_fields: Mapping[str, Any] | None = None,
        *,
        no_log: bool = False,
    ) -> ApiResponse:
        album_payload = {**(extra_fields or {}), "chat_id": chat_id, "media": list(media)}
        guard_error = self._check_chat_guard(
            "sendMediaGroup", {**(extra_fields or {}), "chat_id": chat_id}
        )
        if guard_error is not None:
            return guard_error
        schema_error = validate_api_method_payload("sendMediaGroup", album_payload)
        if schema_error is not None:
            log_event(
                _LOGGER,
                logging.WARNING,
                "api_schema_rejected",
                method="sendMediaGroup",
                reason=schema_error,
            )
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": schema_error,
            }
        raw_names = [fp.name for fp in file_paths]
        safe_names = [sanitize_upload_filename(fp.name) for fp in file_paths]
        secret_error = self._check_secret_guard(
            "sendMediaGroup",
            album_payload,
            filenames=raw_names + safe_names,
        )
        if secret_error is not None:
            return secret_error
        if not file_paths:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "album requires at least one file",
            }
        if len(file_paths) > self.config.limits.album_max_items:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": f"album exceeds max {self.config.limits.album_max_items} items",
            }

        files_payload: list[tuple[str, str, bytes]] = []
        total_bytes = 0
        for idx, fpath in enumerate(file_paths):
            try:
                size = self._validate_upload_size(fpath)
                total_bytes += size
                if total_bytes > self.config.limits.upload_max_bytes:
                    return {
                        "ok": False,
                        "error_class": ErrorClass.USER_INPUT.value,
                        "description": "album total size exceeds 50 MB upload limit",
                    }
                safe = sanitize_upload_filename(fpath.name)
                files_payload.append((f"f{idx}", safe, fpath.read_bytes()))
            except ValidationError as exc:
                return {
                    "ok": False,
                    "error_class": ErrorClass.USER_INPUT.value,
                    "description": str(exc),
                }
            except OSError as exc:
                return {
                    "ok": False,
                    "error_class": ErrorClass.USER_INPUT.value,
                    "description": f"cannot read file: {exc}",
                }

        all_fields: dict[str, Any] = dict(extra_fields or {})
        all_fields["chat_id"] = chat_id
        all_fields["media"] = list(media)
        self._apply_quiet_hours("sendMediaGroup", all_fields)

        boundary, body = _encode_multipart(all_fields, files_payload)

        def _send() -> ApiResponse:
            recheck_err = self._check_chat_guard("sendMediaGroup", all_fields)
            if recheck_err is not None:
                return recheck_err
            try:
                url = self._build_url("sendMediaGroup")
            except Exception as exc:
                err_class = classify_exception(exc)
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "api_error",
                    method="sendMediaGroup",
                    error_class=err_class.value,
                    error=str(exc),
                    exc_info=True,
                )
                return {
                    "ok": False,
                    "error_class": err_class.value,
                    "description": scrub_secrets(f"{type(exc).__name__}: {exc}"),
                }
            req = self._make_https_request(
                url,
                data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                method="POST",
            )
            return self._execute_json_request(
                req, self.config.timing.upload_timeout_s, method="sendMediaGroup"
            )

        gate_error = self._check_breaker_gate("sendMediaGroup")
        if gate_error is not None:
            return gate_error

        recorded = False
        try:
            res = _send()
            res = self._maybe_retry_transient("sendMediaGroup", res, _send)
            res = self._record_error_outcome("sendMediaGroup", res)
            recorded = True
            self._after("sendMediaGroup", all_fields, res, no_log=no_log)
            return res
        finally:
            if not recorded:
                self.breaker.release_probe()

    def download_file(self, file_id: str, out_path: Path) -> ApiResponse:
        res = self.call("getFile", {"file_id": file_id}, no_log=True)
        if not res.get("ok"):
            return res
        result = res.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("file_path"), str):
            return {
                "ok": False,
                "error_class": ErrorClass.MALFORMED_UPDATE.value,
                "description": "getFile returned no file_path",
            }
        file_size = result.get("file_size")
        if isinstance(file_size, int) and file_size > self.config.limits.download_max_bytes:
            return {
                "ok": False,
                "error_class": ErrorClass.USER_INPUT.value,
                "description": "file exceeds 20 MB Telegram download limit",
            }
        try:
            remote_path = validate_telegram_file_path(result["file_path"])
            url = self._build_url(remote_path, is_file=True)
        except Exception as exc:
            err_class = classify_exception(exc)
            log_event(
                _LOGGER,
                logging.WARNING,
                "api_error",
                method="download_file",
                error_class=err_class.value,
                error=str(exc),
                exc_info=True,
            )
            return {
                "ok": False,
                "error_class": err_class.value,
                "description": scrub_secrets(f"{type(exc).__name__}: {exc}"),
            }

        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(f"{out_path}.tmp.{os.getpid()}.{threading.get_ident()}")
        total = 0
        try:
            req = self._make_https_request(url, method="GET")
            dl_timeout = self.config.timing.download_timeout_s
            with self._opener.open(req, timeout=dl_timeout) as resp, open(tmp, "wb") as out_handle:
                while True:
                    chunk = resp.read(_DOWNLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > self.config.limits.download_max_bytes:
                        raise ValidationError("downloaded file exceeds 20 MB limit")
                    out_handle.write(chunk)
                out_handle.flush()
                os.fsync(out_handle.fileno())
            set_private_mode(tmp, 0o600)
            os.replace(tmp, out_path)
            set_private_mode(out_path, 0o600)
            return {"ok": True, "path": str(out_path), "bytes": total}
        except Exception as exc:
            with suppress(OSError):
                if tmp.exists():
                    tmp.unlink()
            err_class = classify_exception(exc)
            log_event(
                _LOGGER,
                logging.WARNING,
                "api_error",
                method="download_file",
                error_class=err_class.value,
                error=str(exc),
                exc_info=True,
            )
            return {
                "ok": False,
                "error_class": err_class.value,
                "description": scrub_secrets(f"{type(exc).__name__}: {exc}"),
            }

    def _validate_upload_size(self, file_path: Path) -> int:
        if not file_path.is_file():
            raise ValidationError(f"file not found: {file_path.name}")
        size = file_path.stat().st_size
        if size > self.config.limits.upload_max_bytes:
            limit_mb = self.config.limits.upload_max_bytes // (1024 * 1024)
            raise ValidationError(f"file exceeds {limit_mb} MB upload limit")
        return size

    def _after(
        self,
        method: str,
        payload: Mapping[str, Any],
        res: ApiResponse,
        *,
        no_log: bool = False,
    ) -> None:
        if not res.get("ok"):
            return
        result = res.get("result")
        msgs: list[dict[str, Any]]
        if isinstance(result, list):
            msgs = [m for m in result if isinstance(m, dict)]
        elif isinstance(result, dict):
            msgs = [result]
        else:
            msgs = []

        sent: list[dict[str, Any]] = []
        hist: list[dict[str, Any]] = []
        sent_files: list[dict[str, Any]] = []
        now = time.time()

        for msg in msgs:
            mid = msg.get("message_id")
            if not isinstance(mid, int):
                continue
            chat_obj = msg.get("chat")
            chat_id = (
                chat_obj.get("id")
                if isinstance(chat_obj, dict) and "id" in chat_obj
                else payload.get("chat_id")
            )
            thread_id = msg.get("message_thread_id")
            sent.append({"ts": now, "chat_id": chat_id, "message_id": mid, "thread": thread_id})

            if str(chat_id) == str(self.config.owner_id) and isinstance(thread_id, int):
                self.store.record_thread(mid, thread_id)

            should_log = (
                self.config.cli_mode
                and not no_log
                and method in (SEND_METHODS | {"editMessageText"})
            )
            if should_log:
                text = (
                    msg.get("text")
                    or msg.get("caption")
                    or payload.get("text")
                    or payload.get("caption")
                    or ""
                )
                if not text and isinstance(payload.get("rich_message"), Mapping):
                    text = rich_to_plain_text(payload["rich_message"])
                if isinstance(text, str) and text:
                    hist.append(
                        {
                            "ts": now,
                            "role": "assistant",
                            "text": strip_html(text),
                            "thread": thread_id,
                            "chat_id": chat_id,
                            "message_id": mid,
                        }
                    )

            file_id: str | None = None
            kind: str | None = None
            for media_key in ("document", "video", "animation"):
                media_obj = msg.get(media_key)
                if isinstance(media_obj, dict) and media_obj.get("file_id"):
                    file_id = str(media_obj["file_id"])
                    kind = media_key
            photos = msg.get("photo")
            if isinstance(photos, list) and photos and isinstance(photos[-1], dict):
                pid = photos[-1].get("file_id")
                if pid:
                    file_id = str(pid)
                    kind = "photo"
            if file_id and kind:
                doc_obj = msg.get("document")
                file_name = (
                    str(doc_obj.get("file_name"))
                    if isinstance(doc_obj, dict) and doc_obj.get("file_name")
                    else kind
                )
                sent_files.append(
                    {
                        "ts": now,
                        "file_id": file_id,
                        "kind": kind,
                        "name": file_name,
                        "caption": strip_html(str(msg.get("caption") or ""))[:120],
                    }
                )

        if sent:
            self.store.append_jsonl_locked(self.store.paths.sent_msgs, sent)
        if hist:
            self.store.append_jsonl_locked(self.store.paths.history, hist)
        if sent_files:
            self.store.append_jsonl_locked(self.store.paths.sent_files, sent_files)

        if (
            self.config.cli_mode
            and method != "sendChatAction"
            and method in (SEND_METHODS | {"editMessageText", "editMessageCaption"})
        ):
            self.store.write_last_send(now)


def _is_style_rejection(res: ApiResponse) -> bool:
    desc = str(res.get("description") or "").lower()
    return any(
        token in desc
        for token in ("style", "icon_custom_emoji_id", "button_style", "custom emoji", "disabled")
    )


def _encode_multipart(
    fields: Mapping[str, Any],
    files: Sequence[tuple[str, str, bytes]],
) -> tuple[str, bytes]:
    boundary = f"----tgbridge{secrets.token_hex(12)}"
    chunks: list[bytes] = []
    for name, value in fields.items():
        if value is None:
            continue
        rendered = (
            json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else str(value)
        )
        part_hdr = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'
        chunks.append(f"{part_hdr}{rendered}\r\n".encode())
    for field_name, filename, content in files:
        chunks.append(
            (
                f'--{boundary}\r\nContent-Disposition: form-data; name="{field_name}"; '
                f'filename="{filename}"\r\nContent-Type: application/octet-stream\r\n\r\n'
            ).encode()
        )
        chunks.append(content)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return boundary, b"".join(chunks)
