"""Structured logging utilities with mandatory secret scrubbing, correlation IDs, and rotation."""

from __future__ import annotations

import contextvars
import html
import json
import logging
import os
import re
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

# Canonical structured event taxonomy across gateway, transport, router, commands, and daemon.
EVENT_TAXONOMY: frozenset[str] = frozenset(
    {
        "update_received",
        "update_dropped",
        "update_deduplicated",
        "update_dead_lettered",
        "update_replayed",
        "queued",
        "inbox_backpressure_drop",
        "inbox_overflow_spilled",
        "inbox_overflow_promoted",
        "inbox_orphan_already_drained",
        "inbox_item_deduplicated",
        "inbox_corrupt_quarantined",
        "pending_cap_evicted",
        "worker_woken",
        "first_draft",
        "final_sent",
        "command_handled",
        "callback_handled",
        "api_error",
        "api_error_summary",
        "api_retry",
        "api_method_blocked",
        "api_schema_rejected",
        "circuit_open",
        "circuit_closed",
        "circuit_rejected",
        "state_quarantined",
        "state_migrated",
        "state_read_failed",
        "state_future_schema",
        "rotate_failed",
        "dispatch_error",
        "poll_loop_error",
        "watchdog_tick_error",
        "health_tick_error",
        "thinker_tick_error",
        "timezone_invalid",
        "timezone_updated",
        "i18n_missing_key",
        "poll_suppressed",
        "heartbeat_state_changed",
        "heartbeat_probe_skipped",
        "heartbeat_probe_ran",
        "heartbeat_wake_recorded",
        "heartbeat_dormant",
        "heartbeat_rearmed",
        "heartbeat_kill_switch",
        "heartbeat_task_degraded",
        "heartbeat_probe_provision_requested",
        "heartbeat_probe_provisioned",
        "heartbeat_probe_removal_requested",
        "heartbeat_probe_removed",
        "heartbeat_probe_stale",
        "wake_resume_skipped",
        "tool_progress",
        "status_updated",
        "presence_changed",
        "short_desc_updated",
        "voice_download_queued",
        "voice_downloaded",
        "voice_download_failed",
        "voice_reply_blocked",
        "digest_sent",
        "deadline_nudge_sent",
        "bg_task_notified",
        "topic_context_updated",
        "topic_closed_handoff",
        "continue_in_private",
        "muse_continuity_synced",
        "muse_artifact_sent",
        "saved_promoted_to_muse",
        "thread_app_link_updated",
        "prompt_shortcut_used",
        "search_source_cards_sent",
        "schedule_created",
        "schedule_triggered",
        "schedule_snoozed",
        "schedule_cancelled",
        "schedule_toggled",
        "semantic_index_rebuilt",
        "state_cleanup",
        "poll_loop_wedged",
        "dlq_claim_reclaimed",
        "send_in_flight_deduplicated",
        "rich_capability_latched_off",
        "approval_expired",
        "approval_notified",
        "approval_resolved",
        "startup_reconciled",
        "profile_synced",
        "profile_sync_skipped",
        "profile_sync_failed",
        "update_check_started",
        "update_check_completed",
        "update_check_failed",
        "update_verification_failed",
        "update_backup_created",
        "update_applied",
        "update_rolled_back",
        "update_rollback_failed",
        "update_owner_confirmed",
        "group_allowance_granted",
        "group_allowance_revoked",
        "private_surface_blocked",
        "group_reply_unbound",
        "secret_blocked",
        "update_dropped_summary",
        "reminder_failed",
        "backup_created",
        "backup_sent",
        "backup_failed",
        "backup_secret_aborted",
        "backup_secret_excluded",
        "backup_schedule_updated",
        "backup_scheduled_run",
        "backup_pruned",
        "backup_deleted",
        "backup_restore_staged",
        "backup_restore_rejected",
        "backup_restore_completed",
        "backup_restore_rolled_back",
        "backup_coalesced",
        "backup_rate_limited",
        "proxy_auth_error",
        "proxy_auth_self_restart",
        "listener_singleton_held",
        "listener_recreate_triggered",
        "listener_recreate_backoff",
        "listener_recreate_failed",
        "listener_recreate_succeeded",
    }
)

