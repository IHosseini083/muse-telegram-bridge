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
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram_bridge.config import (
    DEFAULT_CONNECTOR_BIN_DIR,
    SEND_METHODS,
    BridgeConfig,
)
from telegram_bridge.errors import SecurityError, TransportError, ValidationError
from telegram_bridge.logging_utils import scrub_secrets
from telegram_bridge.presentation.html_render import strip_html
from telegram_bridge.presentation.keyboards import strip_keyboard_styles
from telegram_bridge.presentation.rich_render import rich_to_plain_text
from telegram_bridge.state.locking import set_private_mode
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, CredentialProvider

_DOWNLOAD_CHUNK_SIZE = 64 * 1024
_HHMM_RE = re.compile(r"^\d{2}:\d{2}$")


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
        return {"ok": False, "description": "non-object JSON response from Telegram"}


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
    if not (_HHMM_RE.match(quiet_from) and _HHMM_RE.match(quiet_to)):
        return False
    if quiet_from == quiet_to:
        # Equal bounds mean an empty window rather than 24-hour mute.
        return False
    tz_name = str(settings.get("timezone") or default_tz)
    try:
        tz = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        try:
            tz = ZoneInfo(default_tz)
        except ZoneInfoNotFoundError:
            return False
    current = now_dt.astimezone(tz) if now_dt is not None else datetime.now(tz)
    now_hhmm = current.strftime("%H:%M")
    if quiet_from < quiet_to:
        return quiet_from <= now_hhmm < quiet_to
    return now_hhmm >= quiet_from or now_hhmm < quiet_to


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


