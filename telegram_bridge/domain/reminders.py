"""Persian and English reminder time parsing and zero-token reminder delivery."""

from __future__ import annotations

import html
import re
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram_bridge.config import DEFAULT_TIMEZONE, BridgeConfig
from telegram_bridge.presentation.i18n import t
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse

FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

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
    try:
        zone = ZoneInfo(tz)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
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

    def add(self, ts: float, text: str, reply_to: int | None = None) -> dict[str, Any]:
        """Persist a new reminder with a collision-free ID."""
        rid = uuid.uuid4().hex[:10]
        rec: dict[str, Any] = {
            "id": rid,
            "ts": float(ts),
            "text": text,
            "reply_to": reply_to,
            "done": False,
        }
        self.store.update_dict(self.store.paths.reminders, lambda cur: {**cur, rid: rec})
        return rec

    def list_pending(self) -> list[dict[str, Any]]:
        """Return active (not done) reminders sorted by scheduled timestamp."""
        rems = self.store.read_dict(self.store.paths.reminders)
        pending = [
            r for r in rems.values() if isinstance(r, dict) and not r.get("done") and "ts" in r
        ]
        return sorted(pending, key=lambda item: float(item["ts"]))

    def apply_action(
        self, action: str, rid: str, now: float | None = None
    ) -> dict[str, Any] | None:
        """Atomically update or delete a single reminder (`done`, `snz`, `del`, `close`)."""
        current_ts = now if now is not None else time.time()
        affected: list[dict[str, Any] | None] = [None]

        def _update(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(rid)
            if not isinstance(rec, dict):
                return cur
            out = dict(cur)
            if action in ("done", "close"):
                updated = dict(rec)
                updated["done"] = True
                out[rid] = updated
                affected[0] = updated
            elif action == "snz":
                updated = dict(rec)
                updated["ts"] = current_ts + self.config.timing.reminder_snooze_s
                updated["done"] = False
                updated.pop("delivered", None)
                out[rid] = updated
                affected[0] = updated
            elif action == "del":
                affected[0] = dict(rec)
                out.pop(rid, None)
            return out

        self.store.update_dict(self.store.paths.reminders, _update)
        return affected[0]

    def tick(
        self,
        now: float,
        send_fn: Callable[..., ApiResponse],
    ) -> int:
        """Deliver due reminders without clobbering reminders added during network I/O."""
        snapshot = self.store.read_dict(self.store.paths.reminders)
        due: list[tuple[str, dict[str, Any]]] = []
        for rid, rec in snapshot.items():
            if not isinstance(rec, dict):
                continue
            if rec.get("done") or rec.get("delivered"):
                continue
            ts = rec.get("ts")
            if isinstance(ts, (int, float)) and float(ts) <= now:
                due.append((str(rid), rec))

        delivered_count = 0
        ui_lang = self.store.resolve_language()
        for rid, rec in due:
            scheduled = float(rec["ts"])
            late = (
                t("reminder.late_note", ui_lang)
                if now - scheduled > self.config.timing.reminder_late_s
                else ""
            )
            body = t(
                "reminder.deliver",
                ui_lang,
                text=html.escape(str(rec.get("text") or "")),
                late=late,
            )
            # Reminders always ring normally (disable_notification=False overrides quiet hours).
            res = send_fn(
                self.config.owner_id,
                body,
                reply_to=rec.get("reply_to"),
                disable_notification=False,
                buttons=[
                    [
                        {"text": t("reminder.btn.done", ui_lang), "data": f"rem:done:{rid}"},
                        {"text": t("reminder.btn.snooze", ui_lang), "data": f"rem:snz:{rid}"},
                    ]
                ],
            )
            ok = bool(res.get("ok"))
            if ok:
                delivered_count += 1

            def _mark(
                cur: dict[str, Any], target_id: str = rid, succeeded: bool = ok
            ) -> dict[str, Any]:
                existing = cur.get(target_id)
                if not isinstance(existing, dict):
                    return cur
                updated = dict(existing)
                if succeeded:
                    updated["delivered"] = now
                else:
                    updated["ts"] = now + self.config.timing.reminder_retry_s
                return {**cur, target_id: updated}

            self.store.update_dict(self.store.paths.reminders, _mark)

        return delivered_count