_PASSWORD_ASSIGN_PATTERN = (
    r"(?i:(?:(?<![A-Za-z0-9_])(?:password|passwd|pass|api[_-]?key|secret|token)"  # noqa: S105
    r"|(?<![\w\u200c])(?:رمز[\s\u200c]*عبور|کلمه[\s\u200c]*عبور|گذرواژه|رمز|پسورد|توکن))"
    r"\s*[:=：]\s*)(?!\[REDACTED(?:_[A-Z]+)?\])\S{4,}"
)

# Canonical secret pattern covering bot tokens (even with trailing '-'), API keys,
# PEM private keys, and English/Persian password/token assignments.
SECRET_RE: re.Pattern[str] = re.compile(
    r"("
    r"(?<![A-Za-z0-9_-])\d{6,15}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])"
    r"|\b(?:sk|rk)-(?:proj-|ant-|live_|test_)?[A-Za-z0-9_-]{20,}"
    r"|\b(?:sk|rk)_live_[A-Za-z0-9]{16,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{30,}"
    r"|\bgithub_pat_[A-Za-z0-9_]{30,}"
    r"|\bglpat-[A-Za-z0-9_-]{20,}"
    r"|\bhf_[A-Za-z0-9]{20,}"
    r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}"
    r"|\bAIza[A-Za-z0-9_-]{30,}"
    r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"|" + _PASSWORD_ASSIGN_PATTERN + r")"
)

# Shared precision-tuned named-pattern registry for backup/document SecretGuard scans
# (reports file + pattern name + plain reason only, never values).
# Log-scrubbing patterns (SECRET_RE and _SCRUB_PATTERNS) intentionally stay broad.
NAMED_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "telegram_bot_token",
        re.compile(r"(?<![A-Za-z0-9_-])\d{8,15}:[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])"),
    ),
    (
        "sk_api_key",
        re.compile(
            r"(?<![A-Za-z0-9_-])(?:(?:sk|rk)-(?:proj-|ant-|svcacct-|admin-|or-v1-|live_|test_)?"
            r"[A-Za-z0-9_-]{24,}|(?:sk|rk)_live_[A-Za-z0-9]{24,})(?![A-Za-z0-9_-])"
        ),
    ),
    (
        "github_token",
        re.compile(
            r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36}"
            r"|github_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59}"
            r"|github_pat_[A-Za-z0-9_]{50,})(?![A-Za-z0-9_])"
        ),
    ),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA|ABIA|ACCA)[0-9A-Z]{16}\b")),
    (
        "private_key_block",
        re.compile(
            r"-----BEGIN (?:(?:RSA|EC|DSA|OPENSSH|ENCRYPTED|PGP) )?PRIVATE KEY(?: BLOCK)?-----"
        ),
    ),
    (
        "google_api_key",
        re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{35}(?![A-Za-z0-9_-])"),
    ),
    (
        "jwt_token",
        re.compile(
            r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{12,}\.eyJ[A-Za-z0-9_-]{12,}"
            r"\.[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"
        ),
    ),
    (
        "cloudflare_token",
        re.compile(
            r"(?<![A-Za-z0-9_-])(?:v1\.0-[0-9a-f]{24}-[0-9a-f]{100,}"
            r"|cf(?:at|ut|pt)_[A-Za-z0-9_-]{32,})(?![A-Za-z0-9_-])"
            r"|(?i:\b(?:cloudflare|cf)[_-](?:api[_-]?)?(?:token|key)\s*[:=]\s*"
            r"(?:['\"][A-Za-z0-9_-]{20,}['\"]|[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_.\[\(])))"
        ),
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/-]{20,}=*(?![A-Za-z0-9._~+/-])"),
    ),
    (
        "password_token_assignment",
        re.compile(
            r"(?i)(?:(?<![A-Za-z0-9_])(?:password|passwd|api[_-]?key|secret|token)"
            r"|(?<![\w\u200c])(?:رمز[\s\u200c]*عبور|کلمه[\s\u200c]*عبور|گذرواژه|رمز|پسورد|توکن))"
            r"\s*[:=：]\s*(?!\[REDACTED(?:_[A-Z]+)?\])(?!<[^>]+>)(?!\$\{?[A-Za-z_])"
            r"['\"]?([^\s'\"`<>]{8,})"
        ),
    ),
    (
        "proxy_link",
        re.compile(
            r"(?i)(?<![A-Za-z0-9_])(?:"
            r"(?:vless|trojan)://[^\s\"'<>@)]{4,}@[A-Za-z0-9._:\[\]-]+(?::\d+)?(?:[/?#][^\s\"'<>)]*)?"
            r"|vmess://(?:[A-Za-z0-9+/=_-]{16,}|[^\s\"'<>@)]{4,}@[A-Za-z0-9._:\[\]-]+)"
            r"|ss://(?:[A-Za-z0-9+/=_-]{12,}|[^\s\"'<>@)]{4,}@[A-Za-z0-9._:\[\]-]+)(?:[:/?#][^\s\"'<>)]*)?"
            r")"
        ),
    ),
    (
        "gitlab_token",
        re.compile(r"(?<![A-Za-z0-9_-])glpat-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"),
    ),
    (
        "slack_token",
        re.compile(
            r"(?<![A-Za-z0-9_-])xox[abprs]-(?:[0-9]{9,}-[A-Za-z0-9-]{10,}|[A-Za-z0-9-]{24,})"
            r"(?![A-Za-z0-9_-])"
        ),
    ),
    (
        "huggingface_token",
        re.compile(r"(?<![A-Za-z0-9_])hf_[A-Za-z0-9]{34}(?![A-Za-z0-9_])"),
    ),
)

