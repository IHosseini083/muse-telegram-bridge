"""Persian and English reminder time parsing and zero-token reminder delivery."""

from __future__ import annotations

import html
import logging
import re
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from telegram_bridge.config import (
    DEFAULT_NOTIFY_REMINDERS,
    DEFAULT_REMINDER_QUIET_HOURS,
    DEFAULT_TIMEZONE,
    BridgeConfig,
)
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.models import ReminderRecord
from telegram_bridge.presentation.i18n import bidi_ltr, t
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.client import is_quiet_time
from telegram_bridge.transport.protocol import ApiResponse
from telegram_bridge.tz import resolve_owner_timezone, validate_timezone

_LOGGER = get_logger("telegram_bridge.reminders")
FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def format_reminder_when(ts: float, now_ts: float, zone: ZoneInfo, lang: str) -> str:
    """Format a reminder timestamp with day label, ISO date, and clock (`HH:MM`)."""
    target_dt = datetime.fromtimestamp(float(ts), zone)
    now_dt = datetime.fromtimestamp(float(now_ts), zone)
    clock = target_dt.strftime("%H:%M")
    date_iso = target_dt.strftime("%Y-%m-%d")
    delta_days = (target_dt.date() - now_dt.date()).days
    if delta_days == 0:
        day_lbl = t("reminder.day.today", lang)
        return f"{day_lbl} {bidi_ltr(clock)} ({bidi_ltr(date_iso)})"
    if delta_days == 1:
        day_lbl = t("reminder.day.tomorrow", lang)
        return f"{day_lbl} {bidi_ltr(clock)} ({bidi_ltr(date_iso)})"
    return bidi_ltr(f"{target_dt.strftime('%a')} {date_iso} {clock}")


_REL_MIN_RE = re.compile(
    r"^(?:in\s+)?(\d+)\s*(?:m|min|mins|minute|minutes|دقیقه|دقيقه)(?=$|[\s:：,])",
    re.I,
)
_REL_HR_EN_RE = re.compile(
    r"^(?:in\s+)?(\d+)\s*(?:h|hr|hrs|hour|hours)"
    r"(?:\s*(\d+)\s*(?:m|min|mins|minute|minutes))?(?=$|[\s:：,])",
    re.I,
)
_REL_HR_FA_RE = re.compile(r"^(\d+)\s*ساعت(?:\s*(?:و\s*)?(\d+)\s*(?:دقیقه|دقيقه))?(?=$|[\s:：,])")
_TOMORROW_PREFIX_RE = re.compile(r"^(tomorrow|فردا)\b\s*(?:(?:at|ساعت)\s*)?", re.I)
_CLOCK_RE = re.compile(
    r"^(?:(at|ساعت)\s+)?(\d{1,2})(?::(\d{2}))?(?:\s*(am|pm))?(?=$|[\s:：,])",
    re.I,
)


def parse_when(
    text: str,
    tz: str = DEFAULT_TIMEZONE,
    *,
    now_ts: float | None = None,
    allow_bare_hour: bool = True,
) -> tuple[float | None, str]:
    """Parse a relative or absolute time prefix in English or Persian.

    Returns `(unix_timestamp, remaining_reminder_text)` preserving original casing
    of the remaining text, or `(None, original_text)` if no valid time is found.
    """
    raw = (text or "").strip()
    if not raw:
        return None, text
    norm = raw.translate(FA_DIGITS)
    base_ts = now_ts if now_ts is not None else time.time()
    zone = validate_timezone(tz)
    now_dt = datetime.fromtimestamp(base_ts, zone)

    match = _REL_MIN_RE.match(norm)
    if match:
        minutes = int(match.group(1))
        if minutes <= 0:
            return None, text
        return base_ts + minutes * 60, raw[match.end() :].strip(" :：,-")

    match = _REL_HR_EN_RE.match(norm)
    if match:
        hours = int(match.group(1))
        mins = int(match.group(2) or 0)
        if hours == 0 and mins == 0:
            return None, text
        return base_ts + hours * 3600 + mins * 60, raw[match.end() :].strip(" :：,-")

    match = _REL_HR_FA_RE.match(norm)
    if match:
        hours = int(match.group(1))
        mins = int(match.group(2) or 0)
        if hours == 0 and mins == 0:
            return None, text
        return base_ts + hours * 3600 + mins * 60, raw[match.end() :].strip(" :：,-")

    tom_match = _TOMORROW_PREFIX_RE.match(norm)
    is_tomorrow = tom_match is not None
    offset = tom_match.end() if tom_match else 0
    sub_norm = norm[offset:]

    clock_match = _CLOCK_RE.match(sub_norm)
    if clock_match:
        prefix_word = clock_match.group(1)
        hour = int(clock_match.group(2))
        minute_str = clock_match.group(3)
        ampm = (clock_match.group(4) or "").lower()

        if not allow_bare_hour and not (is_tomorrow or prefix_word or minute_str or ampm):
            return None, text

        if ampm:
            if not (1 <= hour <= 12):
                return None, text
            hour = (
                (0 if hour == 12 else hour) if ampm == "am" else (12 if hour == 12 else hour + 12)
            )

        minute = int(minute_str or 0)
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            return None, text

        target = now_dt.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if is_tomorrow or target <= now_dt:
            target += timedelta(days=1)
        rest = raw[offset + clock_match.end() :].strip(" :：,-")
        return target.timestamp(), rest

    return None, text


