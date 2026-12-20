"""Tests for VM reliability: cleanup, reconciliation, timeout dedup, latch, and watchdog."""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path

from telegram_bridge.config import BridgeConfig
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.state.store import StateStore
from tests.conftest import (
    FAKE_BOT_ID,
    FAKE_BOT_USERNAME,
    FAKE_OWNER_ID,
    BridgeEnv,
    FakeTransport,
)


def test_startup_cleanup_removes_orphan_tmp_and_stale_locks_safely(bridge_env: BridgeEnv) -> None:
    sdir = bridge_env.store.paths.state_dir
    sdir.mkdir(parents=True, exist_ok=True)
    now = time.time()

    # 1. Orphaned temp file from a definitively dead PID (old enough)
    dead_tmp = sdir / "albums_pending.json.tmp.999999.123"
    dead_tmp.write_text("{partial", encoding="utf-8")
    os.utime(dead_tmp, (now - 10, now - 10))

    # 2. Very old temp file even with current PID
    old_tmp = sdir / f"settings.json.tmp.{os.getpid()}.1"
    old_tmp.write_text("{stale", encoding="utf-8")
    os.utime(old_tmp, (now - 600, now - 600))

    # 3. Fresh active temp file (MUST NOT be removed!)
    fresh_tmp = sdir / f"history.jsonl.tmp.{os.getpid()}.2"
    fresh_tmp.write_text("{writing", encoding="utf-8")

    # 4. Stale bubble lock for inactive task
    stale_lock = sdir / f"bubble_{FAKE_OWNER_ID}_999.lock"
    stale_lock.write_text("", encoding="utf-8")
    os.utime(stale_lock, (now - 100, now - 100))

    # 5. Active bubble lock referenced by thinking.json (MUST NOT be removed!)
    active_lock = sdir / f"bubble_{FAKE_OWNER_ID}_123.lock"
    active_lock.write_text("", encoding="utf-8")
    os.utime(active_lock, (now - 100, now - 100))
    bridge_env.store.update_dict(
        bridge_env.store.paths.thinking,
        lambda _cur: {
            f"{FAKE_OWNER_ID}:123": {
                "chat_id": FAKE_OWNER_ID,
                "mode": "bubble",
                "bubble_id": 500,
                "start": now - 50,
                "done": False,
            }
        },
    )

    counts = bridge_env.store.cleanup_stale_state_files(now=now, startup=True)
    assert counts["tmp"] == 2
    assert counts["locks"] == 1
    assert not dead_tmp.exists()
    assert not old_tmp.exists()
    assert fresh_tmp.exists()
    assert not stale_lock.exists()
    assert active_lock.exists()


def test_reconcile_on_startup_hydrates_active_and_cleans_stale_bubbles(
    bridge_env: BridgeEnv,
) -> None:
    owner = bridge_env.config.owner_id
    now = time.time()
    bridge_env.store.update_dict(
        bridge_env.store.paths.thinking,
        lambda _cur: {
            f"{owner}:10": {
                "chat_id": owner,
                "mode": "bubble",
                "bubble_id": 8010,
                "start": now - 30,
                "done": False,
                "lang": "en",
            },
            f"{owner}:11": {
                "chat_id": owner,
                "mode": "bubble",
                "bubble_id": 8011,
                "start": now - 900,
                "done": False,
                "lang": "en",
            },
            f"{owner}:12": {
                "chat_id": owner,
                "mode": "bubble",
                "bubble_id": 8012,
                "start": now - 100,
                "done": False,
                "lang": "en",
            },
        },
    )
    bridge_env.store.record_cancel(f"{owner}:12", now=now)
    bridge_env.transport.clear()

    cleaned = bridge_env.daemon.thinking.reconcile_on_startup(now=now)
    assert cleaned == 2

    # Active bubble 10 hydrated into cache so next edit reuses message_id 8010
    assert bridge_env.daemon.thinking._status_cache[(str(owner), f"{owner}:10")] == 8010

    # Expired bubble 11 edited with empty keyboard & no Allow wording
    expired_edits = [
        p
        for m, p in bridge_env.transport.calls
        if m == "editMessageText" and p["message_id"] == 8011
    ]
    assert expired_edits
    assert expired_edits[0]["reply_markup"] == {"inline_keyboard": []}
    assert "allow" not in expired_edits[0]["text"].lower()

    # Cancelled bubble 12 stripped Stop button
    cancel_edits = [
        p
        for m, p in bridge_env.transport.calls
        if m == "editMessageReplyMarkup" and p["message_id"] == 8012
    ]
    assert cancel_edits
    assert cancel_edits[0]["reply_markup"] == {"inline_keyboard": []}