# Matches Telegram bot token paths, credential surrogates, API/private keys, and
# English/Persian password/token assignments (aligned with SECRET_RE).
_SCRUB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"((?:https?|socks5h?)://)([^:@/\s\"'<>]+):([^@/\s\"'<>]+)@"),
        r"\1[REDACTED_PROXY_AUTH]@",
    ),
    (re.compile(r"(/file)?/bot[^/\s\"'<>]+/"), r"\1/bot[REDACTED]/"),
    (re.compile(r"\bbot\d{6,15}:[A-Za-z0-9_-]{20,}"), "bot[REDACTED]"),
    (
        re.compile(r"(?<![A-Za-z0-9_-])\d{6,15}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])"),
        "[REDACTED_TOKEN]",
    ),
    (re.compile(r"\b(?:sk|rk)-(?:proj-|ant-|live_|test_)?[A-Za-z0-9_-]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"\b(?:sk|rk)_live_[A-Za-z0-9]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{30,}"), "[REDACTED_KEY]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_KEY]"),
    (
        re.compile(
            r"(?i:((?:(?<![A-Za-z0-9_])(?:password|passwd|pass|api[_-]?key|secret|token)"
            r"|(?<![\w\u200c])(?:رمز[\s\u200c]*عبور|کلمه[\s\u200c]*عبور|گذرواژه|رمز|پسورد|توکن))"
            r"\s*[:=：]\s*))(?!\[REDACTED(?:_[A-Z]+)?\])\S{4,}"
        ),
        r"\1[REDACTED]",
    ),
)

_CORRELATION_VAR: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "telegram_bridge_cid", default=None
)


def correlation_id(chat_id: int | str | None, message_id: int | str | None) -> str:
    """Derive a content-free correlation ID strictly from chat and message IDs."""
    c = "-" if chat_id is None else str(chat_id)
    m = "-" if message_id is None else str(message_id)
    return f"{c}:{m}"


def current_correlation_id() -> str | None:
    """Return the active correlation ID for the current context, if any."""
    return _CORRELATION_VAR.get()


def set_correlation_id(cid: str | None) -> contextvars.Token[str | None]:
    """Bind a correlation ID into the current context."""
    return _CORRELATION_VAR.set(cid)


