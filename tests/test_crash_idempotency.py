"""Crash recovery, idempotency, schema migration, quarantine, and backpressure tests."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.router import AlbumCollector
from telegram_bridge.domain.streaming import DraftRateLimiter
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.errors import CircuitBreaker, FutureSchemaError, compute_backoff_s
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import STATE_SCHEMA_VERSION, StateStore
from telegram_bridge.transport.client import DynamicCredentialProvider, TelegramClient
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

    # Unsupported future schema version MUST refuse to start/read and MUST NOT quarantine/reset!
    pending_payload = {"_schema_version": 999, "data": {"x": 1}}
    store.paths.pending.write_text(json.dumps(pending_payload), encoding="utf-8")
    with pytest.raises(FutureSchemaError):
        store.read_pending()
    with pytest.raises(FutureSchemaError):
        store.validate_state_schemas()
    assert json.loads(store.paths.pending.read_text(encoding="utf-8")) == pending_payload
    assert not any("pending.json.corrupt." in name for name in store.list_quarantined_files())

    # Remove future-schema test file and verify malformed JSON STILL quarantines cleanly
    store.paths.pending.unlink()
    store.paths.settings.write_text("{corrupt-json", encoding="utf-8")
    assert store.get_settings()["length"] == "normal"
    assert any("settings.json.corrupt." in name for name in store.list_quarantined_files())

    # Bounded inbox backpressure spills excess newest items to inbox.overflow.jsonl in strict FIFO!
    big_batch = [{"id": i, "text": f"msg-{i}"} for i in range(cfg.limits.inbox_max_items + 25)]
    written, spilled = store.append_inbox_locked(big_batch)
    assert spilled == 25
    assert written == cfg.limits.inbox_max_items
    rows = store.read_jsonl(store.paths.inbox)
    assert len(rows) == cfg.limits.inbox_max_items
    assert rows[0]["id"] == 0
    assert rows[-1]["id"] == cfg.limits.inbox_max_items - 1
    overflow_rows = store.read_jsonl(store.paths.inbox_overflow)
    assert [r["id"] for r in overflow_rows] == list(
        range(cfg.limits.inbox_max_items, cfg.limits.inbox_max_items + 25)
    )
    assert store.overflow_count() == 25

    # Draining primary promotes overflow cleanly in strict FIFO order with zero dropped messages
    status1, drained1 = store.drain_inbox_locked()
    assert status1 == "drained"
    assert [r["id"] for r in drained1] == list(range(cfg.limits.inbox_max_items))
    assert store.overflow_count() == 0
    status2, drained2 = store.drain_inbox_locked()
    assert status2 == "drained"
    assert [r["id"] for r in drained2] == list(
        range(cfg.limits.inbox_max_items, cfg.limits.inbox_max_items + 25)
    )

    # Bounded pending cap evicts oldest keys cleanly
    for i in range(cfg.limits.pending_max_items + 15):
        store.record_pending([f"{FAKE_OWNER_ID}:{i}"], now=1000.0 + i)
    assert len(store.read_pending()) == cfg.limits.pending_max_items


def test_dispatch_exception_preserves_message_and_holds_offset(tmp_path: Path) -> None:
    """Blocker regression: a dispatch failure MUST NEVER mark processed or advance offset."""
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

    # 1. Single update whose dispatch raises -> offset stays 0, processed False, inbox empty
    upd_fail = _msg_update(FAKE_OWNER_ID, uid=7001, mid=301, text="must survive crash")
    orig_dispatch = daemon.router.dispatch
    calls = 0

    def _flaky_single(upd: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient dispatch boom")
        return orig_dispatch(upd)

    daemon.router.dispatch = _flaky_single  # type: ignore[method-assign]
    transport.queue_response("getUpdates", {"ok": True, "result": [upd_fail]})
    _, suggested_sleep = daemon.poll_once()
    assert suggested_sleep is None
    assert store.read_offset() == 0
    assert store.is_update_processed(7001) is False
    assert store.read_jsonl(store.paths.inbox) == []

    # Redelivery on next poll succeeds and delivers the message into inbox.jsonl
    transport.queue_response("getUpdates", {"ok": True, "result": [upd_fail]})
    _, ok_sleep = daemon.poll_once()
    assert ok_sleep == 0.0
    assert store.read_offset() == 7002
    assert store.is_update_processed(7001) is True
    assert [r["text"] for r in store.read_jsonl(store.paths.inbox)] == ["must survive crash"]

    # 2. Mixed batch [ok (7002), fail (7003), ok (7004)] -> offset holds at 7003,
    #    7002 & 7004 are marked processed, 7003 is retried on next poll and 7004 deduplicates.
    fail_7003 = True

    def _flaky_batch(upd: Any) -> Any:
        if upd.get("update_id") == 7003 and fail_7003:
            raise RuntimeError("middle item failed")
        return orig_dispatch(upd)

    daemon.router.dispatch = _flaky_batch  # type: ignore[method-assign]
    batch = [
        _msg_update(FAKE_OWNER_ID, uid=7002, mid=302, text="first ok"),
        _msg_update(FAKE_OWNER_ID, uid=7003, mid=303, text="middle failed"),
        _msg_update(FAKE_OWNER_ID, uid=7004, mid=304, text="third ok"),
    ]
    transport.queue_response("getUpdates", {"ok": True, "result": batch})
    daemon.poll_once()
    assert store.read_offset() == 7003  # Held BEFORE failed 7003!
    assert store.is_update_processed(7002) is True
    assert store.is_update_processed(7003) is False
    assert store.is_update_processed(7004) is True

    fail_7003 = False
    transport.queue_response("getUpdates", {"ok": True, "result": batch[1:]})
    daemon.poll_once()
    assert store.read_offset() == 7005
    texts = [r["text"] for r in store.read_jsonl(store.paths.inbox)]
    assert texts.count("first ok") == 1
    assert texts.count("middle failed") == 1
    assert texts.count("third ok") == 1


def test_retry_after_120_honored_uncapped_across_all_paths(tmp_path: Path) -> None:
    """Telegram's explicit retry_after=120 MUST NOT be clamped by 30s backoff/429 caps."""
    # 1. compute_backoff_s + TelegramClient 429 retry
    assert compute_backoff_s(0, max_s=30.0, retry_after=120) == 120.0
    assert compute_backoff_s(10, base_s=2.0, max_s=30.0, jitter_ratio=0.0) == 30.0

    sleeps: list[float] = []
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
        cli_mode=True,
    )
    store = StateStore(cfg)

    class _FakeCreds(DynamicCredentialProvider):
        def get_surrogate(self, credential_id: str) -> str:
            return "123:ABC"

    client = TelegramClient(cfg, store, _FakeCreds(), sleep_fn=sleeps.append)
    calls = 0

    def _raw(method: str, payload: Any, timeout: int) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"ok": False, "error_code": 429, "parameters": {"retry_after": 120}}
        return {"ok": True, "result": {"message_id": 1}}

    client._raw_json_call = _raw  # type: ignore[method-assign]
    res = client.call("sendMessage", {"chat_id": FAKE_OWNER_ID, "text": "hi"})
    assert res["ok"] is True
    assert sleeps == [120.0]

    # 2. streaming DraftRateLimiter.record_retry_after
    limiter = DraftRateLimiter(store, clock_fn=lambda: 1000.0)
    assert limiter.record_retry_after(FAKE_OWNER_ID, 120, now=1000.0) == 1120.0

    # 3. thinking.py 429 retry_until
    daemon = ListenerDaemon(
        BridgeConfig(
            owner_id=FAKE_OWNER_ID,
            bot_username=FAKE_BOT_USERNAME,
            bot_id=FAKE_BOT_ID,
            timezone="Asia/Tehran",
            state_dir=tmp_path / "state2",
            sync_bg=True,
        ),
        store=StateStore(
            BridgeConfig(
                owner_id=FAKE_OWNER_ID,
                bot_username=FAKE_BOT_USERNAME,
                bot_id=FAKE_BOT_ID,
                timezone="Asia/Tehran",
                state_dir=tmp_path / "state2",
                sync_bg=True,
            )
        ),
        transport=FakeTransport(),
    )
    daemon.store.update_settings({"stream": False})
    daemon.thinking.start(FAKE_OWNER_ID, 99, daemon.commands.send_local)
    daemon.transport.queue_response(
        "editMessageText",
        {"ok": False, "error_code": 429, "parameters": {"retry_after": 120}},
    )
    key = f"{FAKE_OWNER_ID}:99"
    daemon.store.update_dict(
        daemon.store.paths.thinking,
        lambda cur: {**cur, key: {**cur[key], "start": 4990.0, "last_edit": 0.0}},
    )
    daemon.thinking.tick(now=5000.0, fallback_send_fn=daemon.commands.send_local)
    th_rec = daemon.store.read_dict(daemon.store.paths.thinking)[key]
    assert th_rec["retry_until"] == 5120.0

    # 4. daemon.poll_once getUpdates 429 delay
    daemon.transport.queue_response(
        "getUpdates",
        {"ok": False, "error_code": 429, "parameters": {"retry_after": 120}},
    )
    _, delay = daemon.poll_once()
    assert delay == 120.0


