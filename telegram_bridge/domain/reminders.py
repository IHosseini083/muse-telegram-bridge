"""Persian and English reminder time parsing and zero-token reminder delivery."""

from __future__ import annotations

import html
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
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
VALID_RECURRENCES: tuple[str, ...] = ("daily", "weekdays", "weekly")
_UNSET: Any = object()


@dataclass(frozen=True, slots=True)
class ParsedReminderWhen:
    """Result of parsing a one-off or recurring reminder time prefix."""

    ts: float | None
    rest: str
    recurrence: str | None = None
    hour: int | None = None
    minute: int | None = None
    weekday: int | None = None


_WEEKDAY_MAP: tuple[tuple[str, int], ...] = (
    # Longest Persian forms first so یکشنبه/دوشنبه/سه‌شنبه/... never match شنبه.
    ("یک‌شنبه", 6),
    ("یکشنبه", 6),
    ("دو‌شنبه", 0),
    ("دوشنبه", 0),
    ("سه‌شنبه", 1),
    ("سه شنبه", 1),
    ("سهشنبه", 1),
    ("چهار‌شنبه", 2),
    ("چهارشنبه", 2),
    ("پنج‌شنبه", 3),
    ("پنج شنبه", 3),
    ("پنجشنبه", 3),
    ("جمعه", 4),
    ("شنبه", 5),
    ("wednesday", 2),
    ("thursday", 3),
    ("saturday", 5),
    ("tuesday", 1),
    ("monday", 0),
    ("friday", 4),
    ("sunday", 6),
    ("thurs", 3),
    ("tues", 1),
    ("thur", 3),
    ("mon", 0),
    ("tue", 1),
    ("wed", 2),
    ("thu", 3),
    ("fri", 4),
    ("sat", 5),
    ("sun", 6),
)

_DAILY_PREFIX_RE = re.compile(
    r"^(?:every\s+day|everyday|daily|هر\s*روز|روزانه)(?=$|[\s:：,])",
    re.I,
)
_WEEKDAYS_PREFIX_RE = re.compile(
    r"^(?:every\s+weekdays?|weekdays?|هر\s*روز\s*کاری|روزهای\s*کاری)(?=$|[\s:：,])",
    re.I,
)
_WEEKLY_PREFIX_RE = re.compile(r"^(?:every\s+week|weekly|هر\s*هفته|هفتگی)(?=$|[\s:：,])", re.I)
_EVERY_WORD_RE = re.compile(r"^(?:every|هر)\s+", re.I)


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


def compute_next_occurrence(
    recurrence: str,
    *,
    tz: str,
    after_ts: float,
    hour: int,
    minute: int,
    weekday: int | None = None,
) -> float:
    """Return the next local wall-clock timestamp strictly after `after_ts` (DST-safe)."""
    zone = validate_timezone(tz)
    base_dt = datetime.fromtimestamp(float(after_ts), zone)
    day = base_dt.date()
    for _ in range(15):
        candidate = datetime(day.year, day.month, day.day, hour, minute, 0, 0, tzinfo=zone)
        ok_day = True
        if recurrence == "weekdays":
            ok_day = day.weekday() < 5
        elif recurrence == "weekly" and weekday is not None:
            ok_day = day.weekday() == weekday
        if ok_day and candidate.timestamp() > float(after_ts):
            return candidate.timestamp()
        day += timedelta(days=1)
    fallback = datetime(day.year, day.month, day.day, hour, minute, 0, 0, tzinfo=zone)
    return fallback.timestamp()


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


def _parse_clock_prefix(sub_norm: str) -> tuple[int, int, int] | None:
    """Parse `(hour_24, minute, consumed_len)` from start of `sub_norm`, or None."""
    clock_match = _CLOCK_RE.match(sub_norm)
    if not clock_match:
        return None
    hour = int(clock_match.group(2))
    minute_str = clock_match.group(3)
    ampm = (clock_match.group(4) or "").lower()
    if ampm:
        if not (1 <= hour <= 12):
            return None
        hour = (0 if hour == 12 else hour) if ampm == "am" else (12 if hour == 12 else hour + 12)
    minute = int(minute_str or 0)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute, clock_match.end()


def _match_weekday_prefix(sub_norm: str) -> tuple[int, int] | None:
    low = sub_norm.lower()
    for token, wd in _WEEKDAY_MAP:
        if low.startswith(token):
            end = len(token)
            if end == len(low) or low[end] in " \t:：,-":
                return wd, end
    return None


