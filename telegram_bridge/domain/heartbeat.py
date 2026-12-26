"""Silent heartbeat, presence lease, 12h inactivity cutoff, and adaptive sleep policy."""

from __future__ import annotations

import contextlib
import html
import logging
import os
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from telegram_bridge.config import (
    BridgeConfig,
    normalize_probe_min_interval_min,
    resolve_max_probes_per_day,
)
from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.reminders import ReminderService
from telegram_bridge.errors import ErrorClass, ValidationError
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.models import (
    HeartbeatSnapshot,
    HeartbeatState,
    HeartbeatWakeRecord,
    InboxItem,
    ProbeResult,
)
from telegram_bridge.presentation.i18n import (
    bidi_ltr,
    format_language_mode_label,
    normalize_locale,
    t,
)
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import StateStore
from telegram_bridge.tz import format_local_time, is_in_clock_window, resolve_owner_timezone

_LOGGER = get_logger("telegram_bridge.heartbeat")
_MIN_PROBE_FLOOR_S = 300.0  # Never probe more frequently than once per 5 minutes.
_DURATION_RE = re.compile(r"^(\d+)\s*(m|min|mins|h|hr|hrs|d)?$", re.I)
_BLOCKING_OR_PAUSED_SKIP_REASONS: frozenset[str] = frozenset(
    {
        "daily_wake_cap",
        "dormant_cutoff",
        "sleep_threshold",
        "timezone_unset",
        "no_owner_interaction",
        "kill_switch",
    }
)


def _boottime_now() -> float:
    """Return monotonic seconds elapsed including VM suspend when OS supports CLOCK_BOOTTIME."""
    clock_gettime = getattr(time, "clock_gettime", None)
    boottime_id = getattr(time, "CLOCK_BOOTTIME", None)
    if callable(clock_gettime) and isinstance(boottime_id, int):
        try:
            return float(clock_gettime(boottime_id))
        except OSError:
            pass
    return float(time.monotonic())