def test_circuit_breaker_half_open_and_metrics_batching_and_type_safety(tmp_path: Path) -> None:
    """Verify 3-state CircuitBreaker, getUpdates exemption, and batched/safe MetricsStore."""
    now = [100.0]
    cb = CircuitBreaker(failure_threshold=2, cooldown_s=30.0, mono_fn=lambda: now[0])
    assert cb.state() == "closed"
    assert cb.record_failure() is False
    assert cb.record_failure() is True
    assert cb.state() == "open"
    assert cb.allow_request() is False

    # After cooldown -> half_open allows ONE probe, blocks concurrent second
    now[0] += 31.0
    assert cb.state() == "half_open"
    assert cb.allow_request() is True
    assert cb.allow_request() is False  # Concurrent request blocked while probe in flight

    # Half-open failure immediately reopens with fresh cooldown
    assert cb.record_failure() is True
    assert cb.state() == "open"
    assert cb.allow_request() is False

    # After second cooldown, half-open success closes the breaker
    now[0] += 31.0
    assert cb.allow_request() is True
    assert cb.record_success() is True
    assert cb.state() == "closed"

    # getUpdates bypasses open breaker in TelegramClient
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state_cb",
    )
    store = StateStore(cfg)
    cb2 = CircuitBreaker(failure_threshold=1, cooldown_s=60.0, mono_fn=lambda: 100.0)
    cb2.record_failure()
    fake = FakeTransport()
    client = TelegramClient(cfg, store, breaker=cb2)
    client._raw_json_call = lambda m, p, t: fake.call(m, p)  # type: ignore[method-assign]
    assert client.call("sendMessage", {"chat_id": FAKE_OWNER_ID, "text": "x"})["ok"] is False
    assert client.call("getUpdates", {"offset": 0})["ok"] is True

    # MetricsStore batches increments (no disk RMW until batch/interval/snapshot)
    writes = 0
    orig_atomic = store.atomic_write_text

    def _counting_write(path: Path, content: str) -> None:
        nonlocal writes
        if path == store.paths.metrics:
            writes += 1
        orig_atomic(path, content)

    store.atomic_write_text = _counting_write  # type: ignore[method-assign]
    metrics = MetricsStore(store, flush_batch_size=20, flush_interval_s=60.0, mono_fn=lambda: 10.0)
    for _ in range(10):
        metrics.inc("updates_received")
    assert writes == 0  # Zero disk writes while buffered!
    snap = metrics.snapshot()
    assert writes == 1
    assert snap["counters"]["updates_received"] == 10

    # Valid JSON with wrong field types never raises on snapshot or flush
    store.paths.metrics.write_text(
        json.dumps(
            {
                "_schema_version": 1,
                "data": {
                    "counters": {"bad": "str", "flag": True, "ok": 3},
                    "labeled": "not-a-dict",
                    "samples": {"lat": ["bad", None, 4.5, True]},
                },
            }
        ),
        encoding="utf-8",
    )
    metrics.inc("ok", 2)
    safe_snap = metrics.snapshot()
    assert safe_snap["counters"] == {"ok": 5}
    assert safe_snap["latencies"]["lat"]["max"] == 4.5


