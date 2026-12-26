"""Redacted diagnostic bundle builder excluding all secrets and message content."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any

from telegram_bridge import __version__
from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.heartbeat import HeartbeatService
from telegram_bridge.logging_utils import scrub_secrets
from telegram_bridge.state.locking import ensure_private_dir, set_private_mode
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import STATE_SCHEMA_VERSION, StateStore
from telegram_bridge.tz import format_local_time, resolve_owner_timezone


def _mask_id(val: int | str) -> str:
    s = str(val)
    if len(s) <= 4:
        return "****"
    return f"***{s[-4:]}"


def build_redacted_diag_bundle(
    config: BridgeConfig,
    store: StateStore,
    metrics: MetricsStore,
    heartbeat: HeartbeatService | None = None,
    *,
    last_error: str = "",
    last_error_class: str = "",
    now_utc: float | None = None,
) -> dict[str, Any]:
    """Assemble a safe diagnostic snapshot with secrets and user message content excluded."""
    now = time.time() if now_utc is None else float(now_utc)
    settings = store.get_settings()
    zone, tz_name, tz_err = resolve_owner_timezone(settings, config.timezone)

    redacted_settings = {
        k: v
        for k, v in settings.items()
        if k
        in (
            "length",
            "language",
            "actions",
            "effects",
            "suggest",
            "timer",
            "stream",
            "rich",
            "ephemeral",
            "quiet",
            "quiet_from",
            "quiet_to",
            "notify_answers",
            "notify_approvals",
            "notify_reminders",
            "reminder_quiet_hours",
            "timezone",
            "auto_topic",
            "max_dispatch_attempts",
            "voice_lock",
            "status_verbosity",
            "busy_ack",
            "presence_short_desc",
            "wake_notice",
            "heartbeat_enabled",
            "lease_duration_min",
            "inactivity_cutoff_hours",
            "sleep_quiet_from",
            "sleep_quiet_to",
            "idle_threshold_day_min",
            "idle_threshold_night_min",
            "probe_min_interval_min",
            "max_wakes_per_day",
            "learned_routine_enabled",
            "auto_update",
            "auto_apply",
            "update_check_interval_hours",
        )
    }
    raw_backup = settings.get("backup")
    if isinstance(raw_backup, dict):
        redacted_settings["backup"] = {
            k: raw_backup.get(k)
            for k in (
                "enabled",
                "schedule_mode",
                "interval_hours",
                "keep_n",
                "send_zip",
                "tier",
                "timezone",
            )
            if k in raw_backup
        }

    state_files: list[dict[str, Any]] = []
    if store.paths.state_dir.exists():
        for child in sorted(store.paths.state_dir.iterdir()):
            if child.is_file():
                state_files.append(
                    {
                        "name": child.name,
                        "bytes": child.stat().st_size,
                    }
                )

    log_tail: list[str] = []
    if store.paths.bridge_log.is_file():
        try:
            raw_lines = store.paths.bridge_log.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()
            log_tail = [scrub_secrets(line) for line in raw_lines[-100:]]
        except OSError:
            pass

    from telegram_bridge.domain.presence import PresenceService

    presence_snap = PresenceService(config, store).snapshot(now).to_dict()
    orphan_tmp_n, stale_lock_n = store.list_stale_state_artifacts(now)
    update_raw = store.read_dict(store.paths.update_state)
    return {
        "bridge_version": __version__,
        "python_version": sys.version.split()[0],
        "schema_version": STATE_SCHEMA_VERSION,
        "generated_at_utc": now,
        "owner_timezone": tz_name,
        "owner_timezone_error": tz_err,
        "owner_local_time": format_local_time(now, zone, "%Y-%m-%d %H:%M:%S"),
        "inbox_overflow_count": store.overflow_count(),
        "dead_letter_count": store.dead_letter_count(),
        "stale_artifacts": {"orphan_tmp": orphan_tmp_n, "stale_locks": stale_lock_n},
        "presence": presence_snap,
        "update": {
            "last_check": update_raw.get("last_check"),
            "last_update": update_raw.get("last_update"),
            "last_rollback": update_raw.get("last_rollback"),
            "backup_owner_confirmed": bool(update_raw.get("backup_owner_confirmed", False)),
        },
        "config": {
            "owner_id_masked": _mask_id(config.owner_id),
            "bot_id_masked": _mask_id(config.bot_id),
            "bot_configured": config.is_bot_username_configured,
            "api_host": config.api_host,
        },
        "settings": redacted_settings,
        "heartbeat": (
            heartbeat.status_snapshot(now, last_error_class=last_error_class)
            if heartbeat is not None
            else {}
        ),
        "metrics": metrics.snapshot(),
        "quarantined_files": store.list_quarantined_files(),
        "state_files": state_files,
        "last_error": scrub_secrets(last_error),
        "last_error_class": last_error_class,
        "log_tail": log_tail,
    }


def export_redacted_diag_bundle(
    config: BridgeConfig,
    store: StateStore,
    metrics: MetricsStore,
    heartbeat: HeartbeatService | None = None,
    *,
    last_error: str = "",
    last_error_class: str = "",
    now_utc: float | None = None,
) -> Path:
    """Write the redacted diagnostic bundle to a private JSON file under `exports/`."""
    bundle = build_redacted_diag_bundle(
        config,
        store,
        metrics,
        heartbeat,
        last_error=last_error,
        last_error_class=last_error_class,
        now_utc=now_utc,
    )
    ensure_private_dir(store.paths.exports_dir)
    out = store.paths.exports_dir / f"diag-{int(now_utc or time.time())}.json"
    store.atomic_write_text(out, json.dumps(bundle, ensure_ascii=False, indent=2))
    set_private_mode(out, 0o600)
    return out
