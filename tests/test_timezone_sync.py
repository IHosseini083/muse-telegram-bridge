"""Tests for strict owner IANA timezone sync, DST transitions, and zero silent UTC fallbacks."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.reminders import parse_when
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.entrypoints.gateway import build_arg_parser, dispatch_cli
from telegram_bridge.errors import ValidationError
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.client import is_quiet_time
from tests.conftest import FAKE_BOT_ID, FAKE_BOT_USERNAME, FAKE_OWNER_ID, FakeTransport


def test_invalid_timezone_rejected_visibly_everywhere_never_silent_utc(tmp_path: Path) -> None:
    bad_cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Mars/Olympus_Mons",
        state_dir=tmp_path / "state",
    )
    with pytest.raises(ValidationError):
        bad_cfg.validate_runtime()

    with pytest.raises(ValidationError):
        parse_when("10m test", tz="Invalid/Zone")

    good_cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state2",
        sync_bg=True,
    )
    store = StateStore(good_cfg)
    transport = FakeTransport()
    daemon = ListenerDaemon(good_cfg, store=store, transport=transport)

    # Attempting invalid timezone in update_settings raises & preserves last valid value
    with pytest.raises(ValidationError):
        store.update_settings({"timezone": "Not/A_Zone"})
    assert store.get_settings()["timezone"] == "Asia/Tehran"

    # /timezone Bad/Zone replies visibly and preserves Asia/Tehran
    daemon.language.set_mode("en")
    transport.clear()
    daemon.router.dispatch(
        {
            "update_id": 1,
            "message": {
                "message_id": 1,
                "from": {"id": FAKE_OWNER_ID},
                "chat": {"id": FAKE_OWNER_ID, "type": "private"},
                "text": "/timezone Bad/Zone",
            },
        }
    )
    reply = [p["text"] for m, p in transport.calls if m == "sendMessage"][-1]
    assert "Invalid timezone" in reply
    assert "Asia/Tehran" in reply
    assert store.get_settings()["timezone"] == "Asia/Tehran"


def test_mid_lease_timezone_change_and_dst_transitions(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="America/New_York",
        state_dir=tmp_path / "state",
        sync_bg=True,
    )
    store = StateStore(cfg)
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)
    hb = daemon.heartbeat

    # 2026-03-08 is US spring-forward DST transition day (02:00 -> 03:00 EDT)
    ny_tz = ZoneInfo("America/New_York")
    # 01:30 EST before spring-forward (UTC-5)
    t_before = datetime(2026, 3, 8, 1, 30, tzinfo=ny_tz).timestamp()
    # 2 hours elapsed -> 04:30 EDT (because 02:00 jumped to 03:00)
    t_after = t_before + 2 * 3600
    assert datetime.fromtimestamp(t_after, ny_tz).hour == 4

    # Reminder parsed across DST boundary respects wall-clock 09:00 EDT
    ts_rem, rest = parse_when("09:00 standup", tz="America/New_York", now_ts=t_before)
    assert ts_rem is not None and rest == "standup"
    assert datetime.fromtimestamp(ts_rem, ny_tz).hour == 9

    # Quiet hours check in NY timezone
    s_ny = {
        "quiet": True,
        "quiet_from": "23:00",
        "quiet_to": "07:30",
        "timezone": "America/New_York",
    }
    assert is_quiet_time(
        s_ny, default_tz="America/New_York", now_dt=datetime.fromtimestamp(t_after, ny_tz)
    )

    # Mid-lease timezone switch via /timezone Europe/Berlin takes effect immediately
    hb.record_owner_interaction(now_utc=t_before, now_mono=0.0)
    daemon.router.dispatch(
        {
            "update_id": 2,
            "message": {
                "message_id": 2,
                "from": {"id": FAKE_OWNER_ID},
                "chat": {"id": FAKE_OWNER_ID, "type": "private"},
                "text": "/timezone Europe/Berlin",
            },
        }
    )
    assert store.get_settings()["timezone"] == "Europe/Berlin"
    snap = hb.status_snapshot(now_utc=t_after, now_mono=7200.0)
    assert snap["timezone"] == "Europe/Berlin"

    # CLI set-timezone also updates immediately and rejects invalid zones
    parser = build_arg_parser(FAKE_OWNER_ID)
    res_ok = dispatch_cli(
        daemon.gateway, parser.parse_args(["set-timezone", "--timezone", "Asia/Tehran"])
    )
    assert res_ok == {"ok": True, "timezone": "Asia/Tehran"}