def test_poll_network_timeout_dedup_and_recovery(bridge_env: BridgeEnv, caplog: object) -> None:
    daemon = bridge_env.daemon
    caplog_ctx = caplog  # type: ignore[assignment]
    with caplog_ctx.at_level(logging.WARNING, logger="telegram_bridge"):  # type: ignore[attr-defined]
        bridge_env.transport.queue_response(
            "getUpdates",
            {"ok": False, "error_class": "network_timeout", "description": "timed out"},
        )
        daemon.poll_once()
        # Transient single timeout does not surface warning spam or last_error
        assert daemon.last_error == ""
        api_warnings = [r for r in caplog_ctx.records if r.getMessage() == "api_error"]  # type: ignore[attr-defined]
        assert api_warnings == []

        # 3 consecutive timeouts record last_error
        for _ in range(2):
            bridge_env.transport.queue_response(
                "getUpdates",
                {"ok": False, "error_class": "network_timeout", "description": "timed out"},
            )
            daemon.poll_once()
        assert "timed out" in daemon.last_error

        # Successful poll clears transient last_error
        bridge_env.transport.queue_response("getUpdates", {"ok": True, "result": []})
        daemon.poll_once()
        assert daemon.last_error == ""


def test_rich_capability_latch_and_transient_no_duplicate(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    rich_html = (
        "<h2>Report</h2><p>" + ("Long structured paragraph content. " * 4) + "</p>"
        "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>2</td></tr></table>"
    )

    # 1. Transient failure (network_timeout) MUST NOT fall back to sendMessage (duplicate risk)
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "sendRichMessage",
        {"ok": False, "error_class": "network_timeout", "description": "timed out"},
    )
    res_t = bridge_env.gateway.send_text(owner, rich_html, reply_to=50, rich=True)
    assert res_t["ok"] is False
    assert not any(m == "sendMessage" for m, _ in bridge_env.transport.calls)
    assert bridge_env.gateway.sender._rich_latched_off is False

    # 2. Permanent unsupported failure latches rich off and falls back cleanly to HTML sendMessage
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "sendRichMessage",
        {"ok": False, "error_code": 404, "description": "Not Found: method not found"},
    )
    res_p = bridge_env.gateway.send_text(owner, rich_html, reply_to=51, rich=True)
    assert res_p["ok"] is True
    assert bridge_env.gateway.sender._rich_latched_off is True
    assert any(m == "sendMessage" for m, _ in bridge_env.transport.calls)

    # 3. Subsequent send skips sendRichMessage entirely
    bridge_env.transport.clear()
    res_next = bridge_env.gateway.send_text(owner, rich_html, reply_to=52, rich=True)
    assert res_next["ok"] is True
    assert not any(m == "sendRichMessage" for m, _ in bridge_env.transport.calls)


def test_normal_finalization_deletes_bubble_and_sends_reply_once(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    bridge_env.store.update_settings({"stream": False, "status_verbosity": "normal"})
    bid = bridge_env.daemon.thinking.start(owner, 60, bridge_env.daemon.commands.send_local)
    assert bid is not None

    bridge_env.transport.clear()
    res = bridge_env.gateway.send_text(owner, "Final answer", reply_to=60)
    assert res["ok"] is True
    assert any(
        m == "deleteMessage" and p.get("message_id") == bid for m, p in bridge_env.transport.calls
    )
    send_calls = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert len(send_calls) == 1
    assert send_calls[0]["text"] == "Final answer"


def test_poll_loop_watchdog_triggers_exit_75_after_three_strikes(tmp_path: Path) -> None:
    mono_now = [1000.0]
    exit_codes: list[int] = []
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="UTC",
        state_dir=tmp_path / "state",
        sync_bg=True,
    )
    store = StateStore(cfg)
    transport = FakeTransport()
    daemon = ListenerDaemon(
        cfg,
        store=store,
        transport=transport,
        mono_fn=lambda: mono_now[0],
        exit_fn=lambda code: exit_codes.append(code),
    )

    # Simulate poll loop frozen at t=1000 while monotonic clock advances past wedge threshold
    for strike in range(3):
        mono_now[0] += 130.0
        daemon.health_tick(now=1_700_000_000.0 + strike * 130.0)
        if strike < 2:
            assert exit_codes == []

    assert exit_codes == [75]
    hb = store.read_dict(store.paths.heartbeat)
    assert hb.get("last_watchdog_reason") == "poll_loop_wedged"
    assert hb.get("last_watchdog_restart_ts") is not None
