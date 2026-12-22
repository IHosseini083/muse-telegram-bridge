"""Tests for status verbosity, real-stage single-bubble updates, and honest presence."""

from __future__ import annotations

import os
import time
from typing import Any

from telegram_bridge.config import normalize_status_verbosity
from telegram_bridge.domain.thinking import sanitize_status_detail
from tests.conftest import BridgeEnv


def _owner_msg(env: BridgeEnv, text: str, mid: int = 10) -> dict[str, Any]:
    owner = env.config.owner_id
    return {
        "update_id": mid,
        "message": {
            "message_id": mid,
            "from": {"id": owner},
            "chat": {"id": owner, "type": "private"},
            "text": text,
        },
    }


def _owner_cb(env: BridgeEnv, data: str, mid: int = 50, cid: str = "cb1") -> dict[str, Any]:
    owner = env.config.owner_id
    return {
        "update_id": mid,
        "callback_query": {
            "id": cid,
            "from": {"id": owner},
            "data": data,
            "message": {"message_id": mid, "chat": {"id": owner, "type": "private"}},
        },
    }


def test_verbosity_normalization_fails_quiet_and_persists(bridge_env: BridgeEnv) -> None:
    assert normalize_status_verbosity("quiet") == "quiet"
    assert normalize_status_verbosity("off") == "quiet"
    assert normalize_status_verbosity("normal") == "normal"
    assert normalize_status_verbosity("verbose") == "verbose"
    assert normalize_status_verbosity("log") == "log"
    # Fail-quiet rule for unrecognized / malformed values
    assert normalize_status_verbosity("screaming") == "quiet"
    assert normalize_status_verbosity(None) == "quiet"
    assert normalize_status_verbosity(123) == "quiet"

    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")

    # /verbose command sets & persists
    assert router.dispatch(_owner_msg(bridge_env, "/verbose verbose", mid=1)) == []
    assert bridge_env.store.get_settings()["status_verbosity"] == "verbose"

    # /verbose with no args renders picker with all 4 levels
    bridge_env.transport.clear()
    assert router.dispatch(_owner_msg(bridge_env, "/verbose", mid=2)) == []
    kb = bridge_env.transport.calls[-1][1]["reply_markup"]["inline_keyboard"]
    datas = [btn["callback_data"] for row in kb for btn in row]
    assert {"verb:quiet", "verb:normal", "verb:verbose", "verb:log"}.issubset(datas)

    # Callback verb:log persists
    assert router.dispatch(_owner_cb(bridge_env, "verb:log", mid=3, cid="cb_vlog")) == []
    assert bridge_env.store.get_settings()["status_verbosity"] == "log"

    # /settings toggle cycles cleanly through levels
    router.dispatch(_owner_cb(bridge_env, "set:status_verbosity", mid=4, cid="cb_cyc"))
    assert bridge_env.store.get_settings()["status_verbosity"] == "quiet"


