"""Telegram sendMessageDraft streaming, 32-bit draft IDs, and per-chat flood limiter.

Display-layer only:
- Private owner chat ONLY (groups and inline chats never emit draft calls).
- Hard per-chat rate limit: max 2 draft calls/second (`min_interval >= 0.5s`), shared
  across threads and processes via `draft_rate.json`; excess frames are coalesced/skipped.
- Secret guard runs before any draft call so raw secrets are never streamed.
- Any transport error, 429, or rejection is isolated and never crashes or blocks final delivery.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from telegram_bridge.config import (
    BridgeConfig,
    is_rich_enabled,
    is_streaming_enabled,
    task_key,
)
from telegram_bridge.domain.security import SecretGuard
from telegram_bridge.errors import classify_exception
from telegram_bridge.logging_utils import get_logger, log_event, scrub_secrets
from telegram_bridge.presentation.html_render import strip_html
from telegram_bridge.presentation.rich_render import rich_to_plain_text
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

_LOGGER = get_logger("telegram_bridge.streaming")

MAX_DRAFT_ID: int = 2_147_483_647  # 2^31 - 1 (signed 32-bit positive integer ceiling)


def derive_draft_id(chat_id: int | str, message_id: int | str) -> int:
    """Derive a deterministic, positive non-zero 32-bit draft_id from `chat_id:message_id`."""
    raw_key = task_key(chat_id, message_id).encode("utf-8")
    digest = hashlib.blake2b(raw_key, digest_size=4).digest()
    val = int.from_bytes(digest, "big") & MAX_DRAFT_ID
    return val if val > 0 else 1


class DraftRateLimiter:
    """Per-chat draft rate limiter enforcing `min_interval >= 0.5s` (<= 2/s).

    Frame spacing stays in-process (zero disk writes/fsyncs on allowed or denied frames);
    only Telegram 429 `blocked_until` cooldowns are persisted to `draft_rate.json`.
    """

    def __init__(
        self,
        store: StateStore,
        *,
        min_interval_s: float = 0.5,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        self.store = store
        self.min_interval_s = max(0.5, float(min_interval_s))
        self._clock = clock_fn
        self._lock = threading.Lock()
        self._last_ts: dict[str, float] = {}
        self._blocked_until: dict[str, float] = {}

    def _persisted_blocked_until(self, chat_key: str) -> float:
        data = self.store.read_dict(self.store.paths.draft_rate)
        rec = data.get(chat_key)
        if isinstance(rec, dict):
            raw = rec.get("blocked_until", 0.0)
            return (
                float(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) else 0.0
            )
        return 0.0

    def try_acquire(self, chat_id: int | str, *, now: float | None = None) -> bool:
        """Claim a draft slot for `chat_id` in-process or return False to coalesce/skip."""
        current = float(now) if now is not None else self._clock()
        chat_key = str(chat_id)
        persisted_blocked = self._persisted_blocked_until(chat_key)
        with self._lock:
            last_ts = self._last_ts.get(chat_key, 0.0)
            blocked_until = max(self._blocked_until.get(chat_key, 0.0), persisted_blocked)
            if current < blocked_until or (current - last_ts) < self.min_interval_s:
                return False
            self._last_ts[chat_key] = current
            return True

    def record_retry_after(
        self,
        chat_id: int | str,
        retry_after_s: float,
        *,
        now: float | None = None,
    ) -> float:
        """Honor Telegram 429 `retry_after` in full by cooling down all drafts for `chat_id`."""
        current = float(now) if now is not None else self._clock()
        delay = max(1.0, float(retry_after_s))
        until = current + delay
        chat_key = str(chat_id)
        with self._lock:
            effective = max(self._blocked_until.get(chat_key, 0.0), until)
            self._blocked_until[chat_key] = effective

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(chat_key)
            prev_until = float(rec.get("blocked_until", 0.0)) if isinstance(rec, dict) else 0.0
            return {
                **cur,
                chat_key: {"blocked_until": max(prev_until, effective)},
            }

        self.store.update_dict(self.store.paths.draft_rate, _apply)
        return effective


class DraftStreamer:
    """Isolated Telegram `sendMessageDraft` wrapper with rate limiting and secret guard."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        *,
        rate_limiter: DraftRateLimiter | None = None,
        secret_guard: SecretGuard | None = None,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.rate_limiter = rate_limiter or DraftRateLimiter(
            store,
            min_interval_s=config.timing.draft_min_interval_s,
            clock_fn=clock_fn,
        )
        self.secret_guard = secret_guard or SecretGuard()

    def is_private_owner_chat(self, chat_id: int | str) -> bool:
        """Drafts are strictly limited to the configured owner's private chat."""
        if not self.config.is_owner_configured:
            return False
        try:
            return not isinstance(chat_id, bool) and int(chat_id) == self.config.owner_id
        except (TypeError, ValueError):
            return False

    def is_enabled(self) -> bool:
        """Return True iff streaming is enabled in settings and not overridden by TG_NO_STREAM=1."""
        return is_streaming_enabled(self.store.get_settings())

    def is_rich_enabled(self) -> bool:
        """Return True iff both streaming AND rich messages are enabled."""
        settings = self.store.get_settings()
        return is_streaming_enabled(settings) and is_rich_enabled(settings)

    def send_rich_draft(
        self,
        chat_id: int | str,
        draft_id: int,
        rich_message: Mapping[str, Any],
        *,
        thread_id: int | None = None,
        can_stop: bool = True,
        keep_on_stop: bool = False,
        now: float | None = None,
    ) -> tuple[bool, ApiResponse]:
        """Emit one rate-limited, secret-checked `sendRichMessageDraft` in private chat.

        Reuses the exact per-chat `DraftRateLimiter` (<= 2/s) and 429 cooldown path as
        plain `sendMessageDraft`. Never raises.
        """
        if not self.is_private_owner_chat(chat_id) or not self.is_rich_enabled():
            return False, {"ok": False, "skipped": True}
        plain = rich_to_plain_text(rich_message)
        if not plain.strip():
            return False, {"ok": False, "skipped": True}
        if self.secret_guard.contains_secret(plain):
            return False, {"ok": False, "secret_blocked": True}
        if not self.rate_limiter.try_acquire(chat_id, now=now):
            return False, {"ok": False, "rate_limited": True}

        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "draft_id": int(draft_id),
            "rich_message": dict(rich_message),
            "can_stop": bool(can_stop),
        }
        if keep_on_stop:
            payload["keep_on_stop"] = True
        if thread_id is not None and thread_id > 0:
            payload["message_thread_id"] = int(thread_id)

        try:
            res = self.transport.call("sendRichMessageDraft", payload, no_log=True)
        except Exception as exc:
            err_class = classify_exception(exc)
            log_event(
                _LOGGER,
                logging.WARNING,
                "api_error",
                method="sendRichMessageDraft",
                error_class=err_class.value,
                error=str(exc),
                exc_info=True,
            )
            return False, {
                "ok": False,
                "error_class": err_class.value,
                "description": scrub_secrets(f"{type(exc).__name__}: {exc}"),
            }

        if not res.get("ok"):
            params = res.get("parameters")
            retry_after = params.get("retry_after") if isinstance(params, dict) else None
            if retry_after is not None or res.get("error_code") == 429:
                delay = float(retry_after) if retry_after is not None else 5.0
                self.rate_limiter.record_retry_after(chat_id, delay, now=now)
                res = {**res, "rate_limit_429": True}
            return False, res

        return True, res

    def send_draft(
        self,
        chat_id: int | str,
        draft_id: int,
        text: str,
        *,
        thread_id: int | None = None,
        can_stop: bool = True,
        now: float | None = None,
    ) -> tuple[bool, ApiResponse]:
        """Emit one rate-limited, secret-checked `sendMessageDraft` call in private chat.

        Returns `(sent_ok, api_response)`. Never raises; callers treat `rate_limited=True`
        as a benign coalesced skip and any other failure as a fallback trigger.
        """
        if not self.is_private_owner_chat(chat_id) or not self.is_enabled():
            return False, {"ok": False, "skipped": True}
        if not text or not text.strip():
            return False, {"ok": False, "skipped": True}
        if self.secret_guard.contains_secret(strip_html(text)):
            return False, {"ok": False, "secret_blocked": True}
        if not self.rate_limiter.try_acquire(chat_id, now=now):
            return False, {"ok": False, "rate_limited": True}

        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "draft_id": int(draft_id),
            "text": text,
            "parse_mode": "HTML",
            "can_stop": bool(can_stop),
        }
        if thread_id is not None and thread_id > 0:
            payload["message_thread_id"] = int(thread_id)

        try:
            res = self.transport.call("sendMessageDraft", payload, no_log=True)
            if not res.get("ok") and "can't parse entities" in str(res.get("description") or ""):
                payload.pop("parse_mode", None)
                payload["text"] = strip_html(text)
                res = self.transport.call("sendMessageDraft", payload, no_log=True)
        except Exception as exc:
            err_class = classify_exception(exc)
            log_event(
                _LOGGER,
                logging.WARNING,
                "api_error",
                method="sendMessageDraft",
                error_class=err_class.value,
                error=str(exc),
                exc_info=True,
            )
            return False, {
                "ok": False,
                "error_class": err_class.value,
                "description": scrub_secrets(f"{type(exc).__name__}: {exc}"),
            }

        if not res.get("ok"):
            params = res.get("parameters")
            retry_after = params.get("retry_after") if isinstance(params, dict) else None
            if retry_after is not None or res.get("error_code") == 429:
                delay = float(retry_after) if retry_after is not None else 5.0
                self.rate_limiter.record_retry_after(chat_id, delay, now=now)
                res = {**res, "rate_limit_429": True}
            return False, res

        return True, res
