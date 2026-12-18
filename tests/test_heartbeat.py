"""Tests for Phase 4 silent heartbeat, corrected adaptive sleep policy, and 12h cutoff."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.heartbeat import HeartbeatService, PresenceState
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.state.store import StateStore
from tests.conftest import (
    FAKE_BOT_ID,
    FAKE_BOT_USERNAME,
    FAKE_OWNER_ID,
    FAKE_STRANGER_ID,
    FakeTransport,
)


def _make_hb_env(
    tmp_path: Path, *, tz: str = "Asia/Tehran", enabled: bool = True
) -> tuple[BridgeConfig, StateStore, FakeTransport, ListenerDaemon, HeartbeatService]:
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone=tz,
        state_dir=tmp_path / "state",
        sync_bg=True,
    )
    store = StateStore(cfg)
    store.update_settings({"heartbeat_enabled": enabled})
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)
    return cfg, store, transport, daemon, daemon.heartbeat


def _owner_msg(mid: int = 1, text: str = "hello") -> dict[str, Any]:
    return {
        "update_id": mid,
        "message": {
            "message_id": mid,
            "from": {"id": FAKE_OWNER_ID},
            "chat": {"id": FAKE_OWNER_ID, "type": "private"},
            "text": text,
        },
    }


def test_lease_expiry_steps_down_to_idle_and_reaches_4h_daytime_sleep_allowed(
    tmp_path: Path,
) -> None:
    """Lease is full-rate window (2h), NOT cutoff; IDLE continues until 4h daytime threshold."""
    _cfg, _store, transport, _daemon, hb = _make_hb_env(tmp_path, tz="UTC")
    # 10:00 UTC daytime
    t0 = datetime(2026, 12, 18, 10, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    hb.record_owner_interaction(now_utc=t0, now_mono=0.0)

    # At +1h (inside 2h full-rate lease): LEASE_ACTIVE, probes at 15m interval
    d1 = hb.should_probe(now_utc=t0 + 3600, now_mono=3600.0)
    assert d1.state == PresenceState.LEASE_ACTIVE
    assert d1.allowed is True
    assert d1.interval_s == 900.0
    hb.run_probe(now_utc=t0 + 3600, now_mono=3600.0)

    # At +2h30m (lease expired, still daytime < 4h): steps down to IDLE, STILL probes!
    d2 = hb.should_probe(now_utc=t0 + 2 * 3600 + 1800, now_mono=9000.0)
    assert d2.state == PresenceState.IDLE
    assert d2.allowed is True
    assert d2.interval_s >= 1800.0

    # At +3h15m: still IDLE and probing at 60m interval
    d3 = hb.should_probe(now_utc=t0 + 3 * 3600 + 900, now_mono=11700.0)
    assert d3.state == PresenceState.IDLE
    assert d3.interval_s >= 3600.0

    # At +4h05m (14:05 UTC, daytime >= 4h silence, no active task): enters SLEEP_ALLOWED
    d4 = hb.should_probe(now_utc=t0 + 4 * 3600 + 300, now_mono=14700.0)
    assert d4.state == PresenceState.SLEEP_ALLOWED
    assert d4.allowed is False
    assert transport.calls == []  # Zero Telegram API calls during probes!


def test_owner_interaction_inside_quiet_hours_arms_with_90m_night_threshold(tmp_path: Path) -> None:
    """NO 08-24 cutoff: 01:00 owner msg arms normally with 90m night threshold."""
    _cfg, _store, _transport, _daemon, hb = _make_hb_env(tmp_path, tz="UTC")
    # 01:00 UTC (inside 00:00..07:00 quiet hours)
    t0 = datetime(2026, 12, 18, 1, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    hb.record_owner_interaction(now_utc=t0, now_mono=0.0)

    # At 01:20 (20m silence): LEASE_ACTIVE and probing IS allowed!
    d1 = hb.should_probe(now_utc=t0 + 1200, now_mono=1200.0)
    assert d1.state == PresenceState.LEASE_ACTIVE
    assert d1.allowed is True
    assert d1.threshold_min == 90

    # At 02:35 (95m silence, even though 2h lease hasn't expired yet!): triggers SLEEP_ALLOWED!
    d2 = hb.should_probe(now_utc=t0 + 95 * 60, now_mono=95 * 60.0)
    assert d2.state == PresenceState.SLEEP_ALLOWED
    assert d2.allowed is False


def test_crossing_into_quiet_hours_past_night_threshold_triggers_sleep_allowed(
    tmp_path: Path,
) -> None:
    """Crossing 00:00 with silence already > 90m triggers SLEEP_ALLOWED when no active task."""
    _cfg, _store, _transport, _daemon, hb = _make_hb_env(tmp_path, tz="UTC")
    # 22:00 UTC owner activity (daytime threshold = 4h)
    t0 = datetime(2026, 12, 18, 22, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    hb.record_owner_interaction(now_utc=t0, now_mono=0.0)

    # At 23:45 (105m silence, still daytime < 4h): stays AWAKE/LEASE_ACTIVE
    s_before, _, _ = hb.evaluate_state(now_utc=t0 + 105 * 60, now_mono=105 * 60.0)
    assert s_before == PresenceState.LEASE_ACTIVE

    # Cross midnight to 00:05 (125m silence > 90m night threshold): enters SLEEP_ALLOWED!
    s_after, _, thr = hb.evaluate_state(now_utc=t0 + 125 * 60, now_mono=125 * 60.0)
    assert thr == 90
    assert s_after == PresenceState.SLEEP_ALLOWED


def test_sleep_allowed_blocked_by_active_task_queue_approval_reminder_and_awake(
    tmp_path: Path,
) -> None:
    cfg, store, _transport, daemon, hb = _make_hb_env(tmp_path, tz="UTC")
    t0 = datetime(2026, 12, 18, 1, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    later = t0 + 100 * 60  # 100m > 90m night threshold

    # 1. Active progressing pending task blocks SLEEP_ALLOWED
    hb.record_owner_interaction(now_utc=t0, now_mono=0.0)
    store.record_pending([f"{cfg.owner_id}:1"], now=later - 60)
    assert hb.evaluate_state(now_utc=later, persist=False)[0] == PresenceState.LEASE_ACTIVE
    store.clear_pending(cfg.owner_id, 1)

    # 2. Queued inbox item blocks SLEEP_ALLOWED
    store.append_inbox_locked([{"chat_id": cfg.owner_id, "text": "queued"}])
    assert hb.evaluate_state(now_utc=later, persist=False)[0] == PresenceState.LEASE_ACTIVE
    store.paths.inbox.unlink()

    # 3. Unexpired approval blocks SLEEP_ALLOWED
    rec = daemon.approvals.create(
        chat_id=cfg.owner_id,
        reply_to=2,
        title="t",
        details="d",
        plan="p",
        category="c",
        risk="low",
        ttl=300,
        now=later - 30,
    )
    assert hb.evaluate_state(now_utc=later, persist=False)[0] == PresenceState.LEASE_ACTIVE
    daemon.approvals.consume(rec["id"], "deny", now=later)

    # 4. Imminent reminder (< 1h) blocks SLEEP_ALLOWED
    rem = daemon.reminders.add(later + 1800, "call", created_tz="UTC")
    assert hb.evaluate_state(now_utc=later, persist=False)[0] == PresenceState.LEASE_ACTIVE
    daemon.reminders.apply_action("done", rem["id"], now=later)

    # 5. Explicit /awake lease blocks SLEEP_ALLOWED
    hb.set_awake_lease(3 * 3600, now_utc=t0, now_mono=0.0)
    assert hb.evaluate_state(now_utc=later, persist=False)[0] == PresenceState.LEASE_ACTIVE
    hb.clear_awake_lease(now_utc=later)

    # Now with nothing blocking, enters SLEEP_ALLOWED and stays latched (hysteresis!)
    assert hb.evaluate_state(now_utc=later)[0] == PresenceState.SLEEP_ALLOWED
    # Even if a reminder becomes imminent later, hysteresis keeps SLEEP_ALLOWED without owner/awake
    daemon.reminders.add(later + 600, "later rem", created_tz="UTC")
    assert hb.evaluate_state(now_utc=later + 60)[0] == PresenceState.SLEEP_ALLOWED


def test_12h_inactivity_cutoff_dormancy_clamping_and_manual_rearm(tmp_path: Path) -> None:
    _cfg, store, transport, daemon, hb = _make_hb_env(tmp_path, tz="UTC")
    t0 = datetime(2026, 12, 18, 8, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    hb.record_owner_interaction(now_utc=t0, now_mono=0.0)

    # Explicit /awake beyond remaining budget is clamped!
    # Suppose 10h elapsed without interaction; requesting 5h clamps to 2h remaining
    exp, clamped = hb.set_awake_lease(5 * 3600, now_utc=t0 + 10 * 3600, now_mono=10 * 3600.0)
    assert clamped is True
    assert exp == t0 + 12 * 3600

    # Strangers, reminders, worker sends, and probes NEVER reset the 12h clock
    daemon.router.dispatch(
        {
            "update_id": 999,
            "message": {
                "message_id": 999,
                "from": {"id": FAKE_STRANGER_ID},
                "chat": {"id": FAKE_STRANGER_ID, "type": "private"},
                "text": "stranger ping",
            },
        }
    )
    store.write_last_send(t0 + 11 * 3600)
    hb.run_probe(now_utc=t0 + 11 * 3600, now_mono=11 * 3600.0)

    # At exactly 12h -> enters DORMANT_MANUAL_WAKE and stops all wake attempts
    d_dormant = hb.should_probe(now_utc=t0 + 12 * 3600 + 1, now_mono=12 * 3600.0 + 1)
    assert d_dormant.state == PresenceState.DORMANT_MANUAL_WAKE
    assert d_dormant.allowed is False
    probe_res = hb.run_probe(now_utc=t0 + 12 * 3600 + 10, now_mono=12 * 3600.0 + 10)
    assert probe_res["probed"] is False
    assert probe_res["action"] == "skipped"

    # Non-owner wake (e.g. VM wake / sleep gap) does NOT re-arm dormancy
    hb.record_sleep_gap(1800.0, now_utc=t0 + 13 * 3600, reason="vm_wake")
    assert hb.is_dormant(now_utc=t0 + 13 * 3600 + 5) is True

    # First accepted owner interaction after manual wake re-arms with fresh window!
    daemon.router.dispatch(_owner_msg(mid=10, text="I am back"))
    assert hb.is_dormant() is False
    transport.clear()

    # /awake 20h via command is clamped and reply explicitly explains clamping
    daemon.router.dispatch(_owner_msg(mid=11, text="/awake 20h"))
    awake_reply = [p["text"] for m, p in transport.calls if m == "sendMessage"][-1]
    assert "clamped" in awake_reply.lower() or "سقف" in awake_reply


def test_degraded_task_kill_switch_daily_cap_learned_routine_and_silent_empty_wake(
    tmp_path: Path,
) -> None:
    cfg, store, transport, daemon, hb = _make_hb_env(tmp_path, tz="Asia/Tehran")
    t0 = datetime(2026, 12, 18, 12, 0, tzinfo=ZoneInfo("Asia/Tehran")).timestamp()
    hb.record_owner_interaction(now_utc=t0, now_mono=0.0)

    # No-progress pending task (> 900s) stops holding lease -> DEGRADED
    store.record_pending([f"{cfg.owner_id}:77"], now=t0)
    st, reason, _ = hb.evaluate_state(now_utc=t0 + 2 * 3600 + 60, now_mono=7260.0)
    assert st == PresenceState.DEGRADED
    assert reason == "degraded_task"
    store.clear_pending(cfg.owner_id, 77)

    # Daily wake cap blocks probing when reached
    store.update_settings({"max_wakes_per_day": 2})
    hb.record_sleep_gap(700.0, now_utc=t0 + 10, reason="probe_inbox")
    hb.record_sleep_gap(700.0, now_utc=t0 + 20, reason="probe_inbox")
    d_cap = hb.should_probe(now_utc=t0 + 30)
    assert d_cap.allowed is False
    assert d_cap.reason == "daily_wake_cap"

    # Kill switch (/heartbeat off) takes effect immediately
    daemon.router.dispatch(_owner_msg(mid=20, text="/heartbeat off"))
    assert store.get_settings()["heartbeat_enabled"] is False
    assert hb.should_probe(now_utc=t0 + 40).reason == "kill_switch"

    # Empty-queue wake is silent by default and sends zero Telegram API calls
    hb_file = store.paths.loop_heartbeat
    store.touch_heartbeat(hb_file, now=t0)
    old = t0 - 1200
    os.utime(hb_file, (old, old))
    transport.clear()
    assert daemon.wake_check(now=t0) is False
    assert transport.calls == []

    # Opt-in learned routine stays bounded and resets cleanly
    store.update_settings({"learned_routine_enabled": True, "heartbeat_enabled": True})
    for i in range(25):
        hb.record_owner_interaction(now_utc=t0 + i * 60, now_mono=float(i * 60))
    assert hb._read_hb().get("learned_quiet_from") is not None
    hb.reset_learned_routine()
    assert hb._read_hb().get("learned_quiet_from") is None
    assert hb._read_hb().get("owner_hour_histogram") == {}

    # /heartbeat report renders cleanly in both fa and en
    fa_rep = hb.render_report("fa", now_utc=t0 + 2000)
    en_rep = hb.render_report("en", now_utc=t0 + 2000)
    assert "ضربان" in fa_rep and "Asia/Tehran" in fa_rep
    assert "Heartbeat" in en_rep and "Asia/Tehran" in en_rep
