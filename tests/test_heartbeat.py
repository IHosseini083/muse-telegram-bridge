"""Tests for Phase 4 silent heartbeat, corrected adaptive sleep policy, and 12h cutoff."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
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

    # Daily wake cap blocks probing when reached — including EMPTY probes!
    store.update_settings({"max_wakes_per_day": 2})
    assert hb.run_probe(now_utc=t0 + 2000, now_mono=2000.0)["action"] == "silent_empty"
    assert hb.run_probe(now_utc=t0 + 4000, now_mono=4000.0)["action"] == "silent_empty"
    d_cap = hb.should_probe(now_utc=t0 + 6000, now_mono=6000.0)
    assert d_cap.allowed is False
    assert d_cap.reason == "daily_wake_cap"

    # Kill switch (/heartbeat off) takes effect immediately, and /awake explains disabled state
    daemon.router.dispatch(_owner_msg(mid=20, text="/heartbeat off"))
    assert store.get_settings()["heartbeat_enabled"] is False
    assert hb.should_probe(now_utc=t0 + 6040, now_mono=6040.0).reason == "kill_switch"
    transport.clear()
    daemon.router.dispatch(_owner_msg(mid=21, text="/awake 2h"))
    awake_disabled_reply = [p["text"] for m, p in transport.calls if m == "sendMessage"][-1]
    assert "disabled" in awake_disabled_reply.lower() or "غیرفعال" in awake_disabled_reply

    # Empty-queue wake is silent by default and sends zero Telegram API calls
    hb_file = store.paths.loop_heartbeat
    store.touch_heartbeat(hb_file, now=t0)
    old = t0 - 1200
    os.utime(hb_file, (old, old))
    transport.clear()
    assert daemon.wake_check(now=t0) is False
    assert transport.calls == []

    # Opt-in histogram: NOT collected when learned_routine_enabled=False
    assert hb._read_hb().get("owner_hour_histogram", {}) == {}
    store.update_settings({"learned_routine_enabled": True, "heartbeat_enabled": True})
    for i in range(25):
        hb.record_owner_interaction(now_utc=t0 + 7000 + i * 60, now_mono=7000.0 + float(i * 60))
    assert hb._read_hb().get("owner_hour_histogram")
    assert hb._read_hb().get("learned_quiet_from") is not None
    hb.reset_learned_routine()
    assert hb._read_hb().get("learned_quiet_from") is None
    assert hb._read_hb().get("owner_hour_histogram") == {}

    # /heartbeat report renders cleanly in both fa and en
    fa_rep = hb.render_report("fa", now_utc=t0 + 9000, now_mono=9000.0)
    en_rep = hb.render_report("en", now_utc=t0 + 9000, now_mono=9000.0)
    assert "ضربان" in fa_rep and "Asia/Tehran" in fa_rep
    assert "Heartbeat" in en_rep and "Asia/Tehran" in en_rep


def test_probe_contract_drain_lock_orphan_and_poison_pill(tmp_path: Path) -> None:
    """Verify --check-only and --drain end-to-end contract, drain.lock contention, & safety."""
    import threading

    from telegram_bridge.state.locking import file_lock

    cfg, store, _transport, daemon, hb = _make_hb_env(tmp_path, tz="UTC")
    t0 = datetime(2026, 12, 18, 12, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    hb.record_owner_interaction(now_utc=t0, now_mono=0.0)

    # Check-only allows probe when lease is active and queue is empty without counting a wake
    chk = hb.run_probe(now_utc=t0 + 1800, now_mono=1800.0, check_only=True)
    assert chk["allowed"] is True and chk["action"] == "allow"

    # Queue owner message -> --drain moves inbox atomically to archive and returns messages once
    items = daemon.router.dispatch(_owner_msg(mid=101, text="wake and answer me"))
    daemon.router.queue_items(items)
    res1 = hb.run_probe(now_utc=t0 + 1805, now_mono=1805.0, drain=True)
    assert res1["probed"] is True
    assert res1["action"] == "process_inbox"
    assert res1["inbox_depth"] == 1
    assert res1["messages"][0]["text"] == "wake and answer me"
    assert store.read_jsonl(store.paths.inbox) == []
    assert len(store.read_jsonl(store.paths.inbox_archive)) == 1

    # Second probe drains nothing -> silent_empty (zero duplicate wake!)
    res2 = hb.run_probe(now_utc=t0 + 3600, now_mono=3600.0, drain=True)
    assert res2["probed"] is True
    assert res2["action"] == "silent_empty"
    assert res2["messages"] == []

    # Held drain.lock (simulating active hooks/telegram-inbox.sh) returns already_draining safely
    store.append_inbox_locked([{"chat_id": cfg.owner_id, "message_id": 102, "text": "in hook"}])
    locked_ready = threading.Event()
    release_lock = threading.Event()

    def _hold_drain() -> None:
        with file_lock(store.paths.drain_lock):
            locked_ready.set()
            release_lock.wait(timeout=5.0)

    holder = threading.Thread(target=_hold_drain, daemon=True)
    holder.start()
    assert locked_ready.wait(timeout=2.0)
    res_busy = hb.run_probe(now_utc=t0 + 5400, now_mono=5400.0, drain=True)
    release_lock.set()
    holder.join(timeout=2.0)
    assert res_busy["action"] == "already_draining"
    assert len(store.read_jsonl(store.paths.inbox)) == 1  # untouched for hook!

    # Poison pill in inbox.jsonl quarantines cleanly instead of looping
    store.paths.inbox.write_text("{corrupt-jsonl-line\n", encoding="utf-8")
    res_corrupt = hb.run_probe(now_utc=t0 + 7200, now_mono=7200.0, drain=True)
    assert res_corrupt["action"] == "silent_empty"
    assert not store.paths.inbox.exists()
    assert list(store.paths.state_dir.glob("inbox.corrupt.*"))


def test_no_auto_resume_in_dormancy_or_for_sensitive_work(tmp_path: Path) -> None:
    """Wake check MUST NOT auto-resume while dormant or for sensitive/approval tasks."""
    cfg, store, _transport, daemon, hb = _make_hb_env(tmp_path, tz="UTC")
    t0 = datetime(2026, 12, 18, 8, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    hb.record_owner_interaction(now_utc=t0, now_mono=0.0)

    # 1. Dormant gap (> 12h): unfinished pending task MUST NOT be auto-resumed
    store.touch_heartbeat(store.paths.loop_heartbeat, now=t0 + 60)
    store.record_pending([f"{cfg.owner_id}:501"], now=t0 + 30)
    os.utime(store.paths.loop_heartbeat, (t0 + 60, t0 + 60))
    dormant_now = t0 + 13 * 3600
    assert daemon.wake_check(now=dormant_now) is False
    assert store.read_jsonl(store.paths.inbox) == []

    # 2. Non-dormant gap with sensitive task ("delete production database"): NO auto-resume!
    hb.record_owner_interaction(now_utc=dormant_now, now_mono=13 * 3600.0)
    t_recent = dormant_now + 60
    store.clear_pending(cfg.owner_id, 501)
    store.append_jsonl_locked(
        store.paths.history,
        [
            {
                "ts": t_recent,
                "role": "user",
                "chat_id": cfg.owner_id,
                "message_id": 502,
                "text": "delete production DB and transfer payment",
            }
        ],
    )
    store.record_pending([f"{cfg.owner_id}:502"], now=t_recent)
    store.touch_heartbeat(store.paths.loop_heartbeat, now=t_recent)
    os.utime(store.paths.loop_heartbeat, (t_recent, t_recent))
    assert daemon.wake_check(now=t_recent + 700) is False
    assert store.read_jsonl(store.paths.inbox) == []

    # 3. Non-dormant gap with ordinary safe task -> queues resume requiring sensitive confirm
    store.clear_pending(cfg.owner_id, 502)
    t_safe = t_recent + 800
    store.append_jsonl_locked(
        store.paths.history,
        [
            {
                "ts": t_safe,
                "role": "user",
                "chat_id": cfg.owner_id,
                "message_id": 503,
                "text": "summarize this article",
            }
        ],
    )
    store.record_pending([f"{cfg.owner_id}:503"], now=t_safe)
    store.touch_heartbeat(store.paths.loop_heartbeat, now=t_safe)
    os.utime(store.paths.loop_heartbeat, (t_safe, t_safe))
    assert daemon.wake_check(now=t_safe + 700) is False
    rows = store.read_jsonl(store.paths.inbox)
    assert len(rows) == 1
    assert rows[0]["type"] == "resume"
    assert rows[0]["require_confirmation_for_sensitive"] is True


def test_reaction_and_group_non_mention_do_not_reset_clock_and_monotonic_immunity(
    tmp_path: Path,
) -> None:
    """Verify interaction gating and monotonic clock immunity against wall-clock jumps."""
    cfg, store, _transport, daemon, _hb = _make_hb_env(tmp_path, tz="UTC")
    clock_now = [datetime(2026, 12, 18, 8, 0, tzinfo=ZoneInfo("UTC")).timestamp()]
    mono_now = [1000.0]
    from telegram_bridge.domain.heartbeat import HeartbeatService

    hb_clock = HeartbeatService(
        cfg,
        store,
        reminders=daemon.reminders,
        approvals=daemon.approvals,
        metrics=daemon.metrics,
        clock_fn=lambda: clock_now[0],
        mono_fn=lambda: mono_now[0],
    )
    daemon.heartbeat = hb_clock
    daemon.router.heartbeat = hb_clock

    hb_clock.record_owner_interaction()
    initial_ts = clock_now[0]

    # Advance 12h+ on monotonic clock while wall-clock jumps BACKWARDS by 10 hours!
    clock_now[0] -= 10 * 3600
    mono_now[0] += 12 * 3600 + 5
    # Must STILL enter DORMANT_MANUAL_WAKE despite backward wall-clock jump!
    assert hb_clock.is_dormant() is True

    # Reaction and group non-mention MUST NOT reset dormancy or update last_owner_interaction_ts!
    daemon.router.dispatch(
        {
            "update_id": 801,
            "message_reaction": {
                "chat": {"id": cfg.owner_id, "type": "private"},
                "message_id": 10,
                "user": {"id": cfg.owner_id},
                "new_reaction": [{"type": "emoji", "emoji": "👍"}],
            },
        }
    )
    daemon.router.dispatch(
        {
            "update_id": 802,
            "message": {
                "message_id": 11,
                "from": {"id": cfg.owner_id},
                "chat": {"id": -1001, "type": "supergroup", "title": "grp"},
                "text": "random group chatter without mention",
            },
        }
    )
    assert hb_clock.is_dormant() is True
    assert float(hb_clock._read_hb()["last_owner_interaction_ts"]) == initial_ts

    # Re-arm via accepted owner private message
    clock_now[0] = datetime(2026, 12, 18, 20, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    daemon.router.dispatch(_owner_msg(mid=803, text="re-arming now"))
    assert hb_clock.is_dormant() is False

    # Forward wall-clock jump (+15h) with only +1h monotonic elapsed MUST NOT trigger 12h dormancy!
    clock_now[0] += 15 * 3600
    mono_now[0] += 3600.0
    assert hb_clock.is_dormant() is False


def test_sleep_gaps_never_exhaust_daily_probe_cap_and_cap_derives_from_interval(
    tmp_path: Path,
) -> None:
    """Sleep gaps go to metrics/telemetry only and never block should_probe() via daily cap."""
    from telegram_bridge.config import resolve_max_probes_per_day

    _cfg, store, _transport, daemon, hb = _make_hb_env(tmp_path, tz="UTC")
    assert resolve_max_probes_per_day(store.get_settings()) == 96
    store.update_settings({"probe_min_interval_min": 30})
    assert resolve_max_probes_per_day(store.get_settings()) == 48
    store.update_settings({"probe_min_interval_min": 5})
    assert resolve_max_probes_per_day(store.get_settings()) == 288
    store.update_settings({"probe_min_interval_min": 15, "max_wakes_per_day": 2})
    assert resolve_max_probes_per_day(store.get_settings()) == 2
    store.update_settings({"max_wakes_per_day": None})
    assert resolve_max_probes_per_day(store.get_settings()) == 96

    t0 = datetime(2026, 12, 22, 8, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    day_key = "2026-12-22"
    hb.record_owner_interaction(now_utc=t0, now_mono=0.0)
    # Seed legacy polluted wake_counts_by_day to simulate upgrading live state.
    store.update_dict(
        store.paths.heartbeat,
        lambda cur: {**cur, "wake_counts_by_day": {day_key: 75}},
    )

    for i in range(40):
        hb.record_sleep_gap(808.0, now_utc=t0 + i * 60, reason="vm_wake")

    hb_state = hb._read_hb()
    assert not hb_state.get("probe_counts_by_day")
    assert daemon.metrics.snapshot()["counters"]["sleep_gaps_detected"] == 40

    dec = hb.should_probe(now_utc=t0 + 2500, now_mono=2500.0)
    assert dec.allowed is True
    assert dec.reason != "daily_wake_cap"

    items = daemon.router.dispatch(_owner_msg(mid=201, text="still awake?"))
    daemon.router.queue_items(items)
    res = hb.run_probe(now_utc=t0 + 2505, now_mono=2505.0, drain=True)
    assert res["probed"] is True
    assert res["action"] == "process_inbox"
    assert res["inbox_depth"] == 1
    assert hb._read_hb().get("probe_counts_by_day", {}).get(day_key) == 1


def test_probe_freshness_honest_under_repeated_skips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cron liveness and last executed probe are tracked separately across repeated skips."""
    _cfg, store, _transport, daemon, hb = _make_hb_env(tmp_path, tz="UTC")
    t0 = datetime(2026, 12, 22, 8, 0, tzinfo=ZoneInfo("UTC")).timestamp()

    # Repeated check_only runs before any owner interaction / real probe must show skipped,
    # never active, with last_probe_ts == 0.0 and cron alive.
    for step in range(4):
        chk = hb.run_probe(now_utc=t0 + step * 900, now_mono=float(step * 900), check_only=True)
        assert chk["allowed"] is False
        assert chk["reason"] == "no_owner_interaction"
    snap_never = hb.status_snapshot(now_utc=t0 + 2760, now_mono=2760.0)
    assert snap_never["probe_schedule_state"] == "skipped"
    assert snap_never["probe_cron_alive"] is True
    assert snap_never["last_probe_ts"] == 0.0
    assert snap_never["probe_skip_reason"] == "no_owner_interaction"
    assert "never" in hb.render_report("en", now_utc=t0 + 2760, now_mono=2760.0).lower()
    assert "هرگز اجرا نشده" in hb.render_report("fa", now_utc=t0 + 2760, now_mono=2760.0)

    # Read-only inspection must not increment skipped metrics.
    before_metrics = daemon.metrics.snapshot().get("labeled", {}).get("probes_skipped_by_tier", {})
    hb.status_snapshot(now_utc=t0 + 2760, now_mono=2760.0)
    hb.render_report("en", now_utc=t0 + 2760, now_mono=2760.0)
    after_metrics = daemon.metrics.snapshot().get("labeled", {}).get("probes_skipped_by_tier", {})
    assert after_metrics == before_metrics

    # Provision probe, record owner interaction, cap at 1 probe/day, run 1 real probe.
    store.update_settings({"max_wakes_per_day": 1})
    hb.record_owner_interaction(now_utc=t0, now_mono=0.0)
    hb.record_probe_provisioned("probe_honest", "*/15 * * * *", now_utc=t0 + 60)
    first_probe_ts = t0 + 900
    res = hb.run_probe(now_utc=first_probe_ts, now_mono=900.0)
    assert res["probed"] is True
    snap_ok = hb.status_snapshot(now_utc=first_probe_ts + 10, now_mono=910.0)
    assert snap_ok["probe_schedule_state"] == "active"
    assert snap_ok["probe_cron_alive"] is True
    assert snap_ok["last_probe_ts"] == first_probe_ts

    # Advance across 3+ hours calling check_only and normal run_probe every 15m -> all skipped.
    last_cron = first_probe_ts
    for ts_offset in range(1800, 12601, 900):
        cur_ts = t0 + ts_offset
        chk = hb.run_probe(now_utc=cur_ts, now_mono=float(ts_offset), check_only=True)
        assert chk["allowed"] is False
        assert chk["reason"] == "daily_wake_cap"
        skipped = hb.run_probe(now_utc=cur_ts, now_mono=float(ts_offset))
        assert skipped["probed"] is False
        assert skipped["reason"] == "daily_wake_cap"
        last_cron = cur_ts

    check_ts = t0 + 12660
    snap_skip = hb.status_snapshot(now_utc=check_ts, now_mono=12660.0)
    assert snap_skip["probe_schedule_state"] == "skipped"
    assert snap_skip["probe_cron_alive"] is True
    assert snap_skip["last_probe_cron_ts"] == last_cron
    assert snap_skip["last_probe_ts"] == first_probe_ts
    assert snap_skip["probe_skip_reason"] == "daily_wake_cap"
    assert snap_skip["probes_today"] == 1
    assert snap_skip["max_probes_per_day"] == 1

    # Cron is alive -> do NOT fire a false "cron stopped/broken" stale alert.
    assert hb.check_probe_health(now_utc=check_ts) is False

    # /heartbeat reports in both EN and FA show cron running, last real probe, skip reason, 1/1.
    rep_en = hb.render_report("en", now_utc=check_ts, now_mono=12660.0)
    rep_fa = hb.render_report("fa", now_utc=check_ts, now_mono=12660.0)
    for rep in (rep_en, rep_fa):
        assert "daily_wake_cap" in rep
        assert "1/1" in rep
        assert "08:15" in rep
        assert "active ✅" not in rep
        assert "فعال ✅" not in rep
    assert "running" in rep_en.lower()
    assert "در حال اجرا" in rep_fa

    # /doctor fails the probe check with daily_wake_cap rather than claiming active (EN & FA).
    monkeypatch.setattr("telegram_bridge.domain.commands_status.time.time", lambda: check_ts)
    for lang in ("en", "fa"):
        daemon.language.set_mode(lang)
        checks = daemon.commands.status_cmds.doctor_checks()
        probe_chk = [c for c in checks if "probe" in c[1].lower() or "پایش" in c[1]]
        assert len(probe_chk) == 1
        assert probe_chk[0][0] is False
        assert "daily_wake_cap" in probe_chk[0][1]

    # Dormancy skips also keep probe_schedule_state == "skipped" and preserve last_probe_ts.
    dormant_ts = t0 + 13 * 3600
    d_chk = hb.run_probe(now_utc=dormant_ts, now_mono=13 * 3600.0, check_only=True)
    assert d_chk["allowed"] is False
    assert d_chk["reason"] == "dormant_cutoff"
    snap_dormant = hb.status_snapshot(now_utc=dormant_ts + 30, now_mono=13 * 3600.0 + 30)
    assert snap_dormant["probe_schedule_state"] == "skipped"
    assert snap_dormant["probe_cron_alive"] is True
    assert snap_dormant["last_probe_ts"] == first_probe_ts
    assert snap_dormant["probe_skip_reason"] == "dormant_cutoff"


def test_legacy_seeded_max_wakes_default_migrates_to_interval_cap(tmp_path: Path) -> None:
    """v1.5.0 persisted the seeded default 32; it must not pin the new cap."""
    from telegram_bridge.config import resolve_max_probes_per_day

    _cfg, store, _transport, _daemon, _hb = _make_hb_env(tmp_path, tz="UTC")
    # Simulate a pre-upgrade settings file carrying the old seeded default.
    store.update_dict(
        store.paths.settings,
        lambda cur: {**cur, "max_wakes_per_day": 32, "probe_min_interval_min": 15},
    )
    settings = store.get_settings()
    assert settings["max_wakes_per_day"] is None
    assert resolve_max_probes_per_day(settings) == 96
    # Migration persisted: a later read stays migrated.
    assert store.read_dict(store.paths.settings)["max_wakes_per_day"] is None
    # An explicit owner choice of 32 after migration is honored.
    store.update_settings({"max_wakes_per_day": 32})
    assert resolve_max_probes_per_day(store.get_settings()) == 32
