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
    """Resolve owner timezone from settings, failing loudly on invalid or unset values.

    Never silently defaults to VM timezone or UTC when unset; returns `"UNSET"` with an
    explicit `error_detail` (plus ZoneInfo('UTC') strictly for non-crashing formatting).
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
                fallback=default_tz or "UNSET",
                error=str(exc),
            )
            if isinstance(default_tz, str) and default_tz.strip():
                try:
                    return validate_timezone(default_tz), default_tz.strip(), str(exc)
                except ValidationError:
                    pass
            return ZoneInfo("UTC"), "UNSET", f"{exc}; no valid fallback timezone configured"

    if isinstance(default_tz, str) and default_tz.strip():
        try:
            return validate_timezone(default_tz), default_tz.strip(), None
        except ValidationError as exc:
            log_event(
                _LOGGER,
                logging.ERROR,
                "timezone_invalid",
                timezone=default_tz,
                fallback="UNSET",
                error=str(exc),
            )
            return ZoneInfo("UTC"), "UNSET", str(exc)

    msg = "owner timezone is not configured (set TG_TIMEZONE or /timezone <IANA>)"
    log_event(
        _LOGGER,
        logging.ERROR,
        "timezone_invalid",
        timezone="",
        fallback="UNSET",
        error=msg,
    )
    return ZoneInfo("UTC"), "UNSET", msg


def local_now(tz: str | ZoneInfo, now_ts: float | None = None) -> datetime:
    """Convert UTC epoch `now_ts` (or current time) into the validated owner timezone."""
    zone = tz if isinstance(tz, ZoneInfo) else validate_timezone(tz)
    ts = time.time() if now_ts is None else float(now_ts)
    return datetime.fromtimestamp(ts, zone)


def format_local_time(ts: float, tz: str | ZoneInfo, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """Format a UTC epoch timestamp in the validated owner IANA timezone."""
    return local_now(tz, ts).strftime(fmt)


def format_utc_offset(dt: datetime) -> str:
    """Format a timezone-aware datetime's UTC offset as `UTC±HH:MM` (e.g. `UTC+03:30`)."""
    offset = dt.utcoffset()
    if offset is None:
        return "UTC+00:00"
    total_minutes = round(offset.total_seconds() / 60)
    sign = "+" if total_minutes >= 0 else "-"
    abs_min = abs(total_minutes)
    hours, minutes = divmod(abs_min, 60)
    return f"UTC{sign}{hours:02d}:{minutes:02d}"


def format_tz_label(dt: datetime, tz_name: str) -> str:
    """Format active IANA timezone together with UTC offset (e.g. `Asia/Tehran, UTC+03:30`)."""
    return f"{tz_name}, {format_utc_offset(dt)}"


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