@contextmanager
def correlation_scope(
    chat_id: int | str | None,
    message_id: int | str | None,
) -> Iterator[str]:
    """Temporarily bind a `chat_id:message_id` correlation ID for structured logs."""
    cid = correlation_id(chat_id, message_id)
    token = _CORRELATION_VAR.set(cid)
    try:
        yield cid
    finally:
        _CORRELATION_VAR.reset(token)


def scrub_secrets(text: str) -> str:
    """Remove bot URLs, credential surrogates, and token-like substrings from text."""
    cleaned = text
    for pattern, replacement in _SCRUB_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


_HTML_TAG_RE = re.compile(r"<[^>]+>")


def contains_secret(text: str | None, pattern: re.Pattern[str] = SECRET_RE) -> bool:
    """Return True if text (or HTML-stripped/unescaped text) matches any secret pattern."""
    if not text:
        return False
    if pattern.search(text):
        return True
    if "<" in text or "&" in text:
        stripped = html.unescape(_HTML_TAG_RE.sub("", text))
        if stripped != text and pattern.search(stripped):
            return True
    return False


OUTBOUND_CONTENT_METHODS: frozenset[str] = frozenset(
    {
        "sendMessage",
        "sendRichMessage",
        "sendPhoto",
        "sendVideo",
        "sendAnimation",
        "sendDocument",
        "sendMediaGroup",
        "sendPoll",
        "copyMessage",
        "forwardMessage",
        "editMessageText",
        "editMessageCaption",
        "sendMessageDraft",
        "sendRichMessageDraft",
        "editEphemeralMessageText",
        "sendWidget",
        "answerInlineQuery",
        "answerCallbackQuery",
    }
)


