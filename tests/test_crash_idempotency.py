"""Crash recovery, idempotency, schema migration, quarantine, and backpressure tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.router import AlbumCollector
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.state.store import STATE_SCHEMA_VERSION, StateStore
from tests.conftest import FAKE_BOT_ID, FAKE_BOT_USERNAME, FAKE_OWNER_ID, BridgeEnv, FakeTransport


def _msg_update(owner_id: int, uid: int, mid: int, text: str) -> dict[str, Any]:
    return {
        "update_id": uid,
        "message": {
            "message_id": mid,
            "from": {"id": owner_id},
            "chat": {"id": owner_id, "type": "private"},
            "text": text,
        },
    }


def test_crash_after_queue_before_offset_does_not_duplicate(tmp_path: Path) -> None:
    """Crash (a): after inbox append + dedup mark, before offset write -> replay queues 0 items."""
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
        sync_bg=True,
    )
    store = StateStore(cfg)
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)

    upd = _msg_update(FAKE_OWNER_ID, uid=5001, mid=101, text="hello crash test")
    # Simulate poll_once queueing + marking processed, then dying before offset persists:
    transport.queue_response("getUpdates", {"ok": True, "result": [upd]})
    daemon.poll_once()
    assert len(store.read_jsonl(store.paths.inbox)) == 1
    assert store.read_offset() == 5002

    # Roll offset back to 0 to simulate crash right before write_offset()
    store.write_offset(0)

    # Restarted daemon receives same update_id from Telegram again
    daemon2 = ListenerDaemon(cfg, store=StateStore(cfg), transport=transport)
    transport.queue_response("getUpdates", {"ok": True, "result": [upd]})
    daemon2.poll_once()

    # Still exactly 1 item in inbox, zero duplicate worker tasks, and offset recovered!
    assert len(store.read_jsonl(store.paths.inbox)) == 1
    assert store.read_offset() == 5002


def test_crash_after_offset_before_drain_preserves_inbox(bridge_env: BridgeEnv) -> None:
    """Crash (b): after write_offset, before hook drains -> item stays safe in inbox.jsonl."""
    owner = bridge_env.config.owner_id
    upd = _msg_update(owner, uid=6001, mid=201, text="preserve me")
    bridge_env.transport.queue_response("getUpdates", {"ok": True, "result": [upd]})
    bridge_env.daemon.poll_once()

    assert bridge_env.store.read_offset() == 6002
    rows = bridge_env.store.read_jsonl(bridge_env.store.paths.inbox)
    assert len(rows) == 1
    assert rows[0]["text"] == "preserve me"
    assert rows[0]["idempotency_key"] == "upd:6001"


def test_crash_mid_album_persists_and_recovers_on_restart(tmp_path: Path) -> None:
    """Crash (c): mid-album items persisted in albums_pending.json recover after restart."""
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
        sync_bg=True,
    )
    store1 = StateStore(cfg)
    c1 = AlbumCollector(buffer_seconds=1.2, store=store1)
    now = 1_700_000_000.0
    ready = c1.collect(
        [
            {
                "chat_id": FAKE_OWNER_ID,
                "message_id": 1,
                "media_group_id": "grp1",
                "photo_file_id": "p1",
                "text": "cap",
            }
        ],
        now=now,
    )
    assert ready == []
    assert c1.has_pending is True

    # Simulate process restart with new AlbumCollector reading same state store
    store2 = StateStore(cfg)
    c2 = AlbumCollector(buffer_seconds=1.2, store=store2)
    assert c2.has_pending is True
    recovered = c2.collect([], now=now + 2.0)
    assert len(recovered) == 1
    assert recovered[0]["photos"] == ["p1"]
    assert recovered[0]["text"] == "cap"
    assert c2.has_pending is False


def test_crash_mid_multichunk_send_resumes_and_deduplicates(bridge_env: BridgeEnv) -> None:
    """Crash (d): multi-chunk failure resumes on chunk 2, and full retry deduplicates."""
    owner = bridge_env.config.owner_id
    gw = bridge_env.gateway
    long_text = ("بند آزمایشی طولانی برای تست تقسیم چندبخشی پیام. " * 220).strip()

    # Fail second sendMessage call to simulate crash mid-multi-chunk send
    bridge_env.transport.queue_response("sendMessage", {"ok": True, "result": {"message_id": 1001}})
    bridge_env.transport.queue_response(
        "sendMessage", {"ok": False, "error_code": 500, "description": "boom"}
    )
    res1 = gw.send_text(
        owner,
        long_text,
        reply_to=55,
        long_mode="split",
        no_thinking=True,
        idempotency_key="task:55",
    )
    assert res1["ok"] is False
    sent_count_1 = sum(1 for m, _ in bridge_env.transport.calls if m == "sendMessage")
    assert sent_count_1 == 2  # 1 succeeded, 2nd failed

    # Retry with same idempotency_key: skips chunk 0 (already sent!) and sends remaining chunk(s)
    bridge_env.transport.clear()
    res2 = gw.send_text(
        owner,
        long_text,
        reply_to=55,
        long_mode="split",
        no_thinking=True,
        idempotency_key="task:55",
    )
    assert res2["ok"] is True
    sent_count_2 = sum(1 for m, _ in bridge_env.transport.calls if m == "sendMessage")
    assert sent_count_2 >= 1

    # Calling again after completion returns deduplicated result with zero API calls
    bridge_env.transport.clear()
    res3 = gw.send_text(
        owner,
        long_text,
        reply_to=55,
        long_mode="split",
        no_thinking=True,
        idempotency_key="task:55",
    )
    assert res3["ok"] is True
    assert res3.get("deduplicated") is True
    assert bridge_env.transport.calls == []


def test_schema_v0_migration_future_quarantine_and_backpressure(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
    )
    store = StateStore(cfg)
    store.ensure_dir()

    # Legacy unversioned v0 settings migrates transparently and re-writes v1 envelope
    store.paths.settings.write_text(json.dumps({"quiet": True}), encoding="utf-8")
    loaded = store.get_settings()
    assert loaded["quiet"] is True
    updated = store.update_settings({"anim": False})
    assert updated["quiet"] is True
    raw_disk = json.loads(store.paths.settings.read_text(encoding="utf-8"))
    assert raw_disk["_schema_version"] == STATE_SCHEMA_VERSION
    assert raw_disk["data"]["quiet"] is True

    # Unsupported future schema version is quarantined rather than crash-looping
    store.paths.pending.write_text(
        json.dumps({"_schema_version": 999, "data": {"x": 1}}),
        encoding="utf-8",
    )
    assert store.read_pending() == {}
    assert any("pending.json.corrupt." in name for name in store.list_quarantined_files())

    # Bounded inbox backpressure drops oldest items when exceeding inbox_max_items
    big_batch = [{"id": i, "text": f"msg-{i}"} for i in range(cfg.limits.inbox_max_items + 25)]
    written, dropped = store.append_inbox_locked(big_batch)
    assert dropped == 25
    assert written == cfg.limits.inbox_max_items
    rows = store.read_jsonl(store.paths.inbox)
    assert len(rows) == cfg.limits.inbox_max_items
    assert rows[0]["id"] == 25

    # Bounded pending cap evicts oldest keys cleanly
    for i in range(cfg.limits.pending_max_items + 15):
        store.record_pending([f"{FAKE_OWNER_ID}:{i}"], now=1000.0 + i)
    assert len(store.read_pending()) == cfg.limits.pending_max_items