def test_overflow_surfaces_in_diag_heartbeat_and_owner_alert(bridge_env: BridgeEnv) -> None:
    """Inbox overflow spills safely, alerts owner once, and surfaces in /diag & /heartbeat."""
    owner = bridge_env.config.owner_id
    bridge_env.daemon.language.set_mode("en")
    batch = [
        {"chat_id": owner, "message_id": 800 + i, "text": f"m{i}"}
        for i in range(bridge_env.config.limits.inbox_max_items + 5)
    ]
    bridge_env.transport.clear()
    bridge_env.daemon.router.queue_items(batch)
    assert bridge_env.store.overflow_count() == 5
    alerts = [
        p["text"]
        for m, p in bridge_env.transport.calls
        if m == "sendMessage" and "overflow" in p.get("text", "").lower()
    ]
    assert len(alerts) == 1
    assert "Overflow: 5" in bridge_env.daemon.commands.diag_text()
    assert "Inbox overflow: 5" in bridge_env.daemon.heartbeat.render_report("en")
    assert any(
        not ok and "overflow" in lbl.lower()
        for ok, lbl, _ in bridge_env.daemon.commands.status_cmds.doctor_checks()
    )


def test_poison_update_dead_letters_after_cap_alerts_once_and_replays_once(tmp_path: Path) -> None:
    """Permanent dispatch failure retries up to cap, dead-letters once, and replays safely."""
    from telegram_bridge.config import resolve_max_dispatch_attempts
    from telegram_bridge.domain.diag_bundle import build_redacted_diag_bundle
    from telegram_bridge.entrypoints.gateway import TelegramGateway, build_arg_parser, dispatch_cli

    assert resolve_max_dispatch_attempts({}) == 5
    assert resolve_max_dispatch_attempts({"max_dispatch_attempts": 0}) == 1
    assert resolve_max_dispatch_attempts({"max_dispatch_attempts": 999}) == 20
    assert resolve_max_dispatch_attempts({"max_dispatch_attempts": True}) == 5
    assert resolve_max_dispatch_attempts({"max_dispatch_attempts": "3"}) == 3
    assert resolve_max_dispatch_attempts({"max_dispatch_attempts": "bad"}) == 5

    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state_dlq",
        sync_bg=True,
    )
    store = StateStore(cfg)
    store.update_settings({"max_dispatch_attempts": 3, "language": "en"})
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)

    secret_tok = "123456789" + ":" + "AAE" + "z" * 30 + "-"
    poison = _msg_update(FAKE_OWNER_ID, uid=8001, mid=401, text=f"poison body {secret_tok}")
    orig_dispatch = daemon.router.dispatch

    def _always_fail(upd: Any) -> Any:
        if upd.get("update_id") == 8001:
            raise RuntimeError(f"permanent boom {secret_tok}")
        return orig_dispatch(upd)

    daemon.router.dispatch = _always_fail  # type: ignore[method-assign]

    # Attempts 1 & 2 hold offset and do not dead-letter or alert yet.
    for expected_count in (1, 2):
        transport.clear()
        transport.queue_response("getUpdates", {"ok": True, "result": [poison]})
        _, delay = daemon.poll_once()
        assert delay is None
        assert store.read_offset() == 0
        assert store.is_update_processed(8001) is False
        assert store.dead_letter_count() == 0
        assert store.read_dispatch_attempts()["8001"]["count"] == expected_count
        assert not any(m == "sendMessage" for m, _ in transport.calls)

    # Attempt 3 hits cap -> dead-letters once, scrubs secret, clears attempts, advances offset,
    # alerts owner once (no message content).
    transport.clear()
    transport.queue_response("getUpdates", {"ok": True, "result": [poison]})
    _, delay3 = daemon.poll_once()
    assert delay3 == 0.0
    assert store.read_offset() == 8002
    assert store.is_update_processed(8001) is True
    assert store.is_update_dead_lettered(8001) is True
    assert "8001" not in store.read_dispatch_attempts()
    assert store.dead_letter_count() == 1

    alerts = [p["text"] for m, p in transport.calls if m == "sendMessage"]
    assert len(alerts) == 1
    assert "8001" in alerts[0]
    assert "dead_letter.json" in alerts[0]
    assert "poison body" not in alerts[0]
    assert secret_tok not in alerts[0]

    # Secret must be scrubbed in persisted dead_letter.json.
    dl_raw = store.paths.dead_letter.read_text(encoding="utf-8")
    assert secret_tok not in dl_raw
    assert "[REDACTED_TOKEN]" in dl_raw

    # Simulated restart: redelivery does NOT re-dispatch or re-alert, and diag/doctor/bundle show
    # dead-letter COUNT ONLY (never message content).
    daemon2 = ListenerDaemon(cfg, store=StateStore(cfg), transport=transport)
    transport.clear()
    transport.queue_response("getUpdates", {"ok": True, "result": [poison]})
    daemon2.poll_once()
    assert not any(m == "sendMessage" for m, _ in transport.calls)
    assert "Dead-letter: 1" in daemon2.commands.diag_text()
    assert any(
        not ok and "dead-letter" in lbl.lower()
        for ok, lbl, _ in daemon2.commands.status_cmds.doctor_checks()
    )
    bundle = build_redacted_diag_bundle(cfg, store, daemon2.metrics, daemon2.heartbeat)
    assert bundle["dead_letter_count"] == 1
    assert bundle["settings"]["max_dispatch_attempts"] == 3
    assert "poison body" not in json.dumps(bundle, ensure_ascii=False)

    # rotate_all prunes stale dispatch_attempts but NEVER drops dead_letter entries.
    store.record_dispatch_failure(9999, "unknown", now=100.0)
    store.rotate_all(now=100.0 + 100_000.0)
    assert "9999" not in store.read_dispatch_attempts()
    assert store.dead_letter_count() == 1

    # CLI list returns metadata only (no message body).
    gw = TelegramGateway(cfg, store, transport)
    parser = build_arg_parser(FAKE_OWNER_ID)
    listed = dispatch_cli(gw, parser.parse_args(["dead-letter-list"]))
    assert listed["ok"] is True
    assert listed["count"] == 1
    assert listed["items"][0]["update_id"] == 8001
    assert "poison body" not in json.dumps(listed, ensure_ascii=False)

    # Failed replay leaves entry unresolved and replayable.
    orig_replay = ListenerDaemon.replay_dead_letter

    def _check_fail_replay(self: ListenerDaemon, uid: int) -> dict[str, Any]:
        self.router.dispatch = _always_fail  # type: ignore[method-assign]
        return orig_replay(self, uid)

    ListenerDaemon.replay_dead_letter = _check_fail_replay  # type: ignore[method-assign]
    try:
        failed_res = dispatch_cli(
            gw, parser.parse_args(["dead-letter-replay", "--update-id", "8001"])
        )
    finally:
        ListenerDaemon.replay_dead_letter = orig_replay  # type: ignore[method-assign]
    assert failed_res["ok"] is False
    assert store.dead_letter_count() == 1

    # Successful replay processes the update once; second replay deduplicates cleanly.
    ok_res = dispatch_cli(gw, parser.parse_args(["dead-letter-replay", "--update-id", "8001"]))
    assert ok_res["ok"] is True
    assert ok_res["queued"] == 1
    assert store.dead_letter_count() == 0
    inbox_texts = [r["text"] for r in store.read_jsonl(store.paths.inbox)]
    assert len(inbox_texts) == 1
    assert inbox_texts[0].startswith("poison body ")

    dup_res = dispatch_cli(gw, parser.parse_args(["dead-letter-replay", "--update-id", "8001"]))
    assert dup_res["ok"] is False
    assert dup_res.get("deduplicated") is True
    assert len(store.read_jsonl(store.paths.inbox)) == 1