def test_quiet_and_log_modes_emit_zero_status_messages(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    bridge_env.daemon.language.set_mode("en")

    for mode in ("quiet", "log"):
        bridge_env.store.update_settings({"status_verbosity": mode})
        bridge_env.transport.clear()
        bid = bridge_env.daemon.thinking.start(
            owner, 100 if mode == "quiet" else 101, bridge_env.daemon.commands.send_local
        )
        assert bid is None
        bridge_env.daemon.thinking.update_phase(
            owner,
            100 if mode == "quiet" else 101,
            "Running secret --token abc123",
            tool="shell --flag val",
        )
        bridge_env.daemon.thinking.tick()
        assert bridge_env.transport.calls == []

    # Log mode recorded scrubbed tool progress in tool_progress.jsonl
    rows = bridge_env.store.read_jsonl(bridge_env.store.paths.tool_progress)
    assert rows
    assert all("--flag" not in str(r.get("tool") or "") for r in rows)
    assert all("--token" not in str(r.get("phase") or "") for r in rows)


def test_single_bubble_edited_in_place_silent_and_cache_drop(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    bridge_env.daemon.language.set_mode("en")
    bridge_env.store.update_settings({"status_verbosity": "verbose", "stream": False})

    # Queue task so initial stage is honestly queued
    bridge_env.store.append_inbox_locked([{"chat_id": owner, "message_id": 200, "text": "hi"}])
    bridge_env.transport.clear()
    bid = bridge_env.daemon.thinking.start(
        owner, 200, bridge_env.daemon.commands.send_local, lang="en"
    )
    assert isinstance(bid, int)
    sends = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert len(sends) == 1
    assert sends[0]["disable_notification"] is True
    assert "queued" in sends[0]["text"].lower()
    assert "allow" not in sends[0]["text"].lower()

    # Worker updates phase/tool -> edits SAME bubble in place (no new sendMessage)
    bridge_env.transport.clear()
    bridge_env.daemon.thinking.update_phase(
        owner,
        200,
        "Inspecting config --password hunter2 | cat /etc/passwd",
        tool="run_command --secret xyz",
    )
    edits = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert len(edits) == 1
    assert edits[0]["message_id"] == bid
    assert not any(m == "sendMessage" for m, _ in bridge_env.transport.calls)
    assert "run_command" in edits[0]["text"]
    assert "hunter2" not in edits[0]["text"]
    assert "--password" not in edits[0]["text"]
    assert "/etc/passwd" not in edits[0]["text"]

    # Permanent edit failure (deleted bubble) drops cache and reposts fresh silently
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "editMessageText",
        {"ok": False, "error_code": 400, "description": "Bad Request: message to edit not found"},
    )
    bridge_env.daemon.thinking.update_phase(owner, 200, "Step two", tool="read_file")
    sends_after = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert len(sends_after) == 1
    assert sends_after[0]["disable_notification"] is True
    new_bid = bridge_env.store.read_dict(bridge_env.store.paths.thinking)[f"{owner}:200"][
        "bubble_id"
    ]
    assert new_bid != bid

    # "message is not modified" does NOT repost
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "editMessageText",
        {"ok": False, "error_code": 400, "description": "Bad Request: message is not modified"},
    )
    mid_out, retry_s = bridge_env.daemon.thinking.send_or_update_status(
        owner, f"{owner}:200", "unchanged"
    )
    assert mid_out == new_bid
    assert retry_s == 0.0
    assert not any(m == "sendMessage" for m, _ in bridge_env.transport.calls)