class TelegramClient:
    """Production Telegram Bot API transport with firewall, retries, and state logging."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        credentials: CredentialProvider | None = None,
        *,
        sleep_fn: Any = time.sleep,
    ) -> None:
        self.config = config
        self.store = store
        self.credentials: CredentialProvider = credentials or DynamicCredentialProvider()
        self._sleep = sleep_fn
        self._opener = urllib.request.build_opener(_NoRedirectHandler())

    def _build_url(self, method_or_path: str, *, is_file: bool = False) -> str:
        # CRITICAL: Surrogate MUST be interpolated unescaped (encoding ':' causes 404).
        surrogate = self.credentials.get_surrogate(self.config.credential_id)
        prefix = "file/" if is_file else ""
        return f"https://{self.config.api_host}/{prefix}bot{surrogate}/{method_or_path}"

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

    def _check_chat_guard(self, payload: Mapping[str, Any]) -> ApiResponse | None:
        for key in ("chat_id", "from_chat_id"):
            if key in payload and not self.store.is_chat_allowed(payload[key]):
                return {"ok": False, "description": f"{key} not allowed (owner-only bridge)"}
        return None

    def _raw_json_call(self, method: str, payload: Mapping[str, Any], timeout: int) -> ApiResponse:
        try:
            url = self._build_url(method)
        except Exception as exc:
            return {"ok": False, "description": scrub_secrets(f"{type(exc).__name__}: {exc}")}
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = self._make_https_request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return self._execute_json_request(req, timeout)

    def _execute_json_request(self, req: urllib.request.Request, timeout: int) -> ApiResponse:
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
                    return parsed
            except (OSError, json.JSONDecodeError, ValueError):
                pass
            return {
                "ok": False,
                "error_code": exc.code,
                "description": scrub_secrets(f"HTTP {exc.code}: {exc.reason}"),
            }
        except Exception as exc:
            return {"ok": False, "description": scrub_secrets(f"{type(exc).__name__}: {exc}")}

    def _maybe_retry_429(
        self,
        res: ApiResponse,
        retry_call: Any,
    ) -> ApiResponse:
        if not self.config.cli_mode or res.get("ok"):
            return res
        for _ in range(self.config.timing.retry_429_max_attempts):
            params = res.get("parameters")
            retry_after = params.get("retry_after") if isinstance(params, dict) else None
            if retry_after is None:
                break
            try:
                delay = max(1, min(int(retry_after), self.config.timing.retry_429_cap_s))
            except (TypeError, ValueError):
                break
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

    def call(
        self,
        method: str,
        payload: Mapping[str, Any] | None = None,
        *,
        timeout: int | None = None,
        no_log: bool = False,
    ) -> ApiResponse:
        body: dict[str, Any] = dict(payload or {})
        guard_error = self._check_chat_guard(body)
        if guard_error is not None:
            return guard_error

        self._apply_quiet_hours(method, body)
        effective_timeout = timeout if timeout is not None else self.config.timing.http_timeout_s

        res = self._raw_json_call(method, body, effective_timeout)
        res = self._maybe_retry_429(
            res, lambda: self._raw_json_call(method, body, effective_timeout)
        )

        # Graceful degradation for (may vary) inline button `style` / `icon_custom_emoji_id`.
        if (
            not res.get("ok")
            and isinstance(body.get("reply_markup"), Mapping)
            and _is_style_rejection(res)
        ):
            body["reply_markup"] = strip_keyboard_styles(body["reply_markup"])
            res = self._raw_json_call(method, body, effective_timeout)

        self._after(method, body, res, no_log=no_log)
        return res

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
        if not self.store.is_chat_allowed(chat_id):
            return {"ok": False, "description": "chat_id not allowed (owner-only bridge)"}
        try:
            self._validate_upload_size(file_path)
            raw_bytes = file_path.read_bytes()
        except ValidationError as exc:
            return {"ok": False, "description": str(exc)}
        except OSError as exc:
            return {"ok": False, "description": f"cannot read file: {exc}"}

        all_fields: dict[str, Any] = dict(fields or {})
        all_fields["chat_id"] = chat_id
        self._apply_quiet_hours(method, all_fields)

        safe_name = sanitize_upload_filename(file_path.name)
        boundary, body = _encode_multipart(all_fields, [(field_name, safe_name, raw_bytes)])

        def _send() -> ApiResponse:
            try:
                url = self._build_url(method)
            except Exception as exc:
                return {"ok": False, "description": scrub_secrets(f"{type(exc).__name__}: {exc}")}
            req = self._make_https_request(
                url,
                data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                method="POST",
            )
            return self._execute_json_request(req, self.config.timing.upload_timeout_s)

        res = _send()
        res = self._maybe_retry_429(res, _send)
        self._after(method, all_fields, res, no_log=no_log)
        return res

    def upload_album(
        self,
        chat_id: int | str,
        media: Sequence[Mapping[str, Any]],
        file_paths: Sequence[Path],
        extra_fields: Mapping[str, Any] | None = None,
        *,
        no_log: bool = False,
    ) -> ApiResponse:
        if not self.store.is_chat_allowed(chat_id):
            return {"ok": False, "description": "chat_id not allowed (owner-only bridge)"}
        if not file_paths:
            return {"ok": False, "description": "album requires at least one file"}
        if len(file_paths) > self.config.limits.album_max_items:
            return {
                "ok": False,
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
                        "description": "album total size exceeds 50 MB upload limit",
                    }
                safe = sanitize_upload_filename(fpath.name)
                files_payload.append((f"f{idx}", safe, fpath.read_bytes()))
            except ValidationError as exc:
                return {"ok": False, "description": str(exc)}
            except OSError as exc:
                return {"ok": False, "description": f"cannot read file: {exc}"}

        all_fields: dict[str, Any] = dict(extra_fields or {})
        all_fields["chat_id"] = chat_id
        all_fields["media"] = list(media)
        self._apply_quiet_hours("sendMediaGroup", all_fields)

        boundary, body = _encode_multipart(all_fields, files_payload)

        def _send() -> ApiResponse:
            try:
                url = self._build_url("sendMediaGroup")
            except Exception as exc:
                return {"ok": False, "description": scrub_secrets(f"{type(exc).__name__}: {exc}")}
            req = self._make_https_request(
                url,
                data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                method="POST",
            )
            return self._execute_json_request(req, self.config.timing.upload_timeout_s)

        res = _send()
        res = self._maybe_retry_429(res, _send)
        self._after("sendMediaGroup", all_fields, res, no_log=no_log)
        return res

    def download_file(self, file_id: str, out_path: Path) -> ApiResponse:
        res = self.call("getFile", {"file_id": file_id}, no_log=True)
        if not res.get("ok"):
            return res
        result = res.get("result")
        if not isinstance(result, dict) or not isinstance(result.get("file_path"), str):
            return {"ok": False, "description": "getFile returned no file_path"}
        file_size = result.get("file_size")
        if isinstance(file_size, int) and file_size > self.config.limits.download_max_bytes:
            return {"ok": False, "description": "file exceeds 20 MB Telegram download limit"}
        try:
            remote_path = validate_telegram_file_path(result["file_path"])
            url = self._build_url(remote_path, is_file=True)
        except Exception as exc:
            return {"ok": False, "description": scrub_secrets(f"{type(exc).__name__}: {exc}")}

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
            return {"ok": False, "description": scrub_secrets(f"{type(exc).__name__}: {exc}")}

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