def test_transient_failures_below_cap_and_stranger_never_enter_dlq(tmp_path: Path) -> None:
    """Transient failures below cap clear on success; strangers never enter retry/DLQ state."""
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state_transient",
        sync_bg=True,
    )
    store = StateStore(cfg)
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)
    orig_dispatch = daemon.router.dispatch
    attempts = 0

    def _fail_four_times(upd: Any) -> Any:
        nonlocal attempts
        if upd.get("update_id") == 8100:
            attempts += 1
            if attempts <= 4:
                raise RuntimeError("transient error")
        return orig_dispatch(upd)

    daemon.router.dispatch = _fail_four_times  # type: ignore[method-assign]
    upd = _msg_update(FAKE_OWNER_ID, uid=8100, mid=410, text="eventual success")
    for _ in range(4):
        transport.queue_response("getUpdates", {"ok": True, "result": [upd]})
        daemon.poll_once()
    assert store.dead_letter_count() == 0
    assert store.read_dispatch_attempts()["8100"]["count"] == 4

    # 5th attempt succeeds -> counter cleared, zero dead-letters, zero alerts.
    transport.clear()
    transport.queue_response("getUpdates", {"ok": True, "result": [upd]})
    daemon.poll_once()
    assert store.is_update_processed(8100) is True
    assert store.dead_letter_count() == 0
    assert "8100" not in store.read_dispatch_attempts()
    assert [r["text"] for r in store.read_jsonl(store.paths.inbox)] == ["eventual success"]
    assert not any(m == "sendMessage" and "8100" in str(p.get("text")) for m, p in transport.calls)

    # Stranger update that triggers an exception inside log_dropped is attempt-counted and
    # dead-lettered IDs-only (no stranger text, zero API calls) so offset never wedges.
    def _boom_drop(**_kw: Any) -> None:
        raise OSError("disk hiccup")

    store.log_dropped = _boom_drop  # type: ignore[method-assign]
    daemon.router.dispatch = orig_dispatch  # type: ignore[method-assign]
    stranger_upd = _msg_update(222222222, uid=8200, mid=420, text="stranger secret text")
    transport.clear()
    transport.queue_response("getUpdates", {"ok": True, "result": [stranger_upd]})
    daemon.poll_once()
    assert store.read_dispatch_attempts()["8200"]["count"] == 1
    assert "stranger secret text" not in store.paths.dispatch_attempts.read_text(encoding="utf-8")
    assert store.dead_letter_count() == 0
    for _ in range(4):
        transport.queue_response("getUpdates", {"ok": True, "result": [stranger_upd]})
        daemon.poll_once()
    assert store.dead_letter_count() == 1
    assert store.is_update_processed(8200) is True
    assert "8200" not in store.read_dispatch_attempts()
    dlq_raw = store.paths.dead_letter.read_text(encoding="utf-8")
    assert "stranger secret text" not in dlq_raw
    assert store.read_offset() == 8201
    assert not any(m == "sendMessage" for m, _ in transport.calls)