class ReminderService:
    """Concurrency-safe reminder persistence and delivery service."""

    def __init__(self, config: BridgeConfig, store: StateStore) -> None:
        self.config = config
        self.store = store

    def add(
        self,
        ts: float,
        text: str,
        reply_to: int | None = None,
        *,
        created_tz: str | None = None,
    ) -> ReminderRecord:
        """Persist a new reminder with a collision-free ID and creator timezone."""
        rid = uuid.uuid4().hex[:10]
        if created_tz:
            validate_timezone(created_tz)
            tz_name = created_tz.strip()
        else:
            _, tz_name, _ = resolve_owner_timezone(self.store.get_settings(), self.config.timezone)
        rec: ReminderRecord = {
            "id": rid,
            "ts": float(ts),
            "text": text,
            "reply_to": reply_to,
            "done": False,
            "created_tz": tz_name,
        }
        out = dict(rec)
        self.store.update_dict(self.store.paths.reminders, lambda cur: {**cur, rid: out})
        return rec

    def has_imminent(self, now: float | None = None, within_s: float = 3600.0) -> bool:
        """Return True if any active reminder is due within `within_s` seconds."""
        current = time.time() if now is None else float(now)
        horizon = current + max(0.0, float(within_s))
        for rec in self.list_pending():
            ts = rec.get("ts")
            if isinstance(ts, (int, float)) and not rec.get("delivered") and float(ts) <= horizon:
                return True
        return False

    def list_pending(self) -> list[ReminderRecord]:
        """Return active (not done) reminders sorted by scheduled timestamp."""
        rems = self.store.read_dict(self.store.paths.reminders)
        pending: list[ReminderRecord] = [
            cast(ReminderRecord, r)
            for r in rems.values()
            if isinstance(r, dict) and not r.get("done") and "ts" in r
        ]
        return sorted(pending, key=lambda item: float(item.get("ts", 0.0)))

    def apply_action(
        self, action: str, rid: str, now: float | None = None
    ) -> ReminderRecord | None:
        """Atomically update or delete a single reminder (`done`, `snz`, `del`, `close`)."""
        current_ts = now if now is not None else time.time()
        affected: list[ReminderRecord | None] = [None]

        def _update(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(rid)
            if not isinstance(rec, dict):
                return cur
            out = dict(cur)
            if action in ("done", "close"):
                updated = dict(rec)
                updated["done"] = True
                for k in (
                    "delivering_token",
                    "delivering_since",
                    "claim_ts",
                    "attempts",
                    "failed",
                    "failed_at",
                ):
                    updated.pop(k, None)
                out[rid] = updated
                affected[0] = cast(ReminderRecord, updated)
            elif action == "snz":
                updated = dict(rec)
                updated["ts"] = current_ts + self.config.timing.reminder_snooze_s
                updated["done"] = False
                for k in (
                    "delivered",
                    "delivering_token",
                    "delivering_since",
                    "claim_ts",
                    "attempts",
                    "failed",
                    "failed_at",
                ):
                    updated.pop(k, None)
                out[rid] = updated
                affected[0] = cast(ReminderRecord, updated)
            elif action == "del":
                affected[0] = cast(ReminderRecord, dict(rec))
                out.pop(rid, None)
            return out

        self.store.update_dict(self.store.paths.reminders, _update)
        return affected[0]

    def tick(
        self,
        now: float,
        send_fn: Callable[..., ApiResponse],
    ) -> int:
        """Deliver due reminders using claim-before-send, snooze-safe finalize, and backoff."""
        lease_s = max(1.0, float(self.config.timing.reminder_claim_lease_s))
        max_attempts = max(1, int(self.config.timing.reminder_max_attempts))
        retry_base = max(1.0, float(self.config.timing.reminder_retry_s))
        retry_cap = max(retry_base, float(self.config.timing.reminder_retry_cap_s))

        claimed: list[tuple[str, dict[str, Any], str, float]] = []

        def _claim(cur: dict[str, Any]) -> dict[str, Any]:
            changed = False
            out = dict(cur)
            for rid, rec in cur.items():
                if not isinstance(rec, dict):
                    continue
                if rec.get("done") or rec.get("delivered"):
                    continue
                ts = rec.get("ts")
                if not isinstance(ts, (int, float)) or float(ts) > now:
                    continue
                active_token = rec.get("delivering_token")
                delivering_since = rec.get("delivering_since")
                if (
                    isinstance(active_token, str)
                    and active_token
                    and isinstance(delivering_since, (int, float))
                    and (now - float(delivering_since)) < lease_s
                ):
                    continue
                token = uuid.uuid4().hex[:12]
                claim_ts = float(ts)
                updated = {
                    **rec,
                    "delivering_token": token,
                    "delivering_since": now,
                    "claim_ts": claim_ts,
                }
                out[rid] = updated
                claimed.append((str(rid), updated, token, claim_ts))
                changed = True
            return out if changed else cur

        self.store.update_dict(self.store.paths.reminders, _claim)
        if not claimed:
            return 0

        delivered_count = 0
        ui_lang = self.store.resolve_language()
        settings = self.store.get_settings()
        zone, _tz_name, _ = resolve_owner_timezone(settings, self.config.timezone)
        notify_rem = bool(settings.get("notify_reminders", DEFAULT_NOTIFY_REMINDERS))
        respect_quiet = bool(settings.get("reminder_quiet_hours", DEFAULT_REMINDER_QUIET_HOURS))
        now_dt = datetime.fromtimestamp(now, zone)
        silent_rem = (not notify_rem) or (
            respect_quiet
            and is_quiet_time(settings, default_tz=self.config.timezone, now_dt=now_dt)
        )
        for rid, rec, token, claim_ts in claimed:
            late = (
                t("reminder.late_note", ui_lang)
                if now - claim_ts > self.config.timing.reminder_late_s
                else ""
            )
            body = t(
                "reminder.deliver",
                ui_lang,
                text=html.escape(str(rec.get("text") or "")),
                late=late,
            )
            res = send_fn(
                self.config.owner_id,
                body,
                reply_to=rec.get("reply_to"),
                disable_notification=silent_rem,
                buttons=[
                    [
                        {"text": t("reminder.btn.done", ui_lang), "data": f"rem:done:{rid}"},
                        {"text": t("reminder.btn.snooze", ui_lang), "data": f"rem:snz:{rid}"},
                    ]
                ],
            )
            ok = bool(res.get("ok"))
            finalized_ok = [False]
            exhausted_attempts = [0]

            def _finalize(
                cur: dict[str, Any],
                target_id: str = rid,
                tok: str = token,
                orig_ts: float = claim_ts,
                succeeded: bool = ok,
                ok_flag: list[bool] = finalized_ok,
                exh_flag: list[int] = exhausted_attempts,
            ) -> dict[str, Any]:
                existing = cur.get(target_id)
                if not isinstance(existing, dict):
                    return cur
                # Never clobber concurrent snooze, done, delete, or reclaimed lease.
                if existing.get("done") or existing.get("delivering_token") != tok:
                    return cur
                cur_ts = existing.get("ts")
                if not isinstance(cur_ts, (int, float)) or float(cur_ts) != orig_ts:
                    return cur
                updated = dict(existing)
                updated.pop("delivering_token", None)
                updated.pop("delivering_since", None)
                updated.pop("claim_ts", None)
                if succeeded:
                    updated["delivered"] = now
                    updated.pop("attempts", None)
                    ok_flag[0] = True
                else:
                    raw_att = updated.get("attempts", 0)
                    prev_att = (
                        raw_att if isinstance(raw_att, int) and not isinstance(raw_att, bool) else 0
                    )
                    attempts = max(0, prev_att) + 1
                    updated["attempts"] = attempts
                    if attempts >= max_attempts:
                        updated["failed"] = True
                        updated["done"] = True
                        updated["failed_at"] = now
                        exh_flag[0] = attempts
                    else:
                        delay = min(retry_base * (2 ** (attempts - 1)), retry_cap)
                        updated["ts"] = now + delay
                return {**cur, target_id: updated}

            self.store.update_dict(self.store.paths.reminders, _finalize)
            if finalized_ok[0]:
                delivered_count += 1
            elif exhausted_attempts[0] > 0:
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "reminder_failed",
                    reminder_id=rid,
                    attempts=exhausted_attempts[0],
                )

        return delivered_count