def _read_boot_id() -> str:
    """Return Linux kernel boot UUID when available to detect VM reboots safely."""
    try:
        with open("/proc/sys/kernel/random/boot_id", encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


class PresenceState(StrEnum):
    """Explicit bridge presence & heartbeat state machine."""

    AWAKE = "awake"
    LEASE_ACTIVE = "lease_active"
    IDLE = "idle"
    SLEEP_ALLOWED = "sleep_allowed"
    ASLEEP_UNKNOWN = "asleep_unknown"
    PROBING = "probing"
    DEGRADED = "degraded"
    DORMANT_MANUAL_WAKE = "dormant_manual_wake"


@dataclass(frozen=True, slots=True)
class ProbeDecision:
    """Result of evaluating whether a scheduled heartbeat probe may run."""

    allowed: bool
    state: PresenceState
    reason: str
    next_probe_at: float | None
    interval_s: float
    threshold_min: int


@dataclass(frozen=True, slots=True)
class HealthDiagnosis:
    """Distinguished root-cause classification for `/diag` and `/panel`."""

    fault: str  # healthy | vm_sleep | listener_crash | telegram_outage | hook_stall
    verdict_key: str
    fault_key: str


def parse_awake_duration(raw: str) -> float | None:
    """Parse `/awake` duration tokens like `2h`, `90m`, `30` (minutes), `1d` into seconds."""
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return None
    match = _DURATION_RE.match(cleaned)
    if not match:
        return None
    amount = int(match.group(1))
    unit = (match.group(2) or "m").lower()
    if amount <= 0:
        return None
    if unit.startswith("h"):
        return float(amount * 3600)
    if unit == "d":
        return float(amount * 86400)
    return float(amount * 60)


def _format_duration_short(seconds: float, lang: str) -> str:
    secs = max(0, int(seconds))
    mins, rem_s = divmod(secs, 60)
    hrs, rem_m = divmod(mins, 60)
    if lang == "fa":
        if hrs > 0:
            return bidi_ltr(f"{hrs}h {rem_m}m")
        if mins > 0:
            return bidi_ltr(f"{mins}m")
        return bidi_ltr(f"{rem_s}s")
    if hrs > 0:
        return f"{hrs}h {rem_m}m"
    if mins > 0:
        return f"{mins}m"
    return f"{rem_s}s"


class HeartbeatService:
    """Manages presence leases, 12h cutoff, adaptive sleep tiers, and silent wakes."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        *,
        reminders: ReminderService | None = None,
        approvals: ApprovalService | None = None,
        metrics: MetricsStore | None = None,
        clock_fn: Callable[[], float] = time.time,
        mono_fn: Callable[[], float] = _boottime_now,
    ) -> None:
        self.config = config
        self.store = store
        self.reminders = reminders or ReminderService(config, store)
        self.approvals = approvals or ApprovalService(config, store)
        self.metrics = metrics or MetricsStore(store)
        self._clock = clock_fn
        self._mono = mono_fn
        self._degraded_logged: set[str] = set()

    def _now_utc(self, now: float | None) -> float:
        return float(now) if now is not None else float(self._clock())

    def _now_mono(self, mono: float | None, now_utc: float | None = None) -> float:
        if mono is not None:
            return float(mono)
        # If caller supplied a synthetic wall clock in tests without now_mono while using the
        # default OS boottime clock, align synthetic elapsed time relative to the last record.
        if (
            now_utc is not None
            and self._mono is _boottime_now
            and abs(float(now_utc) - float(self._clock())) > 5.0
        ):
            hb = self._read_hb()
            last_ts = float(hb.get("last_owner_interaction_ts") or 0.0)
            last_mono = hb.get("last_owner_interaction_mono")
            if (
                last_ts > 0.0
                and isinstance(last_mono, (int, float))
                and not isinstance(last_mono, bool)
            ):
                return float(last_mono) + max(0.0, float(now_utc) - last_ts)
        return float(self._mono())

    def _same_boot(self, hb: Mapping[str, Any]) -> bool:
        cur_boot = _read_boot_id()
        rec_boot = str(hb.get("last_owner_boot_id") or "")
        return (not cur_boot) or (not rec_boot) or (cur_boot == rec_boot)

    def _elapsed_since_owner(self, hb: Mapping[str, Any], now: float, mono: float) -> float:
        last_ts = float(hb.get("last_owner_interaction_ts") or 0.0)
        last_mono = hb.get("last_owner_interaction_mono")
        if (
            self._same_boot(hb)
            and isinstance(last_mono, (int, float))
            and not isinstance(last_mono, bool)
            and mono >= float(last_mono)
        ):
            return float(mono) - float(last_mono)
        return max(0.0, now - last_ts) if last_ts > 0.0 else 0.0

    def _read_hb(self) -> HeartbeatState:
        return dict(self.store.read_dict(self.store.paths.heartbeat))  # type: ignore[return-value]

    def _update_hb(self, updater: Callable[[dict[str, Any]], dict[str, Any]]) -> HeartbeatState:
        return dict(self.store.update_dict(self.store.paths.heartbeat, updater))  # type: ignore[return-value]

    def _effective_policy_bounds(
        self, settings: Mapping[str, Any], hb: Mapping[str, Any]
    ) -> tuple[str, str, int, int]:
        quiet_from = str(settings.get("sleep_quiet_from") or "00:00")
        quiet_to = str(settings.get("sleep_quiet_to") or "07:00")
        day_min = max(30, int(settings.get("idle_threshold_day_min") or 240))
        night_min = max(15, int(settings.get("idle_threshold_night_min") or 90))
        if settings.get("learned_routine_enabled"):
            l_from = hb.get("learned_quiet_from")
            l_to = hb.get("learned_quiet_to")
            l_day = hb.get("learned_idle_day_min")
            l_night = hb.get("learned_idle_night_min")
            if isinstance(l_from, str) and isinstance(l_to, str):
                quiet_from, quiet_to = l_from, l_to
            if isinstance(l_day, (int, float)):
                day_min = max(60, min(480, int(l_day)))
            if isinstance(l_night, (int, float)):
                night_min = max(30, min(180, int(l_night)))
        return quiet_from, quiet_to, day_min, night_min

    def record_owner_interaction(
        self,
        now_utc: float | None = None,
        now_mono: float | None = None,
    ) -> HeartbeatState:
        """Extend full-rate lease and reset the 12h inactivity cutoff on owner activity ONLY."""
        now = self._now_utc(now_utc)
        mono = self._now_mono(now_mono, now_utc)
        settings = self.store.get_settings()
        lease_s = max(60.0, float(settings.get("lease_duration_min") or 120) * 60.0)
        cutoff_s = max(3600.0, float(settings.get("inactivity_cutoff_hours") or 12) * 3600.0)
        effective_lease_s = min(lease_s, cutoff_s)
        boot_id = _read_boot_id()

        # Coalesce rapid live wall-clock bursts when already in an active lease with no state
        # transition or routine histogram update (always persist immediately on explicit timestamps,
        # transitions, probe resets, or after 5s).
        if now_utc is None and now_mono is None and not settings.get("learned_routine_enabled"):
            cur = self._read_hb()
            last_ts = float(cur.get("last_owner_interaction_ts") or 0.0)
            if (
                cur.get("state") == PresenceState.LEASE_ACTIVE.value
                and not cur.get("dormant")
                and not cur.get("sleep_allowed_latched")
                and int(cur.get("consecutive_empty_probes") or 0) == 0
                and int(cur.get("consecutive_failed_probes") or 0) == 0
                and float(cur.get("lease_duration_s") or 0.0) == effective_lease_s
                and (not cur.get("last_owner_boot_id") or cur.get("last_owner_boot_id") == boot_id)
                and 0.0 <= (now - last_ts) < 5.0
            ):
                return cur

        zone, _tz_name, _err = resolve_owner_timezone(settings, self.config.timezone)
        local_dt = datetime.fromtimestamp(now, zone)
        was_dormant = False

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            nonlocal was_dormant
            was_dormant = bool(cur.get("dormant"))
            out = dict(cur)
            out["last_owner_interaction_ts"] = now
            out["last_owner_interaction_mono"] = mono
            out["last_owner_boot_id"] = boot_id
            out["lease_duration_s"] = effective_lease_s
            out["lease_expires_ts"] = max(
                float(cur.get("lease_expires_ts") or 0.0), now + effective_lease_s
            )
            out["dormant"] = False
            out["sleep_allowed_latched"] = False
            out["consecutive_empty_probes"] = 0
            out["consecutive_failed_probes"] = 0
            if was_dormant or cur.get("state") != PresenceState.LEASE_ACTIVE.value:
                out["state"] = PresenceState.LEASE_ACTIVE.value
                out["state_reason"] = "active_lease"
                out["state_since_ts"] = now

            if settings.get("learned_routine_enabled"):
                hist = (
                    dict(cur["owner_hour_histogram"])
                    if isinstance(cur.get("owner_hour_histogram"), dict)
                    else {}
                )
                hr_key = str(local_dt.hour)
                hist[hr_key] = int(hist.get(hr_key, 0)) + 1
                out["owner_hour_histogram"] = hist
                self._apply_learned_routine(out, hist, settings)
            return out

        updated = self._update_hb(_apply)
        if was_dormant:
            if settings.get("heartbeat_enabled"):
                self._request_probe_provision(now, reason="dormancy_rearm")
            log_event(_LOGGER, logging.INFO, "heartbeat_rearmed", trigger="owner_interaction")
        return updated

    def _apply_learned_routine(
        self,
        hb: dict[str, Any],
        hist: Mapping[str, int],
        settings: Mapping[str, Any],
    ) -> None:
        total = sum(int(v) for v in hist.values())
        if total < 20:
            return
        # Find the quietest contiguous 6-hour overnight window from the local histogram.
        best_start = 0
        best_count = None
        for start_hr in range(24):
            window_sum = sum(int(hist.get(str((start_hr + offset) % 24), 0)) for offset in range(6))
            if best_count is None or window_sum < best_count:
                best_count = window_sum
                best_start = start_hr
        end_hr = (best_start + 6) % 24
        hb["learned_quiet_from"] = f"{best_start:02d}:00"
        hb["learned_quiet_to"] = f"{end_hr:02d}:00"
        base_day = int(settings.get("idle_threshold_day_min") or 240)
        base_night = int(settings.get("idle_threshold_night_min") or 90)
        hb["learned_idle_day_min"] = max(60, min(480, base_day))
        hb["learned_idle_night_min"] = max(30, min(180, base_night))

    def reset_learned_routine(self) -> HeartbeatState:
        """Clear learned sleep histogram and adapted thresholds."""

        def _clear(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            out["owner_hour_histogram"] = {}
            out.pop("learned_quiet_from", None)
            out.pop("learned_quiet_to", None)
            out.pop("learned_idle_day_min", None)
            out.pop("learned_idle_night_min", None)
            return out

        return self._update_hb(_clear)

    def set_awake_lease(
        self,
        duration_s: float,
        *,
        now_utc: float | None = None,
        now_mono: float | None = None,
    ) -> tuple[float, bool]:
        """Set explicit `/awake` lease, clamping strictly to the remaining 12h inactivity cutoff."""
        now = self._now_utc(now_utc)
        mono = self._now_mono(now_mono, now_utc)
        settings = self.store.get_settings()
        cutoff_s = max(3600.0, float(settings.get("inactivity_cutoff_hours") or 12) * 3600.0)
        requested = max(60.0, float(duration_s))
        clamped_flag = [False]
        expiry_out = [now]
        was_dormant_awake = [False]
        boot_id = _read_boot_id()

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            was_dormant_awake[0] = bool(cur.get("dormant"))
            last_owner = float(cur.get("last_owner_interaction_ts") or 0.0)
            elapsed = self._elapsed_since_owner(cur, now, mono)
            if bool(cur.get("dormant")) or last_owner <= 0.0 or elapsed >= cutoff_s:
                out["last_owner_interaction_ts"] = now
                out["last_owner_interaction_mono"] = mono
                out["last_owner_boot_id"] = boot_id
                remaining_budget = cutoff_s
            else:
                remaining_budget = max(0.0, cutoff_s - elapsed)

            effective_dur = min(requested, remaining_budget)
            clamped_flag[0] = requested > remaining_budget + 1e-6
            effective_until = now + effective_dur
            effective_mono_until = mono + effective_dur
            expiry_out[0] = effective_until
            out["explicit_awake_until"] = effective_until
            out["explicit_awake_mono_until"] = effective_mono_until
            out["lease_expires_ts"] = max(
                float(cur.get("lease_expires_ts") or 0.0), effective_until
            )
            out["dormant"] = False
            out["sleep_allowed_latched"] = False
            out["state"] = PresenceState.LEASE_ACTIVE.value
            out["state_reason"] = "explicit_awake"
            out["state_since_ts"] = now
            return out

        self._update_hb(_apply)
        if was_dormant_awake[0] and settings.get("heartbeat_enabled"):
            self._request_probe_provision(now, reason="dormancy_rearm")
            log_event(_LOGGER, logging.INFO, "heartbeat_rearmed", trigger="explicit_awake")
        return expiry_out[0], clamped_flag[0]

    def clear_awake_lease(
        self, now_utc: float | None = None, now_mono: float | None = None
    ) -> None:
        """Clear explicit `/awake` lease (`/awake off`)."""
        now = self._now_utc(now_utc)
        _ = self._now_mono(now_mono, now_utc)

        def _clear(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            out["explicit_awake_until"] = 0.0
            out["explicit_awake_mono_until"] = 0.0
            out["lease_expires_ts"] = min(float(cur.get("lease_expires_ts") or 0.0), now)
            return out

        self._update_hb(_clear)

    def _stale_threshold_s(self, settings: Mapping[str, Any]) -> float:
        base_min = normalize_probe_min_interval_min(settings.get("probe_min_interval_min"))
        return max(1800.0, float(base_min * 60) * 3.0)

    def _touch_probe_file(self, path: Path, now: float) -> None:
        self.store.touch_heartbeat(path, now)
        with contextlib.suppress(OSError):
            os.utime(path, (now, now))

    def _last_cron_ts(self, hb: Mapping[str, Any]) -> float:
        rec_ts = float(hb.get("last_probe_cron_ts") or 0.0)
        file_ts = 0.0
        with contextlib.suppress(OSError):
            file_ts = float(self.store.paths.probe_cron_heartbeat.stat().st_mtime)
        return max(rec_ts, file_ts)

    def _request_probe_provision(self, now: float, *, reason: str) -> HeartbeatState:
        def _req(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            out["probe_provisioning_state"] = "pending_provision"
            out["probe_requested_at"] = now
            out["probe_stale_notified_ts"] = 0.0
            out["probe_reprovision_requested"] = False
            return out

        res = self._update_hb(_req)
        log_event(_LOGGER, logging.INFO, "heartbeat_probe_provision_requested", reason=reason)
        return res

    def set_enabled(self, enabled: bool, now_utc: float | None = None) -> HeartbeatState:
        """Immediate kill switch (`/heartbeat off` or enable) with durable probe lifecycle."""
        now = self._now_utc(now_utc)
        prev_enabled = bool(self.store.get_settings().get("heartbeat_enabled", False))
        settings = self.store.update_settings({"heartbeat_enabled": bool(enabled)})
        stale_thr = self._stale_threshold_s(settings)
        log_event(_LOGGER, logging.INFO, "heartbeat_kill_switch", enabled=bool(enabled))
        requested_event: list[str] = []

        def _mark(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            prov_state = str(cur.get("probe_provisioning_state") or "none")
            probe_id = str(cur.get("probe_id") or "")
            best_ts = max(
                float(cur.get("last_probe_ts") or 0.0),
                float(cur.get("probe_last_verified_ts") or 0.0),
                self._last_cron_ts(cur),
            )
            is_fresh_active = (
                prov_state == "verified_active" and best_ts > 0.0 and (now - best_ts) <= stale_thr
            )
            if enabled:
                if not is_fresh_active:
                    out["probe_provisioning_state"] = "pending_provision"
                    out["probe_requested_at"] = now
                    out["probe_stale_notified_ts"] = 0.0
                    out["probe_reprovision_requested"] = False
                    requested_event.append("provision")
            else:
                out["state"] = PresenceState.AWAKE.value
                out["state_reason"] = "kill_switch"
                out["state_since_ts"] = now
                out["probe_stale_notified_ts"] = 0.0
                out["probe_reprovision_requested"] = False
                if (
                    prev_enabled
                    or probe_id
                    or prov_state in ("verified_active", "stale", "pending_provision")
                ):
                    out["probe_provisioning_state"] = "pending_removal"
                    out["probe_requested_at"] = now
                    requested_event.append("removal")
            return out

        res = self._update_hb(_mark)
        if "provision" in requested_event:
            log_event(
                _LOGGER, logging.INFO, "heartbeat_probe_provision_requested", reason="enabled"
            )
        elif "removal" in requested_event:
            log_event(_LOGGER, logging.INFO, "heartbeat_probe_removal_requested", reason="disabled")
        return res

    def record_probe_provisioned(
        self,
        probe_id: str,
        schedule: str,
        now_utc: float | None = None,
    ) -> HeartbeatState:
        """Record worker-verified creation/check of the external scheduled wake probe."""
        pid = probe_id.strip()[:128]
        sched = schedule.strip()[:128]
        if not pid:
            raise ValidationError("probe_id must be non-empty")
        if not sched:
            raise ValidationError("schedule must be non-empty")
        now = self._now_utc(now_utc)

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            out["probe_provisioning_state"] = "verified_active"
            out["probe_id"] = pid
            out["probe_schedule"] = sched
            out["probe_last_verified_ts"] = now
            out["probe_stale_notified_ts"] = 0.0
            out["probe_reprovision_requested"] = False
            out["last_probe_skip_reason"] = ""
            out["last_probe_skip_ts"] = 0.0
            out["consecutive_skipped_probes"] = 0
            return out

        updated = self._update_hb(_apply)
        self._touch_probe_file(self.store.paths.probe_heartbeat, now)
        self.store.record_muse_activity(source="probe_provisioned", now=now)
        log_event(
            _LOGGER,
            logging.INFO,
            "heartbeat_probe_provisioned",
            probe_id=pid,
            schedule=sched,
        )
        return updated

    def record_probe_removed(
        self,
        probe_id: str = "",
        now_utc: float | None = None,
    ) -> HeartbeatState:
        """Record worker-verified removal/disabling of the external scheduled wake probe."""
        now = self._now_utc(now_utc)
        removed_id = probe_id.strip()[:128]

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            out["probe_provisioning_state"] = "removed"
            out["probe_id"] = ""
            out["probe_schedule"] = ""
            out["probe_last_verified_ts"] = now
            out["probe_stale_notified_ts"] = 0.0
            out["probe_reprovision_requested"] = False
            out["last_probe_cron_ts"] = 0.0
            out["last_probe_skip_reason"] = ""
            out["last_probe_skip_ts"] = 0.0
            out["consecutive_skipped_probes"] = 0
            return out

        updated = self._update_hb(_apply)
        with contextlib.suppress(OSError):
            self.store.paths.probe_heartbeat.unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            self.store.paths.probe_cron_heartbeat.unlink(missing_ok=True)
        self.store.record_muse_activity(source="probe_removed", now=now)
        log_event(_LOGGER, logging.INFO, "heartbeat_probe_removed", probe_id=removed_id)
        return updated

    def pending_probe_action(self, now_utc: float | None = None) -> dict[str, Any] | None:
        """Return durable probe provisioning/removal directive for the next worker wake."""
        now = self._now_utc(now_utc)
        settings = self.store.get_settings()
        hb = self._read_hb()
        enabled = bool(settings.get("heartbeat_enabled", False))
        state, _best_ts = self.probe_schedule_state(now)
        base_min = normalize_probe_min_interval_min(settings.get("probe_min_interval_min"))
        if enabled and (
            state in ("pending_provision", "stale") or bool(hb.get("probe_reprovision_requested"))
        ):
            return {
                "action": "provision",
                "reason": "stale_repair" if state == "stale" else "requested",
                "probe_id": str(hb.get("probe_id") or ""),
                "interval_min": base_min,
            }
        if not enabled and state == "pending_removal":
            return {
                "action": "remove",
                "probe_id": str(hb.get("probe_id") or ""),
            }
        return None

    def check_probe_health(self, now_utc: float | None = None) -> bool:
        """Detect stale probe while heartbeat is on; alerts ONCE and re-requests provisioning."""
        now = self._now_utc(now_utc)
        settings = self.store.get_settings()
        if not settings.get("heartbeat_enabled", False):
            return False
        state, best_ts = self.probe_schedule_state(now)
        if state != "stale":
            return False
        should_notify = [False]

        def _mark_stale(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            out["probe_provisioning_state"] = "stale"
            out["probe_reprovision_requested"] = True
            prev_req = float(cur.get("probe_requested_at") or 0.0)
            if best_ts is None or prev_req <= best_ts:
                out["probe_requested_at"] = now
            if float(cur.get("probe_stale_notified_ts") or 0.0) <= 0.0:
                out["probe_stale_notified_ts"] = now
                should_notify[0] = True
            return out

        self._update_hb(_mark_stale)
        if should_notify[0]:
            self.metrics.inc("probe_stale_alerts")
            log_event(
                _LOGGER,
                logging.WARNING,
                "heartbeat_probe_stale",
                last_probe_ts=round(best_ts or 0.0, 1),
            )
            return True
        return False

    def _inspect_work_state(self, now: float, settings: Mapping[str, Any]) -> tuple[bool, bool]:
        """Return `(has_progressing_work, has_degraded_task)`."""
        no_prog_s = max(60.0, float(settings.get("task_no_progress_s") or 900))
        pending = self.store.read_pending()
        thinking = self.store.read_dict(self.store.paths.thinking)
        progress_rows = self.store.read_jsonl(self.store.paths.progress, limit=100)
        last_send = self.store.read_last_send()

        latest_prog_by_task: dict[str, float] = {}
        for row in progress_rows:
            tid = str(row.get("task") or "")
            ts = row.get("ts")
            if tid and isinstance(ts, (int, float)):
                latest_prog_by_task[tid] = max(latest_prog_by_task.get(tid, 0.0), float(ts))

        has_progressing_task = False
        has_degraded_task = False
        for key, start_ts in pending.items():
            mid = key.split(":")[-1]
            th_rec = thinking.get(key) if isinstance(thinking.get(key), dict) else {}
            last_edit = float(th_rec.get("last_edit") or 0.0) if isinstance(th_rec, dict) else 0.0
            last_sig = max(
                float(start_ts),
                last_edit,
                latest_prog_by_task.get(mid, 0.0),
                last_send if last_send >= float(start_ts) else 0.0,
            )
            if (now - last_sig) > no_prog_s:
                has_degraded_task = True
                if key not in self._degraded_logged:
                    self._degraded_logged.add(key)
                    log_event(
                        _LOGGER,
                        logging.WARNING,
                        "heartbeat_task_degraded",
                        task_key=key,
                        stalled_s=int(now - last_sig),
                    )
            else:
                has_progressing_task = True

        # Check active thinking entries not in pending.json
        for _key, rec in thinking.items():
            if not isinstance(rec, dict) or rec.get("done"):
                continue
            start_ts = float(rec.get("start") or now)
            last_edit = float(rec.get("last_edit") or 0.0)
            last_sig = max(start_ts, last_edit)
            if (now - last_sig) <= no_prog_s:
                has_progressing_task = True
            else:
                has_degraded_task = True

        inbox_items = self.store.read_jsonl(self.store.paths.inbox, limit=5)
        has_inbox = bool(inbox_items)
        has_approval = self.approvals.has_pending_unexpired(now)
        has_imminent_rem = self.reminders.has_imminent(now, within_s=3600.0)

        return (
            has_progressing_task or has_inbox or has_approval or has_imminent_rem,
            has_degraded_task,
        )

    def evaluate_state(
        self,
        now_utc: float | None = None,
        now_mono: float | None = None,
        *,
        persist: bool = True,
    ) -> tuple[PresenceState, str, int]:
        """Evaluate current presence tier; returns `(state, reason, current_threshold_min)`."""
        now = self._now_utc(now_utc)
        mono = self._now_mono(now_mono, now_utc)
        settings = self.store.get_settings()
        hb = self._read_hb()
        zone, _tz_name, tz_err = resolve_owner_timezone(settings, self.config.timezone)
        local_dt = datetime.fromtimestamp(now, zone)
        quiet_from, quiet_to, day_min, night_min = self._effective_policy_bounds(settings, hb)
        in_night = is_in_clock_window(local_dt, quiet_from, quiet_to)
        threshold_min = night_min if in_night else day_min
        threshold_s = float(threshold_min * 60)

        cutoff_s = max(3600.0, float(settings.get("inactivity_cutoff_hours") or 12) * 3600.0)
        lease_s = max(
            60.0,
            float(
                hb.get("lease_duration_s")
                or float(settings.get("lease_duration_min") or 120) * 60.0
            ),
        )
        last_owner = float(hb.get("last_owner_interaction_ts") or 0.0)
        elapsed_s = self._elapsed_since_owner(hb, now, mono) if last_owner > 0.0 else 0.0
        same_boot = self._same_boot(hb)
        explicit_until = float(hb.get("explicit_awake_until") or 0.0)
        explicit_mono_until = float(hb.get("explicit_awake_mono_until") or 0.0)
        explicit_active = (
            (mono < explicit_mono_until)
            if (same_boot and explicit_mono_until > 0.0)
            else (now < explicit_until)
        )
        lease_exp = float(hb.get("lease_expires_ts") or 0.0)
        has_mono_anchor = (
            same_boot
            and isinstance(hb.get("last_owner_interaction_mono"), (int, float))
            and not isinstance(hb.get("last_owner_interaction_mono"), bool)
        )
        lease_active = (
            (elapsed_s < min(lease_s, cutoff_s)) if has_mono_anchor else (now < lease_exp)
        ) or explicit_active

        latched_sleep = bool(hb.get("sleep_allowed_latched"))
        dormant = bool(hb.get("dormant"))

        new_state = PresenceState.AWAKE
        reason = "active_lease"
        set_dormant = dormant
        set_sleep_latch = latched_sleep

        if dormant or (last_owner > 0.0 and elapsed_s >= cutoff_s):
            new_state = PresenceState.DORMANT_MANUAL_WAKE
            reason = "dormant_cutoff"
            set_dormant = True
            set_sleep_latch = False
        elif not settings.get("heartbeat_enabled", False):
            new_state = PresenceState.AWAKE
            reason = "kill_switch"
        elif tz_err is not None and str(_tz_name) == "UNSET":
            new_state = PresenceState.AWAKE
            reason = "timezone_unset"
        elif last_owner <= 0.0:
            new_state = PresenceState.AWAKE
            reason = "no_owner_interaction"
        elif explicit_active:
            new_state = PresenceState.LEASE_ACTIVE
            reason = "explicit_awake"
            set_sleep_latch = False
        elif latched_sleep:
            new_state = PresenceState.SLEEP_ALLOWED
            reason = "sleep_threshold"
        else:
            has_progressing_work, has_degraded = self._inspect_work_state(now, settings)
            if not has_progressing_work and elapsed_s >= threshold_s:
                new_state = PresenceState.SLEEP_ALLOWED
                reason = "sleep_threshold"
                set_sleep_latch = True
            elif has_degraded and not has_progressing_work and not lease_active:
                new_state = PresenceState.DEGRADED
                reason = "degraded_task"
            elif lease_active or has_progressing_work:
                new_state = PresenceState.LEASE_ACTIVE
                reason = (
                    "active_task" if (has_progressing_work and not lease_active) else "active_lease"
                )
            else:
                new_state = PresenceState.IDLE
                reason = "idle_backoff"

        prev_state = str(hb.get("state") or "")
        if persist and (
            prev_state != new_state.value
            or hb.get("state_reason") != reason
            or bool(hb.get("dormant")) != set_dormant
            or bool(hb.get("sleep_allowed_latched")) != set_sleep_latch
        ):

            def _sync(cur: dict[str, Any]) -> dict[str, Any]:
                out = dict(cur)
                if cur.get("state") != new_state.value:
                    out["state_since_ts"] = now
                out["state"] = new_state.value
                out["state_reason"] = reason
                out["dormant"] = set_dormant
                out["sleep_allowed_latched"] = set_sleep_latch
                if set_dormant:
                    out["explicit_awake_until"] = 0.0
                    out["explicit_awake_mono_until"] = 0.0
                return out

            self._update_hb(_sync)
            if prev_state != new_state.value:
                ev = (
                    "heartbeat_dormant"
                    if new_state == PresenceState.DORMANT_MANUAL_WAKE
                    else "heartbeat_state_changed"
                )
                log_event(
                    _LOGGER,
                    logging.INFO,
                    ev,
                    from_state=prev_state,
                    to_state=new_state.value,
                    reason=reason,
                )

        return new_state, reason, threshold_min

    def should_probe(
        self,
        now_utc: float | None = None,
        now_mono: float | None = None,
        *,
        persist: bool = True,
        record_metrics: bool = True,
    ) -> ProbeDecision:
        """Evaluate whether a scheduled probe is permitted under adaptive & safety guardrails."""
        now = self._now_utc(now_utc)
        mono = self._now_mono(now_mono, now_utc)
        settings = self.store.get_settings()
        base_min = normalize_probe_min_interval_min(settings.get("probe_min_interval_min"))
        base_interval_s = max(_MIN_PROBE_FLOOR_S, float(base_min * 60))

        if not settings.get("heartbeat_enabled", False):
            return ProbeDecision(
                False, PresenceState.AWAKE, "kill_switch", None, base_interval_s, 0
            )

        zone, tz_name, tz_err = resolve_owner_timezone(settings, self.config.timezone)
        if tz_err is not None and tz_name == "UNSET":
            if record_metrics:
                self.metrics.inc_labeled("probes_skipped_by_tier", "timezone_unset")
            return ProbeDecision(
                False, PresenceState.AWAKE, "timezone_unset", None, base_interval_s, 0
            )

        state, reason, threshold_min = self.evaluate_state(now, mono, persist=persist)
        hb = self._read_hb()
        last_owner = float(hb.get("last_owner_interaction_ts") or 0.0)
        if (
            state in (PresenceState.DORMANT_MANUAL_WAKE, PresenceState.SLEEP_ALLOWED)
            or last_owner <= 0.0
        ):
            if record_metrics:
                self.metrics.inc_labeled("probes_skipped_by_tier", state.value)
            return ProbeDecision(False, state, reason, None, base_interval_s, threshold_min)

        day_key = datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")
        raw_day_counts = hb.get("probe_counts_by_day")
        day_counts: dict[str, Any] = raw_day_counts if isinstance(raw_day_counts, dict) else {}
        max_probes = resolve_max_probes_per_day(settings)
        if int(day_counts.get(day_key, 0)) >= max_probes:
            if record_metrics:
                self.metrics.inc_labeled("probes_skipped_by_tier", "daily_wake_cap")
            return ProbeDecision(
                False, state, "daily_wake_cap", None, base_interval_s, threshold_min
            )

        # Compute progressive interval for IDLE tier + backoff on repeated empty/failed probes.
        tier_interval_s = base_interval_s
        if state == PresenceState.IDLE:
            lease_s = max(
                60.0,
                float(
                    hb.get("lease_duration_s")
                    or float(settings.get("lease_duration_min") or 120) * 60.0
                ),
            )
            elapsed_s = self._elapsed_since_owner(hb, now, mono)
            past_lease_s = max(0.0, elapsed_s - lease_s)
            if past_lease_s >= 3600.0:
                tier_interval_s = max(base_interval_s, 3600.0)
            else:
                tier_interval_s = max(base_interval_s, 1800.0)

        streak = int(hb.get("consecutive_empty_probes") or 0) + int(
            hb.get("consecutive_failed_probes") or 0
        )
        effective_interval = min(14400.0, tier_interval_s * float(1 << min(max(0, streak), 3)))
        last_probe = float(hb.get("last_probe_ts") or 0.0)
        if last_probe > 0.0 and (now - last_probe) < effective_interval:
            next_at = last_probe + effective_interval
            if record_metrics:
                self.metrics.inc_labeled("probes_skipped_by_tier", "interval_backoff")
            return ProbeDecision(
                False, state, "interval_backoff", next_at, effective_interval, threshold_min
            )

        return ProbeDecision(
            True, state, reason, now + effective_interval, effective_interval, threshold_min
        )

    def record_sleep_gap(
        self,
        gap_s: float,
        now_utc: float | None = None,
        *,
        reason: str = "vm_wake",
        inbox_depth: int = 0,
    ) -> HeartbeatState:
        """Record a detected sleep gap / wake event without resetting the 12h owner clock."""
        now = self._now_utc(now_utc)
        mono = self._now_mono(None, now_utc)
        settings = self.store.get_settings()
        cutoff_s = max(3600.0, float(settings.get("inactivity_cutoff_hours") or 12) * 3600.0)

        def _apply(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            if gap_s > 0:
                out["last_sleep_gap_s"] = round(float(gap_s), 2)
                out["last_sleep_gap_ts"] = now
            wakes = list(cur.get("wakes") or []) if isinstance(cur.get("wakes"), list) else []
            wake_rec: HeartbeatWakeRecord = {
                "ts": now,
                "reason": reason,
                "gap_s": round(float(gap_s), 2),
                "processed": int(inbox_depth),
            }
            wakes.append(dict(wake_rec))
            out["wakes"] = wakes[-100:]
            out["last_wake_processed"] = int(inbox_depth)
            last_owner = float(cur.get("last_owner_interaction_ts") or 0.0)
            elapsed_s = self._elapsed_since_owner(cur, now, mono) if last_owner > 0.0 else 0.0
            if bool(cur.get("dormant")) or (last_owner > 0.0 and elapsed_s >= cutoff_s):
                out["dormant"] = True
                out["state"] = PresenceState.DORMANT_MANUAL_WAKE.value
                out["state_reason"] = "dormant_cutoff"
            return out

        res = self._update_hb(_apply)
        self.metrics.inc_labeled("wakes_by_reason", reason)
        if gap_s > 0:
            self.metrics.inc("sleep_gaps_detected")
            self.metrics.observe("sleep_gap_s", float(gap_s))
        log_event(
            _LOGGER,
            logging.INFO,
            "heartbeat_wake_recorded",
            reason=reason,
            gap_s=round(float(gap_s), 1),
            processed=int(inbox_depth),
        )
        return res

    def run_probe(
        self,
        now_utc: float | None = None,
        now_mono: float | None = None,
        *,
        drain: bool = False,
        check_only: bool = False,
    ) -> ProbeResult:
        """Minimal silent probe body; tracks cron liveness separately from executed probes."""
        now = self._now_utc(now_utc)
        mono = self._now_mono(now_mono, now_utc)
        # Touch probe.cron.heartbeat only so skipped runs prove cron is alive without faking
        # last executed probe freshness or resetting the 12h owner clock.
        self._touch_probe_file(self.store.paths.probe_cron_heartbeat, now)
        decision = self.should_probe(now, mono)
        if check_only and decision.allowed:
            self._update_hb(lambda cur: {**cur, "last_probe_cron_ts": now})
            return {
                "ok": True,
                "allowed": True,
                "probed": False,
                "action": "allow",
                "state": decision.state.value,
                "reason": decision.reason,
                "threshold_min": decision.threshold_min,
            }
        if not decision.allowed:

            def _record_skip(cur: dict[str, Any]) -> dict[str, Any]:
                out = dict(cur)
                out["last_probe_cron_ts"] = now
                out["last_probe_skip_reason"] = decision.reason
                out["last_probe_skip_ts"] = now
                out["consecutive_skipped_probes"] = (
                    int(cur.get("consecutive_skipped_probes") or 0) + 1
                )
                return out

            self._update_hb(_record_skip)
            log_event(
                _LOGGER,
                logging.INFO,
                "heartbeat_probe_skipped",
                state=decision.state.value,
                reason=decision.reason,
                check_only=check_only,
            )
            skip_res: ProbeResult = {
                "ok": True,
                "allowed": False,
                "probed": False,
                "action": "skipped",
                "state": decision.state.value,
                "reason": decision.reason,
            }
            if check_only:
                skip_res["threshold_min"] = decision.threshold_min
            return skip_res

        settings = self.store.get_settings()
        zone, _tz_name, _err = resolve_owner_timezone(settings, self.config.timezone)
        day_key = datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")

        drained_msgs: list[InboxItem] = []
        drain_status = "peek"
        if drain:
            drain_status, raw_msgs = self.store.drain_inbox_locked(non_blocking=True)
            drained_msgs = [dict(m) for m in raw_msgs]  # type: ignore[misc]
            inbox_depth = len(drained_msgs)
        else:
            inbox_rows = self.store.read_jsonl(self.store.paths.inbox)
            inbox_depth = len(inbox_rows)
        hb_age = self.store.file_age(self.store.paths.loop_heartbeat, now)

        wake_reason = (
            "probe_inbox"
            if inbox_depth > 0
            else ("probe_already_draining" if drain_status == "already_draining" else "probe_empty")
        )
        self._touch_probe_file(self.store.paths.probe_heartbeat, now)

        def _record_probe(cur: dict[str, Any]) -> dict[str, Any]:
            out = dict(cur)
            out["last_probe_ts"] = now
            out["last_probe_cron_ts"] = now
            out["last_probe_skip_reason"] = ""
            out["last_probe_skip_ts"] = 0.0
            out["consecutive_skipped_probes"] = 0
            if inbox_depth > 0:
                out["consecutive_empty_probes"] = 0
                out["consecutive_failed_probes"] = 0
            elif drain_status != "already_draining":
                out["consecutive_empty_probes"] = int(cur.get("consecutive_empty_probes") or 0) + 1
            counts = (
                dict(cur.get("probe_counts_by_day") or {})
                if isinstance(cur.get("probe_counts_by_day"), dict)
                else {}
            )
            counts[day_key] = int(counts.get(day_key, 0)) + 1
            out["probe_counts_by_day"] = dict(sorted(counts.items())[-7:])
            wakes = list(cur.get("wakes") or []) if isinstance(cur.get("wakes"), list) else []
            wakes.append(
                {
                    "ts": now,
                    "reason": wake_reason,
                    "gap_s": 0.0,
                    "processed": int(inbox_depth),
                }
            )
            out["wakes"] = wakes[-100:]
            out["last_wake_processed"] = int(inbox_depth)
            return out

        self._update_hb(_record_probe)
        self.metrics.inc_labeled("wakes_by_reason", wake_reason)

        if drain_status == "already_draining":
            action = "already_draining"
        elif inbox_depth > 0:
            action = "process_inbox"
        else:
            action = "silent_empty"

        log_event(
            _LOGGER,
            logging.INFO,
            "heartbeat_probe_ran",
            action=action,
            inbox_depth=inbox_depth,
            loop_hb_age_s=int(hb_age) if hb_age is not None else -1,
        )
        out_res: ProbeResult = {
            "ok": True,
            "allowed": True,
            "probed": True,
            "action": action,
            "state": decision.state.value,
            "inbox_depth": inbox_depth,
            "loop_hb_age_s": int(hb_age) if hb_age is not None else -1,
        }
        if drain:
            out_res["messages"] = drained_msgs
        return out_res

    def probe_schedule_state(
        self,
        now_utc: float | None = None,
        now_mono: float | None = None,
    ) -> tuple[str, float | None]:
        """Return honest probe lifecycle state separating cron liveness from executed probes."""
        now = self._now_utc(now_utc)
        mono = self._now_mono(now_mono, now_utc)
        settings = self.store.get_settings()
        enabled = bool(settings.get("heartbeat_enabled", False))
        hb = self._read_hb()
        prov_state = str(hb.get("probe_provisioning_state") or "none")
        probe_id = str(hb.get("probe_id") or "")
        req_at = float(hb.get("probe_requested_at") or 0.0)
        verified_ts = float(hb.get("probe_last_verified_ts") or 0.0)
        executed_ts = float(hb.get("last_probe_ts") or 0.0)
        cron_ts = self._last_cron_ts(hb)
        any_ts = max(executed_ts, cron_ts, verified_ts)
        stale_threshold_s = self._stale_threshold_s(settings)

        if not enabled:
            if prov_state == "pending_removal":
                return "pending_removal", (any_ts if any_ts > 0.0 else None)
            if prov_state == "removed":
                return "removed", (any_ts if any_ts > 0.0 else None)
            return "inactive", (any_ts if any_ts > 0.0 else None)

        decision = self.should_probe(now, mono, persist=False, record_metrics=False)
        base_min = normalize_probe_min_interval_min(settings.get("probe_min_interval_min"))
        base_interval_s = max(_MIN_PROBE_FLOOR_S, float(base_min * 60))
        probe_fresh_window_s = max(stale_threshold_s, decision.interval_s + base_interval_s)
        cron_fresh = cron_ts > 0.0 and (now - cron_ts) <= stale_threshold_s
        executed_fresh = executed_ts > 0.0 and (now - executed_ts) <= probe_fresh_window_s
        verified_fresh = verified_ts > 0.0 and (now - verified_ts) <= stale_threshold_s
        last_skip_ts = float(hb.get("last_probe_skip_ts") or 0.0)
        last_skip_reason = str(hb.get("last_probe_skip_reason") or "")
        skipped_since_probe = (
            int(hb.get("consecutive_skipped_probes") or 0) > 0 and last_skip_ts > executed_ts
        )

        if prov_state == "pending_provision":
            if probe_id and (
                (executed_fresh and executed_ts >= req_at)
                or (verified_fresh and verified_ts >= req_at and not skipped_since_probe)
            ):
                return "active", max(executed_ts, verified_ts)
            exec_or_ver = max(executed_ts, verified_ts)
            return "pending_provision", (exec_or_ver if exec_or_ver > 0.0 else None)

        if prov_state == "verified_active":
            if skipped_since_probe and last_skip_reason in _BLOCKING_OR_PAUSED_SKIP_REASONS:
                if cron_fresh or verified_fresh:
                    return "skipped", (executed_ts if executed_ts > 0.0 else None)
                return "stale", (any_ts if any_ts > 0.0 else None)
            if executed_fresh:
                return "active", executed_ts
            if cron_fresh:
                return "skipped", (executed_ts if executed_ts > 0.0 else None)
            if verified_fresh and not skipped_since_probe:
                return "active", verified_ts
            return "stale", (any_ts if any_ts > 0.0 else None)

        if prov_state == "stale":
            if executed_fresh and executed_ts > req_at:
                return "active", executed_ts
            if cron_fresh and cron_ts > req_at:
                return "skipped", (executed_ts if executed_ts > 0.0 else None)
            return "stale", (any_ts if any_ts > 0.0 else None)

        # Legacy / none / removed while heartbeat is enabled.
        if (
            skipped_since_probe
            and last_skip_reason in _BLOCKING_OR_PAUSED_SKIP_REASONS
            and cron_fresh
        ):
            return "skipped", (executed_ts if executed_ts > 0.0 else None)
        if executed_fresh:
            return "active", executed_ts
        if cron_fresh:
            return "skipped", (executed_ts if executed_ts > 0.0 else None)
        if any_ts > 0.0:
            return "stale", any_ts
        return "pending_provision", None

    def is_dormant(self, now_utc: float | None = None, now_mono: float | None = None) -> bool:
        """Return True when the heartbeat is disarmed in `DORMANT_MANUAL_WAKE`."""
        now = self._now_utc(now_utc)
        mono = self._now_mono(now_mono, now_utc)
        state, _reason, _thr = self.evaluate_state(now, mono, persist=False)
        return state == PresenceState.DORMANT_MANUAL_WAKE

    def classify_health_fault(
        self,
        now_utc: float | None = None,
        *,
        last_error: str = "",
        last_error_class: str = "",
    ) -> HealthDiagnosis:
        """Distinguish VM sleep vs listener crash vs Telegram outage vs hook stall."""
        now = self._now_utc(now_utc)
        loop_age = self.store.file_age(self.store.paths.loop_heartbeat, now)
        hb_age = self.store.file_age(self.store.paths.listener_heartbeat, now)
        stale_s = self.config.timing.loop_hb_stale_s

        if last_error_class == ErrorClass.AUTH.value:
            return HealthDiagnosis(
                "telegram_outage", "verdict.auth_error", "diag.fault.telegram_outage"
            )
        if last_error_class == ErrorClass.CONFLICT.value:
            return HealthDiagnosis(
                "telegram_outage", "verdict.conflict", "diag.fault.telegram_outage"
            )
        if last_error_class == ErrorClass.RATE_LIMIT.value:
            return HealthDiagnosis(
                "telegram_outage", "verdict.rate_limited", "diag.fault.telegram_outage"
            )
        if last_error_class in (
            ErrorClass.TELEGRAM_5XX.value,
            ErrorClass.NETWORK_TIMEOUT.value,
        ):
            return HealthDiagnosis(
                "telegram_outage", "verdict.degraded", "diag.fault.telegram_outage"
            )

        state, _reason, _thr = self.evaluate_state(now, persist=False)
        if state == PresenceState.DORMANT_MANUAL_WAKE:
            return HealthDiagnosis("vm_sleep", "verdict.dormant", "diag.fault.vm_sleep")

        if loop_age is not None and loop_age > self.config.timing.wake_sleep_gap_s:
            return HealthDiagnosis("vm_sleep", "verdict.waiting_wake", "diag.fault.vm_sleep")

        if loop_age is not None and loop_age > stale_s:
            if hb_age is not None and hb_age <= stale_s:
                return HealthDiagnosis(
                    "listener_crash", "verdict.degraded", "diag.fault.listener_crash"
                )
            return HealthDiagnosis("vm_sleep", "verdict.waiting_wake", "diag.fault.vm_sleep")

        if last_error:
            return HealthDiagnosis(
                "listener_crash", "verdict.degraded", "diag.fault.listener_crash"
            )

        # Hook stall check: inbox items queued > 45s while loop heartbeat is fresh
        inbox_rows = self.store.read_jsonl(self.store.paths.inbox, limit=5)
        if inbox_rows:
            oldest_ts = min(
                float(r.get("queued_at") or now) for r in inbox_rows if isinstance(r, dict)
            )
            if (now - oldest_ts) > 45.0:
                return HealthDiagnosis("hook_stall", "verdict.degraded", "diag.fault.hook_stall")

        return HealthDiagnosis("healthy", "verdict.normal", "diag.fault.healthy")

    def status_snapshot(
        self,
        now_utc: float | None = None,
        now_mono: float | None = None,
        *,
        last_error_class: str = "",
    ) -> HeartbeatSnapshot:
        """Return structured heartbeat state for `/heartbeat`, `/diag`, and CLI."""
        now = self._now_utc(now_utc)
        mono = self._now_mono(now_mono, now_utc)
        settings = self.store.get_settings()
        zone, tz_name, tz_err = resolve_owner_timezone(settings, self.config.timezone)
        decision = self.should_probe(now, mono, persist=False, record_metrics=False)
        hb = self._read_hb()

        cutoff_s = max(3600.0, float(settings.get("inactivity_cutoff_hours") or 12) * 3600.0)
        last_owner = float(hb.get("last_owner_interaction_ts") or 0.0)
        elapsed_s = self._elapsed_since_owner(hb, now, mono) if last_owner > 0.0 else 0.0
        cutoff_rem = max(0.0, cutoff_s - elapsed_s) if last_owner > 0.0 else cutoff_s
        lease_exp = float(hb.get("lease_expires_ts") or 0.0)
        explicit_until = float(hb.get("explicit_awake_until") or 0.0)
        effective_lease = max(lease_exp, explicit_until)
        raw_wakes = hb.get("wakes")
        wakes: list[Any] = raw_wakes if isinstance(raw_wakes, list) else []
        recent_wakes = [
            w for w in wakes if isinstance(w, dict) and (now - float(w.get("ts") or 0.0)) < 86400.0
        ]
        reasons_count: dict[str, int] = {}
        for w in recent_wakes:
            r = str(w.get("reason") or "unknown")
            reasons_count[r] = reasons_count.get(r, 0) + 1

        raw_hist = hb.get("owner_hour_histogram")
        hist: dict[str, int] = (
            {str(k): int(v) for k, v in raw_hist.items() if isinstance(v, (int, float))}
            if isinstance(raw_hist, dict)
            else {}
        )

        day_key = datetime.fromtimestamp(now, zone).strftime("%Y-%m-%d")
        raw_probe_counts = hb.get("probe_counts_by_day")
        probe_counts: dict[str, Any] = (
            raw_probe_counts if isinstance(raw_probe_counts, dict) else {}
        )
        probes_today = int(probe_counts.get(day_key, 0))
        max_probes_per_day = resolve_max_probes_per_day(settings)
        last_cron_ts = self._last_cron_ts(hb)
        probe_cron_alive = last_cron_ts > 0.0 and (now - last_cron_ts) <= self._stale_threshold_s(
            settings
        )
        last_probe_ts = float(hb.get("last_probe_ts") or 0.0)
        probe_skip_reason = "" if decision.allowed else decision.reason

        probe_state, probe_ts = self.probe_schedule_state(now, mono)
        return {
            "enabled": bool(settings.get("heartbeat_enabled", False)),
            "state": decision.state.value,
            "reason": decision.reason,
            "threshold_min": decision.threshold_min,
            "timezone": tz_name,
            "timezone_error": tz_err,
            "local_time": format_local_time(now, zone, "%Y-%m-%d %H:%M"),
            "lease_expires_ts": effective_lease,
            "last_owner_interaction_ts": last_owner,
            "cutoff_remaining_s": round(cutoff_rem, 1),
            "last_sleep_gap_s": float(hb.get("last_sleep_gap_s") or 0.0),
            "wakes_24h": len(recent_wakes),
            "wakes_24h_reasons": reasons_count,
            "last_wake_processed": int(hb.get("last_wake_processed") or 0),
            "last_error_class": last_error_class or str(hb.get("last_error_class") or "—"),
            "next_probe_at": decision.next_probe_at,
            "learned_routine_enabled": bool(settings.get("learned_routine_enabled", False)),
            "owner_hour_histogram": hist,
            "inbox_overflow_count": self.store.overflow_count(),
            "probe_schedule_state": probe_state,
            "last_probe_check_ts": probe_ts or 0.0,
            "probes_today": probes_today,
            "max_probes_per_day": max_probes_per_day,
            "probe_cron_alive": probe_cron_alive,
            "last_probe_cron_ts": last_cron_ts,
            "last_probe_ts": last_probe_ts,
            "probe_skip_reason": probe_skip_reason,
            "last_probe_skip_reason": str(hb.get("last_probe_skip_reason") or ""),
            "last_probe_skip_ts": float(hb.get("last_probe_skip_ts") or 0.0),
            "consecutive_skipped_probes": int(hb.get("consecutive_skipped_probes") or 0),
            "live_verified": bool(hb.get("live_verified", False)),
            "probe_provisioning_state": str(hb.get("probe_provisioning_state") or "none"),
            "probe_id": str(hb.get("probe_id") or ""),
            "probe_schedule": str(hb.get("probe_schedule") or ""),
            "probe_last_verified_ts": float(hb.get("probe_last_verified_ts") or 0.0),
            "pending_probe_action": self.pending_probe_action(now),
        }

    def render_report(
        self,
        lang: str = "fa",
        now_utc: float | None = None,
        now_mono: float | None = None,
        *,
        last_error_class: str = "",
    ) -> str:
        """Render the localized `/heartbeat` report."""
        ui_lang = normalize_locale(lang)
        now = self._now_utc(now_utc)
        snap = self.status_snapshot(now, now_mono, last_error_class=last_error_class)
        settings = self.store.get_settings()
        zone, tz_name, tz_err = resolve_owner_timezone(settings, self.config.timezone)
        enabled = bool(snap["enabled"])
        probe_state = str(snap.get("probe_schedule_state") or "inactive")
        if not enabled:
            mode_key = "hb.mode.off"
        elif probe_state == "stale":
            mode_key = "hb.mode.probe_broken"
        elif probe_state == "pending_provision":
            mode_key = "hb.mode.provisioning_pending"
        elif probe_state == "skipped" and snap["state"] not in (
            PresenceState.DORMANT_MANUAL_WAKE.value,
            PresenceState.SLEEP_ALLOWED.value,
        ):
            mode_key = "hb.mode.probe_skipped"
        else:
            mode_key = f"hb.mode.{snap['state']}"
        mode_label = t(mode_key, ui_lang)
        reason_label = t(f"hb.reason.{snap['reason']}", ui_lang, threshold=snap["threshold_min"])

        last_cron_ts = float(snap["last_probe_cron_ts"])
        if snap["probe_cron_alive"]:
            cron_status = t(
                "hb.cron.running",
                ui_lang,
                ago=_format_duration_short(max(0.0, now - last_cron_ts), ui_lang),
            )
        elif last_cron_ts > 0.0:
            cron_status = t(
                "hb.cron.stopped",
                ui_lang,
                ago=_format_duration_short(max(0.0, now - last_cron_ts), ui_lang),
            )
        else:
            cron_status = t("hb.cron.never", ui_lang)

        last_probe_ts = float(snap["last_probe_ts"])
        if last_probe_ts > 0.0:
            last_real_probe = t(
                "hb.probe.last_real",
                ui_lang,
                time=bidi_ltr(format_local_time(last_probe_ts, zone, "%H:%M")),
                ago=_format_duration_short(max(0.0, now - last_probe_ts), ui_lang),
            )
        else:
            last_real_probe = t("hb.probe.last_real_never", ui_lang)

        probes_today = bidi_ltr(f"{snap['probes_today']}/{snap['max_probes_per_day']}")
        skip_code = str(snap["probe_skip_reason"] or "")
        if skip_code:
            skip_reason = (
                f"{t(f'hb.reason.{skip_code}', ui_lang, threshold=snap['threshold_min'])}"
                f" ({bidi_ltr(html.escape(skip_code))})"
            )
        else:
            skip_reason = t("hb.skip.none", ui_lang)

        lease_ts = float(snap["lease_expires_ts"])
        lease_str = bidi_ltr(format_local_time(lease_ts, zone, "%H:%M")) if lease_ts > now else "—"
        last_owner = float(snap["last_owner_interaction_ts"])
        last_owner_str = (
            _format_duration_short(now - last_owner, ui_lang) if last_owner > 0.0 else "—"
        )
        cutoff_str = _format_duration_short(float(snap["cutoff_remaining_s"]), ui_lang)

        loop_age = self.store.file_age(self.store.paths.loop_heartbeat, now)
        last_hb_str = _format_duration_short(loop_age, ui_lang) if loop_age is not None else "—"

        gap_s = float(snap["last_sleep_gap_s"])
        last_gap_str = _format_duration_short(gap_s, ui_lang) if gap_s > 0 else "—"

        reasons = snap["wakes_24h_reasons"]
        if reasons:
            r_parts = ", ".join(f"{k}:{v}" for k, v in sorted(reasons.items()))
            wakes_str = f"{snap['wakes_24h']} ({bidi_ltr(r_parts)})"
        else:
            wakes_str = str(snap["wakes_24h"])

        next_at = snap["next_probe_at"]
        next_probe_str = (
            bidi_ltr(format_local_time(float(next_at), zone, "%H:%M"))
            if isinstance(next_at, (int, float))
            else "—"
        )
        probe_label = t(f"probe.state.{probe_state}", ui_lang)
        probe_id = str(snap.get("probe_id") or "")
        probe_sched = str(snap.get("probe_schedule") or "")
        if probe_state == "active" and probe_id:
            sched_part = f" ({probe_sched})" if probe_sched else ""
            probe_label = f"{probe_label} — " + t(
                "hb.probe.meta",
                ui_lang,
                probe_id=bidi_ltr(html.escape(probe_id)),
                schedule=bidi_ltr(html.escape(sched_part.strip() or "—")),
            )
        _ = format_language_mode_label  # keep import symmetry if needed
        report = t(
            "hb.title",
            ui_lang,
            mode=html.escape(mode_label),
            reason=reason_label,
            probe_state=probe_label,
            cron_status=cron_status,
            last_real_probe=last_real_probe,
            probes_today=probes_today,
            skip_reason=skip_reason,
            tz=bidi_ltr(html.escape(tz_name)),
            local_time=bidi_ltr(str(snap["local_time"])),
            lease_expiry=lease_str,
            last_owner_ago=last_owner_str,
            cutoff_remaining=cutoff_str,
            last_hb=last_hb_str,
            last_gap=last_gap_str,
            wakes_24h=wakes_str,
            wake_processed=str(snap["last_wake_processed"]),
            overflow_n=int(snap["inbox_overflow_count"]),
            last_err_class=bidi_ltr(html.escape(str(snap["last_error_class"]))),
            next_probe=next_probe_str,
        )
        if enabled and probe_state == "stale":
            report += "\n" + t("hb.probe.broken_fix", ui_lang)
        if not snap.get("live_verified"):
            report += "\n" + t("hb.unproven_notice", ui_lang)
        if tz_err:
            report += "\n" + t("hb.tz_warning", ui_lang, err=bidi_ltr(html.escape(tz_err)))
        return report
