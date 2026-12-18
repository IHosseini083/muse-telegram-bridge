"""Strict owner IANA timezone validation and local wall-clock conversions.

Invariant 12:
- Every wall-clock feature evaluates in the owner's configured IANA timezone.
- Instants are stored internally as UTC epoch seconds; durations use monotonic clocks.
- Invalid timezones fail visibly (ValidationError) rather than silently falling back to UTC
  or the VM's local timezone.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram_bridge.errors import ValidationError
from telegram_bridge.logging_utils import get_logger, log_event

_LOGGER = get_logger("telegram_bridge.tz")
_HHMM_RE = re.compile(r"^(\d{2}):(\d{2})$")


def validate_timezone(name: str) -> ZoneInfo:
    """Validate an IANA timezone name strictly, raising ValidationError if invalid."""
    if not isinstance(name, str) or not name.strip():
        raise ValidationError("invalid IANA timezone: empty")
    cleaned = name.strip()
    try:
        return ZoneInfo(cleaned)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValidationError(f"invalid IANA timezone: {cleaned!r}") from exc


def resolve_owner_timezone(
    settings: Mapping[str, Any],
    default_tz: str,
) -> tuple[ZoneInfo, str, str | None]:
    """Resolve owner timezone from settings, logging loudly on an invalid stored value.

    Falls back ONLY to a validated `default_tz` (never silently to VM timezone or raw UTC
    unless `default_tz` itself is explicitly valid). Returns `(zone, tz_name, error_detail)`.
    """
    raw = settings.get("timezone")
    if isinstance(raw, str) and raw.strip():
        candidate = raw.strip()
        try:
            return validate_timezone(candidate), candidate, None
        except ValidationError as exc:
            log_event(
                _LOGGER,
                logging.ERROR,
                "timezone_invalid",
                timezone=candidate,
                fallback=default_tz,
                error=str(exc),
            )
            default_zone = validate_timezone(default_tz)
            return default_zone, default_tz.strip(), str(exc)

    default_zone = validate_timezone(default_tz)
    return default_zone, default_tz.strip(), None


def local_now(tz_name: str, now_ts: float | None = None) -> datetime:
    """Convert UTC epoch `now_ts` (or current time) into the validated owner timezone."""
    zone = validate_timezone(tz_name)
    ts = time.time() if now_ts is None else float(now_ts)
    return datetime.fromtimestamp(ts, zone)


def format_local_time(ts: float, tz_name: str, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """Format a UTC epoch timestamp in the validated owner IANA timezone."""
    return local_now(tz_name, ts).strftime(fmt)


def parse_hhmm(value: str) -> tuple[int, int] | None:
    """Parse HH:MM clock strings (00:00..23:59, or 24:00 as end-of-day boundary)."""
    if not isinstance(value, str):
        return None
    match = _HHMM_RE.match(value.strip())
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    if hour == 24 and minute == 0:
        return 24, 0
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour, minute
    return None


def is_in_clock_window(now_dt: datetime, start_hhmm: str, end_hhmm: str) -> bool:
    """Return True if `now_dt`'s wall-clock time falls in `[start_hhmm, end_hhmm)`.

    Supports overnight ranges (e.g. `23:00`–`07:30`), `00:00`–`07:00`, and `00:00`–`24:00`.
    Equal bounds return False (empty window rather than 24-hour match).
    """
    start = parse_hhmm(start_hhmm)
    end = parse_hhmm(end_hhmm)
    if start is None or end is None:
        return False
    start_min = start[0] * 60 + start[1]
    end_min = end[0] * 60 + end[1]
    if start_min == end_min:
        return False
    now_min = now_dt.hour * 60 + now_dt.minute
    if start_min < end_min:
        return start_min <= now_min < end_min
    return now_min >= start_min or now_min < end_min