def contains_secret_in_value(value: Any, pattern: re.Pattern[str] = SECRET_RE) -> bool:
    """Recursively scan strings inside nested mappings, lists, tuples, and sets."""
    if isinstance(value, str):
        return contains_secret(value, pattern)
    if isinstance(value, Mapping):
        return any(contains_secret_in_value(v, pattern) for v in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(contains_secret_in_value(item, pattern) for item in value)
    return False


def contains_secret_in_outbound(
    method: str,
    payload: Mapping[str, Any],
    *,
    filenames: Sequence[str] = (),
    pattern: re.Pattern[str] = SECRET_RE,
) -> bool:
    """Return True if an outbound Telegram API call or upload filename carries a secret."""
    for fname in filenames:
        if fname and contains_secret(fname, pattern):
            return True
    if method not in OUTBOUND_CONTENT_METHODS:
        return False
    for key in ("text", "caption", "question", "explanation"):
        val = payload.get(key)
        if isinstance(val, str) and contains_secret(val, pattern):
            return True
    rp = payload.get("reply_parameters")
    if isinstance(rp, Mapping) and contains_secret_in_value(rp.get("quote"), pattern):
        return True
    for key in ("options", "rich_message", "media", "results"):
        val = payload.get(key)
        if val is not None and contains_secret_in_value(val, pattern):
            return True
    markup = payload.get("reply_markup")
    if isinstance(markup, Mapping):
        rows = markup.get("inline_keyboard")
        if isinstance(rows, Sequence) and not isinstance(rows, (str, bytes)):
            for row in rows:
                if not isinstance(row, Sequence) or isinstance(row, (str, bytes)):
                    continue
                for btn in row:
                    if not isinstance(btn, Mapping):
                        continue
                    if contains_secret_in_value(btn.get("text"), pattern):
                        return True
                    if contains_secret_in_value(btn.get("copy_text"), pattern):
                        return True
                    if contains_secret_in_value(btn.get("url"), pattern):
                        return True
    return False


def scrub_value(value: Any) -> Any:
    """Recursively scrub secrets from strings inside nested dicts, lists, and tuples."""
    if isinstance(value, str):
        return scrub_secrets(value)
    if isinstance(value, dict):
        return {k: scrub_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub_value(item) for item in value]
    return value


_scrub_value = scrub_value


class _SecretScrubbingFormatter(logging.Formatter):
    """Emit compact single-line JSON log records with secrets and tracebacks scrubbed."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "level": record.levelname,
            "logger": record.name,
            "msg": scrub_secrets(record.getMessage()),
        }
        cid = getattr(record, "bridge_cid", None) or current_correlation_id()
        if cid:
            payload["cid"] = scrub_secrets(str(cid))
        extra = getattr(record, "bridge_fields", None)
        if isinstance(extra, dict):
            for key, value in extra.items():
                payload[key] = _scrub_value(value)
        if record.exc_info:
            payload["exc"] = scrub_secrets(self.formatException(record.exc_info))
        return json.dumps(payload, ensure_ascii=False, default=str)


class _PrivateRotatingFileHandler(RotatingFileHandler):
    """RotatingFileHandler enforcing 0600 permissions on POSIX log files."""

    def doRollover(self) -> None:  # noqa: N802 - stdlib RotatingFileHandler method name
        super().doRollover()
        if os.name == "posix":
            with suppress(OSError):
                os.chmod(self.baseFilename, 0o600)


class PollSuppressionTracker:
    """Suppresses repetitive empty poll log lines while emitting periodic summaries."""

    def __init__(self, summary_interval_s: float = 300.0) -> None:
        self._summary_interval_s = max(10.0, float(summary_interval_s))
        self._lock = threading.Lock()
        self._suppressed = 0
        self._last_flush = 0.0

    def record_empty_poll(self, now: float | None = None) -> int | None:
        """Record an empty poll; return suppressed count when a summary emission is due."""
        current = time.monotonic() if now is None else float(now)
        with self._lock:
            self._suppressed += 1
            if self._last_flush == 0.0:
                self._last_flush = current
                return None
            if current - self._last_flush >= self._summary_interval_s:
                count = self._suppressed
                self._suppressed = 0
                self._last_flush = current
                return count
            return None


class RepeatedEventAggregator:
    """Coalesce repeated structured events within a time window into periodic summaries."""

    def __init__(
        self,
        window_s: float = 60.0,
        *,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        self._window_s = max(1.0, float(window_s))
        self._clock = clock_fn
        self._lock = threading.Lock()
        self._buckets: dict[tuple[Any, ...], dict[str, Any]] = {}

    def record(
        self,
        key: tuple[Any, ...],
        *,
        fields: Mapping[str, Any],
        now: float | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Record an event occurrence.

        Returns `(should_emit_now, summary_fields_or_none)`:
        - First occurrence for `key`: emits immediately (`(True, None)`).
        - Subsequent occurrences inside `window_s`: suppressed (`(False, None)`).
        - Occurrence after `window_s`: emits a summary of suppressed repeats and resets window.
        """
        current = float(self._clock() if now is None else now)
        with self._lock:
            entry = self._buckets.get(key)
            if entry is None:
                self._buckets[key] = {
                    "count": 0,
                    "first_ts": current,
                    "last_ts": current,
                    "window_start": current,
                    "fields": dict(fields),
                }
                return True, None

            elapsed = current - float(entry["window_start"])
            if elapsed >= self._window_s:
                suppressed = int(entry["count"]) + 1
                summary = {
                    **entry["fields"],
                    **dict(fields),
                    "suppressed_count": suppressed,
                    "first_ts": round(float(entry["first_ts"]), 3),
                    "last_ts": round(current, 3),
                }
                self._buckets[key] = {
                    "count": 0,
                    "first_ts": current,
                    "last_ts": current,
                    "window_start": current,
                    "fields": dict(fields),
                }
                return False, summary

            if int(entry["count"]) == 0:
                entry["first_ts"] = current
            entry["count"] = int(entry["count"]) + 1
            entry["last_ts"] = current
            entry["fields"] = {**entry["fields"], **dict(fields)}
            return False, None

    def clear(
        self,
        key: tuple[Any, ...],
        *,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        """Clear a key's bucket and return a summary if any repeats were suppressed."""
        _ = now
        with self._lock:
            entry = self._buckets.pop(key, None)
        if entry is None or int(entry["count"]) <= 0:
            return None
        return {
            **entry["fields"],
            "suppressed_count": int(entry["count"]),
            "first_ts": round(float(entry["first_ts"]), 3),
            "last_ts": round(float(entry["last_ts"]), 3),
        }

    def clear_prefix(self, prefix: Any) -> list[dict[str, Any]]:
        """Clear all buckets whose tuple key starts with `prefix`, returning due summaries."""
        summaries: list[dict[str, Any]] = []
        with self._lock:
            keys = [k for k in self._buckets if k and k[0] == prefix]
            for key in keys:
                entry = self._buckets.pop(key)
                if int(entry["count"]) > 0:
                    summaries.append(
                        {
                            **entry["fields"],
                            "suppressed_count": int(entry["count"]),
                            "first_ts": round(float(entry["first_ts"]), 3),
                            "last_ts": round(float(entry["last_ts"]), 3),
                        }
                    )
        return summaries

    def flush(
        self,
        now: float | None = None,
        *,
        force: bool = False,
    ) -> list[dict[str, Any]]:
        """Drain and return summaries for expired windows (or all non-empty if `force=True`)."""
        current = float(self._clock() if now is None else now)
        summaries: list[dict[str, Any]] = []
        with self._lock:
            to_delete: list[tuple[Any, ...]] = []
            for key, entry in self._buckets.items():
                elapsed = current - float(entry["window_start"])
                if not force and elapsed < self._window_s:
                    continue
                if int(entry["count"]) > 0:
                    summaries.append(
                        {
                            **entry["fields"],
                            "suppressed_count": int(entry["count"]),
                            "first_ts": round(float(entry["first_ts"]), 3),
                            "last_ts": round(float(entry["last_ts"]), 3),
                        }
                    )
                to_delete.append(key)
            for key in to_delete:
                self._buckets.pop(key, None)
        return summaries


def _parse_log_level(level: str | int | None) -> int:
    if isinstance(level, int):
        return level
    raw = (level or os.environ.get("TG_LOG_LEVEL", "INFO")).strip().upper()
    return getattr(logging, raw, logging.INFO)


def configure_logging(
    *,
    level: str | int | None = None,
    log_file: Path | None = None,
    max_bytes: int = 2 * 1024 * 1024,
    backup_count: int = 3,
) -> logging.Logger:
    """Configure the root `telegram_bridge` logger with optional bounded file rotation."""
    root = get_logger("telegram_bridge")
    root.setLevel(_parse_log_level(level))
    if log_file is not None:
        target = str(log_file)
        has_file = any(
            isinstance(h, RotatingFileHandler) and getattr(h, "baseFilename", "") == target
            for h in root.handlers
        )
        if not has_file:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            fhandler = _PrivateRotatingFileHandler(
                target,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
            fhandler.setFormatter(_SecretScrubbingFormatter())
            root.addHandler(fhandler)
            if os.name == "posix":
                with suppress(OSError):
                    os.chmod(target, 0o600)
    return root


def get_logger(name: str = "telegram_bridge") -> logging.Logger:
    """Return a structured stderr logger that never leaks URLs, content, or secrets."""
    logger = logging.getLogger(name)
    if name == "telegram_bridge" or not name.startswith("telegram_bridge."):
        if not logger.handlers:
            handler = logging.StreamHandler(sys.stderr)
            handler.setFormatter(_SecretScrubbingFormatter())
            logger.addHandler(handler)
            logger.setLevel(_parse_log_level(None))
            logger.propagate = False
    else:
        # Ensure parent root logger is initialized so child events propagate to one handler set.
        get_logger("telegram_bridge")
        logger.propagate = True
    return logger


def log_event(
    logger: logging.Logger,
    level: int,
    event: str,
    *,
    exc_info: bool = False,
    cid: str | None = None,
    **fields: Any,
) -> None:
    """Log a canonical structured event without raw user content or secrets."""
    if event not in EVENT_TAXONOMY:
        raise ValueError(f"Unknown structured log event {event!r}; register in EVENT_TAXONOMY")
    extra: dict[str, Any] = {"bridge_fields": fields}
    if cid is not None:
        extra["bridge_cid"] = cid
    logger.log(level, event, extra=extra, exc_info=exc_info)