def test_allow_wording_only_when_unexpired_approval_pending(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    bridge_env.daemon.language.set_mode("en")
    bridge_env.store.update_settings({"status_verbosity": "normal", "stream": False})

    now = time.time()
    bridge_env.store.record_pending([f"{owner}:300"], now=now - 120)
    bridge_env.daemon.thinking.start(
        owner, 300, bridge_env.daemon.commands.send_local, lang="en", now=now - 120
    )

    # 1. Health tick after 120s with NO approval pending -> ZERO Allow wording / zero nudge spam!
    bridge_env.transport.clear()
    bridge_env.daemon.health_tick(now=now)
    assert not any(
        "allow" in str(p.get("text", "")).lower()
        for m, p in bridge_env.transport.calls
        if m in ("sendMessage", "editMessageText")
    )

    # 2. Timeout with NO approval pending -> NO Allow wording
    bridge_env.transport.clear()
    bridge_env.daemon.thinking.tick(now=now + 700)
    timeout_edits = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert timeout_edits
    assert "allow" not in timeout_edits[0]["text"].lower()

    # 3. Real unexpired approval pending -> Allow wording IS shown with remaining TTL
    bridge_env.store.record_pending([f"{owner}:301"], now=now)
    bridge_env.daemon.thinking.start(
        owner, 301, bridge_env.daemon.commands.send_local, lang="en", now=now
    )
    rec = bridge_env.daemon.approvals.create(
        chat_id=owner,
        reply_to=301,
        title="Deploy service",
        details="restart",
        plan="plan",
        category="deploy",
        risk="medium",
        ttl=180,
        now=now,
    )
    bridge_env.daemon.approvals.set_card_message_id(rec["id"], 7777)
    bridge_env.transport.clear()
    bridge_env.daemon.thinking.refresh_task_status(owner, 301, now=now + 5)
    appr_edits = [p for m, p in bridge_env.transport.calls if m == "editMessageText"]
    assert len(appr_edits) == 1
    assert "allow" in appr_edits[0]["text"].lower()
    assert "Deploy service" in appr_edits[0]["text"]

    # 4. Approval expires -> card auto-unblocks (empty keyboard) and bubble drops Allow wording
    bridge_env.transport.clear()
    bridge_env.daemon.health_tick(now=now + 200)
    card_edit = [p for m, p in bridge_env.transport.calls if p.get("message_id") == 7777]
    assert card_edit
    assert card_edit[0]["reply_markup"] == {"inline_keyboard": []}
    bubble_edits = [
        p
        for m, p in bridge_env.transport.calls
        if m == "editMessageText" and p.get("message_id") != 7777
    ]
    assert bubble_edits
    assert "allow" not in bubble_edits[-1]["text"].lower()


def test_honest_presence_short_description_and_status_doctor_fields(bridge_env: BridgeEnv) -> None:
    router = bridge_env.daemon.router
    bridge_env.daemon.language.set_mode("en")

    # Listener heartbeat fresh, NO verified Muse signal -> NEVER claim online/normal!
    bridge_env.store.touch_heartbeat(bridge_env.store.paths.loop_heartbeat)
    pres = bridge_env.daemon.presence.snapshot()
    assert pres.listener_alive is True
    assert pres.muse_verified_online is False

    # /status reports all 6 required fields plainly in en and fa
    bridge_env.transport.clear()
    assert router.dispatch(_owner_msg(bridge_env, "/status", mid=10)) == []
    st_en = bridge_env.transport.calls[-1][1]["text"]
    assert "unverified" in st_en.lower()
    assert "Listener:" in st_en
    assert "Last verified Muse activity:" in st_en
    assert "Heartbeat:" in st_en
    assert "Probe schedule:" in st_en
    assert "Queue depth:" in st_en
    assert "Last owner interaction:" in st_en
    assert "inactive" in st_en.lower()
    assert "NOT yet proven" in st_en

    # Persian /status
    bridge_env.daemon.language.set_mode("fa")
    bridge_env.transport.clear()
    assert router.dispatch(_owner_msg(bridge_env, "/status", mid=11)) == []
    st_fa = bridge_env.transport.calls[-1][1]["text"]
    assert "تأیید نشده" in st_fa
    assert "شنونده:" in st_fa
    assert "زمان‌بندی پایش" in st_fa
    assert "عمق صف:" in st_fa

    # /doctor surfaces telemetry metrics + probe alignment failure when heartbeat ON + no probe
    bridge_env.daemon.language.set_mode("en")
    bridge_env.store.update_settings({"heartbeat_enabled": True})
    bridge_env.daemon.metrics.inc("sleep_gaps_detected", 3)
    bridge_env.daemon.metrics.observe("sleep_gap_s", 1800.0)
    bridge_env.daemon.metrics.observe("wake_to_first_draft_ms", 25000.0)
    bridge_env.daemon.metrics.inc_labeled("dropped_reasons", "not_owner")
    bridge_env.daemon.metrics.inc_labeled("api_errors", "network_timeout")
    bridge_env.transport.clear()
    assert router.dispatch(_owner_msg(bridge_env, "/doctor", mid=12)) == []
    doc_en = bridge_env.transport.calls[-1][1]["text"]
    assert "Sleep gaps: 3" in doc_en
    assert "25.0s" in doc_en
    assert "not_owner:1" in doc_en
    assert "network_timeout:1" in doc_en
    assert "❌ Heartbeat probe (pending provisioning by Muse" in doc_en

    # Global short description syncs ONLY on state transitions with cooldown
    bridge_env.transport.clear()
    assert bridge_env.daemon.presence.sync_short_description(bridge_env.transport, now=1000.0)
    short_calls = [p for m, p in bridge_env.transport.calls if m == "setMyShortDescription"]
    assert short_calls
    assert all(
        "offline" in p["short_description"].lower() or "آفلاین" in p["short_description"]
        for p in short_calls
    )

    # Same state -> zero API calls
    bridge_env.transport.clear()
    assert (
        bridge_env.daemon.presence.sync_short_description(bridge_env.transport, now=1010.0) is False
    )
    assert bridge_env.transport.calls == []

    # Verified Muse activity + past cooldown -> transitions to online
    bridge_env.daemon.presence.record_verified_muse_activity(source="cli:send", now=1100.0)
    bridge_env.transport.clear()
    assert bridge_env.daemon.presence.sync_short_description(bridge_env.transport, now=1100.0)
    short_online = [p for m, p in bridge_env.transport.calls if m == "setMyShortDescription"]
    assert short_online
    assert all(
        "online" in p["short_description"].lower() or "آنلاین" in p["short_description"]
        for p in short_online
    )

    # Shutdown forces offline even inside cooldown
    bridge_env.transport.clear()
    assert bridge_env.daemon.presence.sync_short_description(
        bridge_env.transport, now=1105.0, force_offline=True
    )

    # Clean up muse_heartbeat file test
    os.utime(bridge_env.store.paths.loop_heartbeat, None)
    assert sanitize_status_detail("git commit -m 'secret message' --amend") == "git commit"


def test_typing_indicator_follows_active_processing_and_stops(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    now = time.time()
    bridge_env.store.append_inbox_locked([{"chat_id": owner, "message_id": 400, "text": "q"}])
    bridge_env.store.record_pending([f"{owner}:400"], now=now - 30)

    # Unverified Muse + queued past wake_grace -> NO typing indicator
    bridge_env.transport.clear()
    bridge_env.daemon.health_tick(now=now)
    assert not any(m == "sendChatAction" for m, _ in bridge_env.transport.calls)

    # Drained from inbox (processing) -> emits typing indicator
    bridge_env.store.paths.inbox.unlink()
    bridge_env.transport.clear()
    bridge_env.daemon.health_tick(now=now + 5)
    assert any(
        m == "sendChatAction" and p.get("chat_id") == owner for m, p in bridge_env.transport.calls
    )

    # Pending cleared (done) -> typing stops
    bridge_env.store.clear_pending(owner, 400)
    bridge_env.transport.clear()
    bridge_env.daemon.health_tick(now=now + 15)
    assert not any(m == "sendChatAction" for m, _ in bridge_env.transport.calls)


def test_heartbeat_probe_updates_probe_schedule_and_shows_unproven(bridge_env: BridgeEnv) -> None:
    hb = bridge_env.daemon.heartbeat
    bridge_env.store.update_settings({"heartbeat_enabled": True})
    assert hb.probe_schedule_state()[0] == "pending_provision"

    # Skipped check-only updates cron liveness without pretending a real probe executed.
    hb.run_probe(check_only=True)
    assert hb.probe_schedule_state()[0] == "skipped"
    snap_skip = hb.status_snapshot()
    assert snap_skip["probe_cron_alive"] is True
    assert snap_skip["last_probe_ts"] == 0.0
    assert snap_skip["probe_skip_reason"] == "no_owner_interaction"

    # Once owner interacts and a real probe executes, state becomes active.
    hb.record_owner_interaction()
    res = hb.run_probe()
    assert res["probed"] is True
    assert hb.probe_schedule_state()[0] == "active"
    assert hb.status_snapshot()["last_probe_ts"] > 0.0

    # Report explicitly shows probe schedule, cron status, last real probe, and unproven notice.
    rep_en = hb.render_report("en")
    assert "Probe schedule:" in rep_en
    assert "Cron status:" in rep_en
    assert "Last real probe:" in rep_en
    assert "Skip reason:" in rep_en
    assert "NOT yet proven" in rep_en
    rep_fa = hb.render_report("fa")
    assert "زمان‌بندی پایش" in rep_fa
    assert "وضعیت کران" in rep_fa
    assert "آخرین بررسی واقعی" in rep_fa
    assert "دلیل ردشدن" in rep_fa
    assert "هنوز در تست زنده اثبات نشده" in rep_fa
