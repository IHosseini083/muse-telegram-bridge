"""Verified Muse-side presence tracking and global bot short-description sync.

Honesty invariants:
- `listener_alive` (fresh `loop.heartbeat`) NEVER implies `muse_verified_online`.
- `muse_verified_online` requires a recent timestamp written ONLY by a Muse-side signal:
  worker CLI outbound action (`last_send` / `muse_presence.json`), `tg.py phase`,
  `tg.py muse-ping`, or `hooks/telegram-inbox.sh` waking a worker (`muse.heartbeat`).
- Empty polls and silent heartbeat probe checks NEVER record Muse-side activity.
- Telegram `setMyShortDescription` is GLOBAL to the bot profile (not per-chat), updated
  only on verified state changes with cooldown deduplication.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any

from telegram_bridge.config import BridgeConfig
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.presentation.i18n import DEFAULT_LOCALE, SUPPORTED_LOCALES, t
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import TelegramTransport

_LOGGER = get_logger("telegram_bridge.presence")


@dataclass(frozen=True, slots=True)
class PresenceSnapshot:
    """Point-in-time verified presence state separating listener health from Muse health."""

    muse_verified_online: bool
    last_verified_muse_ts: float | None
    last_verified_source: str
    muse_age_s: float | None
    listener_alive: bool
    loop_age_s: float | None
    short_desc_state: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "muse_verified_online": self.muse_verified_online,
            "last_verified_muse_ts": self.last_verified_muse_ts,
            "last_verified_source": self.last_verified_source,
            "muse_age_s": round(self.muse_age_s, 1) if self.muse_age_s is not None else None,
            "listener_alive": self.listener_alive,
            "loop_age_s": round(self.loop_age_s, 1) if self.loop_age_s is not None else None,
            "short_desc_state": self.short_desc_state,
        }


class PresenceService:
    """Tracks verified Muse-side signals and syncs the global bot short description."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        *,
        clock_fn: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.store = store
        self._clock = clock_fn

    def record_verified_muse_activity(
        self,
        source: str,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Record verified activity from the Muse side (never from listener polling or probes)."""
        current_ts = float(now) if now is not None else float(self._clock())
        return self.store.record_muse_activity(source=source, now=current_ts)

    def _read_muse_heartbeat_mtime(self) -> float:
        path = self.store.paths.muse_heartbeat
        try:
            return float(path.stat().st_mtime)
        except OSError:
            return 0.0

    def snapshot(self, now: float | None = None) -> PresenceSnapshot:
        """Compute verified presence without ever equating listener-up with Muse-awake."""
        current_ts = float(now) if now is not None else float(self._clock())
        rec = self.store.read_muse_presence()
        pres_ts = float(rec.get("last_verified_muse_ts") or 0.0)
        pres_src = str(rec.get("last_verified_source") or "")
        last_send_ts = float(self.store.read_last_send() or 0.0)
        muse_hb_ts = self._read_muse_heartbeat_mtime()

        best_ts = 0.0
        best_src = ""
        for ts_val, src_name in (
            (pres_ts, pres_src or "muse_presence"),
            (last_send_ts, "last_send"),
            (muse_hb_ts, "muse_hook"),
        ):
            if ts_val > best_ts:
                best_ts = ts_val
                best_src = src_name

        if best_ts > 0.0:
            muse_age = max(0.0, current_ts - best_ts)
            muse_online = muse_age <= self.config.timing.muse_online_fresh_s
            last_ts: float | None = best_ts
        else:
            muse_age = None
            muse_online = False
            last_ts = None

        loop_age = self.store.file_age(self.store.paths.loop_heartbeat, current_ts)
        listener_alive = loop_age is not None and loop_age <= self.config.timing.loop_hb_stale_s
        short_desc_state = str(rec.get("last_short_desc_state") or "")
        return PresenceSnapshot(
            muse_verified_online=muse_online,
            last_verified_muse_ts=last_ts,
            last_verified_source=best_src if last_ts is not None else "none",
            muse_age_s=muse_age,
            listener_alive=listener_alive,
            loop_age_s=loop_age,
            short_desc_state=short_desc_state,
        )

    def sync_short_description(
        self,
        transport: TelegramTransport,
        *,
        now: float | None = None,
        force_offline: bool = False,
        timeout: int | None = None,
    ) -> bool:
        """Update global bot short description ONLY on verified presence transitions.

        Note: Telegram's `setMyShortDescription` is global to the bot profile (not per-chat).
        Returns True if an API sync was performed and succeeded.
        """
        settings = self.store.get_settings()
        if not settings.get("presence_short_desc", True):
            return False

        current_ts = float(now) if now is not None else float(self._clock())
        snap = self.snapshot(current_ts)
        desired = (
            "offline" if force_offline else ("online" if snap.muse_verified_online else "offline")
        )

        rec = self.store.read_muse_presence()
        prev_state = str(rec.get("last_short_desc_state") or "")
        prev_ts = float(rec.get("last_short_desc_ts") or 0.0)
        if desired == prev_state:
            return False

        in_cooldown = (
            prev_ts > 0.0 and (current_ts - prev_ts) < self.config.timing.short_desc_cooldown_s
        )
        if in_cooldown and not (force_offline and prev_state == "online"):
            return False

        all_ok = True
        for locale in SUPPORTED_LOCALES:
            text = t(f"profile.short.{desired}", locale)[:120]
            res = transport.call(
                "setMyShortDescription",
                {"short_description": text, "language_code": locale},
                timeout=timeout,
                no_log=True,
            )
            if not res.get("ok"):
                all_ok = False
        default_text = t(f"profile.short.{desired}", DEFAULT_LOCALE)[:120]
        res_def = transport.call(
            "setMyShortDescription",
            {"short_description": default_text},
            timeout=timeout,
            no_log=True,
        )
        if not res_def.get("ok"):
            all_ok = False

        if all_ok:
            with suppress(OSError):
                self.store.update_dict(
                    self.store.paths.muse_presence,
                    lambda cur: {
                        **cur,
                        "last_short_desc_state": desired,
                        "last_short_desc_ts": current_ts,
                    },
                )
            log_event(
                _LOGGER,
                logging.INFO,
                "short_desc_updated",
                state=desired,
                previous=prev_state or "unset",
                source=snap.last_verified_source,
            )
            if prev_state != desired:
                log_event(
                    _LOGGER,
                    logging.INFO,
                    "presence_changed",
                    from_state=prev_state or "unset",
                    to_state=desired,
                    source=snap.last_verified_source,
                )
        return all_ok