def parse_when_with_recurrence(
    text: str,
    tz: str = DEFAULT_TIMEZONE,
    *,
    now_ts: float | None = None,
    allow_bare_hour: bool = True,
) -> ParsedReminderWhen:
    """Parse a recurring or one-off English/Persian reminder time prefix."""
    raw = (text or "").strip()
    if not raw:
        return ParsedReminderWhen(ts=None, rest=text)
    norm = raw.translate(FA_DIGITS)
    base_ts = now_ts if now_ts is not None else time.time()
    zone = validate_timezone(tz)

    recurrence: str | None = None
    weekday: int | None = None
    after_prefix = 0

    if m := _WEEKDAYS_PREFIX_RE.match(norm):
        recurrence = "weekdays"
        after_prefix = m.end()
    elif m := _DAILY_PREFIX_RE.match(norm):
        recurrence = "daily"
        after_prefix = m.end()
    elif m := _WEEKLY_PREFIX_RE.match(norm):
        recurrence = "weekly"
        after_prefix = m.end()
    elif m := _EVERY_WORD_RE.match(norm):
        sub = norm[m.end() :]
        wd_hit = _match_weekday_prefix(sub)
        if wd_hit is not None:
            weekday, wd_len = wd_hit
            recurrence = "weekly"
            after_prefix = m.end() + wd_len

    if recurrence is not None:
        rest_after_prefix = norm[after_prefix:]
        ws_len = len(rest_after_prefix) - len(rest_after_prefix.lstrip(" \t"))
        sub_norm = rest_after_prefix[ws_len:]
        extra_consumed = 0
        if recurrence == "weekly" and weekday is None:
            wd_hit = _match_weekday_prefix(sub_norm)
            if wd_hit is not None:
                weekday, wd_len = wd_hit
                after_wd = sub_norm[wd_len:]
                wd_ws = len(after_wd) - len(after_wd.lstrip(" \t"))
                extra_consumed = wd_len + wd_ws
                sub_norm = after_wd[wd_ws:]
        clock = _parse_clock_prefix(sub_norm)
        if clock is None:
            return ParsedReminderWhen(ts=None, rest=text)
        hour, minute, consumed = clock
        if recurrence == "weekly" and weekday is None:
            weekday = datetime.fromtimestamp(base_ts, zone).weekday()
        next_ts = compute_next_occurrence(
            recurrence,
            tz=tz,
            after_ts=base_ts,
            hour=hour,
            minute=minute,
            weekday=weekday,
        )
        tail = raw[after_prefix + ws_len + extra_consumed + consumed :].strip(" :：,-")
        return ParsedReminderWhen(
            ts=next_ts,
            rest=tail,
            recurrence=recurrence,
            hour=hour,
            minute=minute,
            weekday=weekday,
        )

    ts, rest = parse_when(text, tz=tz, now_ts=base_ts, allow_bare_hour=allow_bare_hour)
    return ParsedReminderWhen(ts=ts, rest=rest)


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

    def _resolve_tz(self, rec: dict[str, Any] | None = None) -> str:
        if rec is not None:
            raw_tz = str(rec.get("created_tz") or "").strip()
            if raw_tz:
                try:
                    validate_timezone(raw_tz)
                    return raw_tz
                except ValueError:
                    pass
        _, tz_name, _ = resolve_owner_timezone(self.store.get_settings(), self.config.timezone)
        return tz_name

    def add(
        self,
        ts: float,
        text: str,
        reply_to: int | None = None,
        *,
        created_tz: str | None = None,
        recurrence: str | None = None,
        recur_hour: int | None = None,
        recur_minute: int | None = None,
        recur_weekday: int | None = None,
    ) -> ReminderRecord:
        """Persist a new one-off or recurring reminder with collision-free ID and timezone."""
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
        if recurrence in VALID_RECURRENCES:
            rec["recurrence"] = recurrence
            if recur_hour is not None:
                rec["recur_hour"] = int(recur_hour)
            if recur_minute is not None:
                rec["recur_minute"] = int(recur_minute)
            if recur_weekday is not None:
                rec["recur_weekday"] = int(recur_weekday)
        out = dict(rec)
        self.store.update_dict(self.store.paths.reminders, lambda cur: {**cur, rid: out})
        return rec

    def edit(
        self,
        rid: str,
        *,
        ts: float | None = None,
        text: str | None = None,
        recurrence: Any = _UNSET,
        recur_hour: int | None = None,
        recur_minute: int | None = None,
        recur_weekday: int | None = None,
    ) -> ReminderRecord | None:
        """Atomically update a reminder's schedule, text, or recurrence."""
        affected: list[ReminderRecord | None] = [None]

        def _update(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(rid)
            if not isinstance(rec, dict) or rec.get("done"):
                return cur
            updated = dict(rec)
            if ts is not None:
                updated["ts"] = float(ts)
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
            if text is not None:
                updated["text"] = text
            if recurrence is not _UNSET:
                if recurrence in VALID_RECURRENCES:
                    updated["recurrence"] = recurrence
                    if recur_hour is not None:
                        updated["recur_hour"] = int(recur_hour)
                    if recur_minute is not None:
                        updated["recur_minute"] = int(recur_minute)
                    if recur_weekday is not None:
                        updated["recur_weekday"] = int(recur_weekday)
                    else:
                        updated.pop("recur_weekday", None)
                else:
                    for k in ("recurrence", "recur_hour", "recur_minute", "recur_weekday"):
                        updated.pop(k, None)
            affected[0] = cast(ReminderRecord, updated)
            return {**cur, rid: updated}

        self.store.update_dict(self.store.paths.reminders, _update)
        return affected[0]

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

    def next_pending(self, now: float | None = None) -> ReminderRecord | None:
        """Return earliest active reminder that is undelivered or recurring."""
        _ = now
        for rec in self.list_pending():
            if not rec.get("delivered") or rec.get("recurrence") in VALID_RECURRENCES:
                return rec
        return None

    def _advance_recurrence_fields(self, rec: dict[str, Any], after_ts: float) -> float | None:
        recur = rec.get("recurrence")
        if recur not in VALID_RECURRENCES:
            return None
        tz_name = self._resolve_tz(rec)
        zone = validate_timezone(tz_name)
        orig_ts = float(rec.get("ts") or after_ts)
        orig_dt = datetime.fromtimestamp(orig_ts, zone)
        raw_h = rec.get("recur_hour")
        raw_m = rec.get("recur_minute")
        hour = (
            int(raw_h) if isinstance(raw_h, int) and not isinstance(raw_h, bool) else orig_dt.hour
        )
        minute = (
            int(raw_m) if isinstance(raw_m, int) and not isinstance(raw_m, bool) else orig_dt.minute
        )
        raw_wd = rec.get("recur_weekday")
        weekday = int(raw_wd) if isinstance(raw_wd, int) and not isinstance(raw_wd, bool) else None
        return compute_next_occurrence(
            str(recur),
            tz=tz_name,
            after_ts=after_ts,
            hour=hour,
            minute=minute,
            weekday=weekday,
        )

    def apply_action(
        self,
        action: str,
        rid: str,
        now: float | None = None,
        *,
        snooze_s: float | None = None,
        snooze_preset: str | None = None,
    ) -> ReminderRecord | None:
        """Atomically update or delete a single reminder (`done`, `snz`, `del`, `close`)."""
        current_ts = now if now is not None else time.time()
        affected: list[ReminderRecord | None] = [None]

        def _update(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(rid)
            if not isinstance(rec, dict):
                return cur
            out = dict(cur)
            if action == "done":
                updated = dict(rec)
                for k in (
                    "delivering_token",
                    "delivering_since",
                    "claim_ts",
                    "attempts",
                    "failed",
                    "failed_at",
                ):
                    updated.pop(k, None)
                orig_ts = float(rec.get("ts") or current_ts)
                if rec.get("recurrence") in VALID_RECURRENCES:
                    if orig_ts <= current_ts:
                        next_ts = self._advance_recurrence_fields(rec, max(current_ts, orig_ts))
                        if next_ts is not None:
                            updated["ts"] = next_ts
                    updated["done"] = False
                    updated.pop("delivered", None)
                else:
                    updated["done"] = True
                out[rid] = updated
                affected[0] = cast(ReminderRecord, updated)
            elif action == "close":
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
                if snooze_preset == "10":
                    next_ts = current_ts + 600.0
                elif snooze_preset == "60":
                    next_ts = current_ts + 3600.0
                elif snooze_preset == "tom":
                    tz_name = self._resolve_tz(rec)
                    zone = validate_timezone(tz_name)
                    now_dt = datetime.fromtimestamp(current_ts, zone)
                    tom_day = now_dt.date() + timedelta(days=1)
                    raw_h = rec.get("recur_hour")
                    raw_m = rec.get("recur_minute")
                    h = int(raw_h) if isinstance(raw_h, int) and not isinstance(raw_h, bool) else 9
                    m = int(raw_m) if isinstance(raw_m, int) and not isinstance(raw_m, bool) else 0
                    next_ts = datetime(
                        tom_day.year, tom_day.month, tom_day.day, h, m, 0, 0, tzinfo=zone
                    ).timestamp()
                elif snooze_s is not None:
                    next_ts = current_ts + max(60.0, float(snooze_s))
                else:
                    next_ts = current_ts + self.config.timing.reminder_snooze_s
                updated["ts"] = next_ts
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
                        {"text": t("reminder.btn.snooze_10", ui_lang), "data": f"rem:snz:10:{rid}"},
                    ],
                    [
                        {"text": t("reminder.btn.snooze_60", ui_lang), "data": f"rem:snz:60:{rid}"},
                        {
                            "text": t("reminder.btn.snooze_tom", ui_lang),
                            "data": f"rem:snz:tom:{rid}",
                        },
                    ],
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
                    if updated.get("recurrence") in VALID_RECURRENCES:
                        next_ts = self._advance_recurrence_fields(updated, max(now, orig_ts))
                        if next_ts is not None:
                            updated["ts"] = next_ts
                        updated["last_delivered"] = now
                        updated.pop("delivered", None)
                    else:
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
