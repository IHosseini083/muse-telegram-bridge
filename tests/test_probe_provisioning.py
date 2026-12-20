"""Tests for durable heartbeat probe provisioning, stale detection, removal, and re-arm."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.heartbeat import HeartbeatService
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.entrypoints.gateway import TelegramGateway
from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from telegram_bridge.errors import ValidationError
from telegram_bridge.state.store import StateStore
from tests.conftest import (
    FAKE_BOT_ID,
    FAKE_BOT_USERNAME,
    FAKE_OWNER_ID,
    FakeTransport,
)


def _make_env(
    tmp_path: Path, *, tz: str = "UTC", enabled: bool = False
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
    store.ensure_dir()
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


def _owner_cb(cid: str, data: str, mid: int = 50) -> dict[str, Any]:
    return {
        "update_id": mid,
        "callback_query": {
            "id": cid,
            "from": {"id": FAKE_OWNER_ID},
            "data": data,
            "message": {
                "message_id": mid,
                "chat": {"id": FAKE_OWNER_ID, "type": "private"},
                "text": "hb",
            },
        },
    }


def test_enable_requests_provisioning_and_attaches_probe_action(tmp_path: Path) -> None:
    """Enabling via /heartbeat on or hb:on sets pending_provision and surfaces probe_action."""
    _cfg, store, transport, daemon, hb = _make_env(tmp_path, enabled=False)

    daemon.router.dispatch(_owner_msg(mid=1, text="/heartbeat on"))
    snap = hb.status_snapshot()
    assert snap["enabled"] is True
    assert snap["probe_provisioning_state"] == "pending_provision"
    assert snap["probe_schedule_state"] == "pending_provision"
    assert snap["pending_probe_action"] is not None
    assert snap["pending_probe_action"]["action"] == "provision"

    # Queued owner message carries probe_action so worker sees it immediately on wake.
    items = daemon.router.dispatch(_owner_msg(mid=2, text="hi muse"))
    daemon.router.queue_items(items)
    queued = store.read_jsonl(store.paths.inbox)
    assert len(queued) == 1
    assert queued[0]["probe_action"]["action"] == "provision"
    assert queued[0]["probe_action"]["interval_min"] == 15

    # Disable then re-enable via inline callback hb:on also requests provisioning.
    daemon.router.dispatch(_owner_cb("cb1", "hb:off", mid=3))
    assert hb.status_snapshot()["probe_provisioning_state"] == "pending_removal"
    daemon.router.dispatch(_owner_cb("cb2", "hb:on", mid=4))
    assert hb.status_snapshot()["probe_provisioning_state"] == "pending_provision"
    assert any(m == "sendMessage" for m, _ in transport.calls)


def test_worker_cli_records_probe_provisioned_without_resetting_owner_clock(
    tmp_path: Path,
) -> None:
    """probe-provisioned records id/schedule/ts, touches probe.heartbeat, keeps 12h clock intact."""
    cfg, store, transport, daemon, hb = _make_env(tmp_path, enabled=False)
    t0 = datetime(2026, 12, 18, 10, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    hb.record_owner_interaction(now_utc=t0, now_mono=0.0)
    hb.set_enabled(True, now_utc=t0 + 60)

    # Empty probe_id/schedule fails closed.
    with pytest.raises(ValidationError):
        hb.record_probe_provisioned("   ", "*/15 * * * *")
    with pytest.raises(ValidationError):
        hb.record_probe_provisioned("probe-1", "   ")

    # Exercise CLI dispatch path: probe-status -> probe-provisioned -> probe-status.
    gw = TelegramGateway(cfg, store, transport)
    parser = build_arg_parser(cfg.owner_id)
    st_before = dispatch_cli(gw, parser.parse_args(["probe-status"]))
    assert st_before["ok"] is True
    assert st_before["probe_schedule_state"] == "pending_provision"
    assert st_before["pending_probe_action"]["action"] == "provision"

    res = dispatch_cli(
        gw,
        parser.parse_args(
            ["probe-provisioned", "--probe-id", "sched_hb_1", "--schedule", "*/15 * * * *"]
        ),
    )
    assert res["ok"] is True
    assert res["probe_provisioning_state"] == "verified_active"
    assert res["probe_id"] == "sched_hb_1"
    assert res["probe_schedule"] == "*/15 * * * *"
    assert store.paths.probe_heartbeat.is_file()

    st_after = dispatch_cli(gw, parser.parse_args(["probe-status"]))
    assert st_after["probe_schedule_state"] == "active"
    assert st_after["pending_probe_action"] is None

    # Owner interaction timestamp must NOT have been reset by worker provisioning!
    assert hb.status_snapshot()["last_owner_interaction_ts"] == t0
    _ = json.dumps(st_after)  # JSON-serializable CLI output
    _ = daemon


def test_heartbeat_and_doctor_distinguish_all_three_enabled_states_fa_en(tmp_path: Path) -> None:
    """/heartbeat and /doctor plainly separate active, pending, and stale in fa and en."""
    _cfg, store, _transport, daemon, hb = _make_env(tmp_path, enabled=False)
    t0 = time.time()

    # State (b): enabled + provisioning pending
    hb.set_enabled(True, now_utc=t0)
    for lang, pending_kw, unproven_kw in (
        ("en", "pending", "NOT yet proven"),
        ("fa", "در انتظار راه‌اندازی", "اثبات نشده"),
    ):
        daemon.language.set_mode(lang)
        rep = hb.render_report(lang, now_utc=t0 + 10)
        assert pending_kw in rep
        assert unproven_kw in rep
        doc = daemon.commands.doctor_text()
        assert "❌" in doc
        assert pending_kw in doc

    # State (a): enabled + verified active
    hb.record_probe_provisioned("probe_xyz", "*/15 * * * *", now_utc=t0 + 20)
    for lang, active_kw, unproven_kw in (
        ("en", "active", "NOT yet proven"),
        ("fa", "فعال", "اثبات نشده"),
    ):
        daemon.language.set_mode(lang)
        rep = hb.render_report(lang, now_utc=t0 + 30)
        assert "probe_xyz" in rep
        assert active_kw in rep
        assert unproven_kw in rep
        checks = daemon.commands.status_cmds.doctor_checks()
        probe_chk = [c for c in checks if "probe" in c[1].lower() or "پایش" in c[1]]
        assert len(probe_chk) == 1
        assert probe_chk[0][0] is True

    # State (c): enabled + stale/stopped -> broken with exact fix action
    old_ts = t0 - 10_000
    os.utime(store.paths.probe_heartbeat, (old_ts, old_ts))
    store.update_dict(
        store.paths.heartbeat,
        lambda cur: {**cur, "probe_last_verified_ts": old_ts, "last_probe_ts": old_ts},
    )
    for lang, broken_kw, fix_kw in (
        ("en", "NOT working", "probe-provisioned"),
        ("fa", "کار نمی‌کند", "probe-provisioned"),
    ):
        daemon.language.set_mode(lang)
        rep = hb.render_report(lang, now_utc=t0 + 100)
        assert broken_kw in rep
        assert fix_kw in rep
        doc = daemon.commands.doctor_text()
        assert broken_kw in doc or "broken" in doc.lower() or "متوقف" in doc
        assert "probe-provisioned" in doc


def test_stale_probe_alerts_once_and_triggers_reprovision(tmp_path: Path) -> None:
    """Stale probe emits exactly ONE owner alert, sets reprovision, and clears on repair."""
    _cfg, _store, transport, daemon, hb = _make_env(tmp_path, enabled=True)
    t0 = datetime(2026, 12, 18, 12, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    hb.record_owner_interaction(now_utc=t0, now_mono=0.0)
    hb.record_probe_provisioned("probe_old", "*/15 * * * *", now_utc=t0)
    transport.clear()

    # Force probe heartbeat old enough to be stale (> 45 min for 15 min base interval).
    stale_now = t0 + 4000
    daemon.health_tick(now=stale_now)
    alerts = [p["text"] for m, p in transport.calls if m == "sendMessage"]
    assert len(alerts) == 1
    assert hb.status_snapshot(stale_now)["probe_schedule_state"] == "stale"
    pa = hb.pending_probe_action(stale_now)
    assert pa is not None and pa["action"] == "provision" and pa["reason"] == "stale_repair"

    # Subsequent health ticks MUST NOT spam repeated alerts.
    daemon.health_tick(now=stale_now + 60)
    daemon.health_tick(now=stale_now + 120)
    alerts_after = [p["text"] for m, p in transport.calls if m == "sendMessage"]
    assert len(alerts_after) == 1

    # Repairing probe clears alert latch and restores active state.
    hb.record_probe_provisioned("probe_new", "*/15 * * * *", now_utc=stale_now + 180)
    assert hb.status_snapshot(stale_now + 200)["probe_schedule_state"] == "active"
    assert hb.pending_probe_action(stale_now + 200) is None

    # If it goes stale again in a NEW episode, one fresh alert fires again.
    transport.clear()
    daemon.health_tick(now=stale_now + 5000)
    alerts_ep2 = [p["text"] for m, p in transport.calls if m == "sendMessage"]
    assert len(alerts_ep2) == 1


def test_disable_requests_removal_until_worker_confirms_removed(tmp_path: Path) -> None:
    """Disabling sets pending_removal; state reflects removed only after probe-removed."""
    cfg, store, transport, daemon, hb = _make_env(tmp_path, enabled=True)
    t0 = datetime(2026, 12, 18, 12, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    hb.record_probe_provisioned("probe_rm", "*/15 * * * *", now_utc=t0)

    daemon.router.dispatch(_owner_msg(mid=10, text="/heartbeat off"))
    snap = hb.status_snapshot(t0 + 10)
    assert snap["enabled"] is False
    assert snap["probe_schedule_state"] == "pending_removal"
    assert snap["pending_probe_action"] == {"action": "remove", "probe_id": "probe_rm"}
    # /doctor flags pending removal until verified removed.
    checks = daemon.commands.status_cmds.doctor_checks()
    probe_chk = [c for c in checks if "probe" in c[1].lower() or "پایش" in c[1]]
    assert probe_chk and probe_chk[0][0] is False

    # Worker removes schedule and records via CLI.
    gw = TelegramGateway(cfg, store, transport)
    parser = build_arg_parser(cfg.owner_id)
    res = dispatch_cli(gw, parser.parse_args(["probe-removed", "--probe-id", "probe_rm"]))
    assert res["ok"] is True
    assert res["probe_provisioning_state"] == "removed"
    assert not store.paths.probe_heartbeat.exists()
    snap_after = hb.status_snapshot(t0 + 20)
    assert snap_after["probe_schedule_state"] == "removed"
    assert snap_after["pending_probe_action"] is None


def test_dormancy_rearm_re_requests_probe_provisioning(tmp_path: Path) -> None:
    """VM wake alone does NOT re-arm; first owner interaction after dormancy requests provision."""
    _cfg, _store, _transport, daemon, hb = _make_env(tmp_path, enabled=True)
    t0 = datetime(2026, 12, 18, 8, 0, tzinfo=ZoneInfo("UTC")).timestamp()
    hb.record_owner_interaction(now_utc=t0, now_mono=0.0)
    hb.record_probe_provisioned("probe_1", "*/15 * * * *", now_utc=t0)

    # Advance past 12h cutoff -> dormant.
    dormant_now = t0 + 12 * 3600 + 60
    assert hb.should_probe(now_utc=dormant_now, now_mono=12 * 3600.0 + 60).reason == (
        "dormant_cutoff"
    )
    assert hb.is_dormant(now_utc=dormant_now, now_mono=12 * 3600.0 + 60) is True

    # Non-owner VM sleep gap does NOT re-arm or request provisioning.
    hb.record_sleep_gap(1800.0, now_utc=dormant_now + 10, reason="vm_wake")
    assert hb.is_dormant(now_utc=dormant_now + 20, now_mono=12 * 3600.0 + 80) is True

    # Owner interaction re-arms heartbeat AND requests durable probe provisioning.
    hb.record_owner_interaction(now_utc=dormant_now + 30, now_mono=12 * 3600.0 + 90)
    assert hb.is_dormant(now_utc=dormant_now + 35, now_mono=12 * 3600.0 + 95) is False
    snap = hb.status_snapshot(now_utc=dormant_now + 35, now_mono=12 * 3600.0 + 95)
    assert snap["probe_provisioning_state"] == "pending_provision"
    pa = hb.pending_probe_action(now_utc=dormant_now + 35)
    assert pa is not None
    assert pa["action"] == "provision"
    _ = daemon