def test_over_100_updates_behind_poison_update_all_process(tmp_path: Path) -> None:
    """Once poison update dead-letters, >100 queued normal updates all process without loss."""
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state_100",
        sync_bg=True,
    )
    store = StateStore(cfg)
    store.update_settings({"max_dispatch_attempts": 2})
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)
    orig_dispatch = daemon.router.dispatch

    def _poison_9000(upd: Any) -> Any:
        if upd.get("update_id") == 9000:
            raise ValueError("bad payload")
        return orig_dispatch(upd)

    daemon.router.dispatch = _poison_9000  # type: ignore[method-assign]
    all_updates = [_msg_update(FAKE_OWNER_ID, uid=9000, mid=500, text="poison")] + [
        _msg_update(FAKE_OWNER_ID, uid=9001 + i, mid=501 + i, text=f"ok-{i}") for i in range(120)
    ]

    def _telegram_get_updates(batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
        off = store.read_offset()
        return [u for u in batch if int(u["update_id"]) >= off][:100]

    # Poll 1: 9000 fails (1/2), 9001..9099 process; offset held at 0.
    transport.queue_response(
        "getUpdates", {"ok": True, "result": _telegram_get_updates(all_updates)}
    )
    daemon.poll_once()
    assert store.read_offset() == 0
    assert store.dead_letter_count() == 0

    # Poll 2: 9000 fails (2/2) -> dead-lettered; offset jumps past 9001..9099 to 9100!
    transport.queue_response(
        "getUpdates", {"ok": True, "result": _telegram_get_updates(all_updates)}
    )
    daemon.poll_once()
    assert store.dead_letter_count() == 1
    assert store.read_offset() == 9100

    # Poll 3: remaining 21 updates (9100..9120) are now visible and all process!
    transport.queue_response(
        "getUpdates", {"ok": True, "result": _telegram_get_updates(all_updates)}
    )
    daemon.poll_once()
    assert store.read_offset() == 9121
    inbox_texts = [r["text"] for r in store.read_jsonl(store.paths.inbox)]
    assert len(inbox_texts) == 120
    assert inbox_texts == [f"ok-{i}" for i in range(120)]


def test_dlq_state_schema_corruption_and_future_schema(tmp_path: Path) -> None:
    """dispatch_attempts.json and dead_letter.json follow v1 corruption and future-schema rules."""
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state_schema",
    )
    store = StateStore(cfg)
    store.ensure_dir()

    # Corrupt JSON quarantines cleanly instead of crashing.
    store.paths.dispatch_attempts.write_text("{bad", encoding="utf-8")
    assert store.read_dispatch_attempts() == {}
    assert any("dispatch_attempts.json.corrupt." in n for n in store.list_quarantined_files())

    store.paths.dead_letter.write_text("{bad", encoding="utf-8")
    assert store.dead_letter_count() == 0
    assert any("dead_letter.json.corrupt." in n for n in store.list_quarantined_files())

    # Future schema refuses loudly without quarantining.
    store.paths.dead_letter.write_text(
        json.dumps({"_schema_version": 999, "data": {}}), encoding="utf-8"
    )
    with pytest.raises(FutureSchemaError):
        store.dead_letter_count()
