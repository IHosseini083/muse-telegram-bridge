"""Phase 4B regression tests: retention, floods/poison, retries, locking, reminders, streaming."""

from __future__ import annotations

import gzip
import io
import json
import logging
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.reminders import ReminderService
from telegram_bridge.errors import FutureSchemaError, StateError
from telegram_bridge.state import locking as state_locking
from telegram_bridge.state.locking import evict_thread_lock, file_lock
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.client import (
    IDEMPOTENT_METHODS,
    CircuitBreaker,
    TelegramClient,
    _HTTPSConnectionPool,
)
from tests.conftest import FAKE_BOT_ID, FAKE_BOT_USERNAME, FAKE_OWNER_ID, BridgeEnv


class _FakeCreds:
    def get_surrogate(self, _credential_id: str) -> str:
        return "123456:FAKE_SURROGATE"

    def read_json_response(self, response: Any) -> dict[str, Any]:
        raw = response.read() if hasattr(response, "read") else b"{}"
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else {"ok": False}


def _owner_msg(owner_id: int, uid: int, mid: int, text: str) -> dict[str, Any]:
    return {
        "update_id": uid,
        "message": {
            "message_id": mid,
            "from": {"id": owner_id},
            "chat": {"id": owner_id, "type": "private"},
            "text": text,
        },
    }


def _stranger_msg(sender_id: int, uid: int, mid: int, text: str) -> dict[str, Any]:
    return {
        "update_id": uid,
        "message": {
            "message_id": mid,
            "from": {"id": sender_id},
            "chat": {"id": sender_id, "type": "private"},
            "text": text,
        },
    }


# ---------- Item 10: retention, DLQ pruning/stripping, backups & /privacy ----------


def test_item10_age_trim_gz_cap_dlq_prune_and_strip(bridge_env: BridgeEnv) -> None:
    store = bridge_env.store
    store.ensure_dir()
    now = 1_750_000_000.0
    hist = store.paths.history
    old_lines = [json.dumps({"ts": now - 100 * 86400, "text": f"old-{i}"}) for i in range(40)]
    new_lines = [json.dumps({"ts": now - 86400, "text": f"new-{i}"}) for i in range(5)]
    hist.write_text("\n".join(old_lines + new_lines) + "\n", encoding="utf-8")

    # Age-trim removes expired lines and enforces strict .old.gz byte cap.
    removed = store.rotate_jsonl(
        hist,
        cap=50,
        gzip_archive=True,
        max_age_s=30 * 86400,
        gz_max_bytes=200,
        now=now,
    )
    assert removed == 40
    kept = [json.loads(ln)["text"] for ln in hist.read_text(encoding="utf-8").splitlines()]
    assert kept == [f"new-{i}" for i in range(5)]
    gz_path = Path(f"{hist}.old.gz")
    assert gz_path.exists()
    assert gz_path.stat().st_size <= 200
    # Valid gzip archive containing only the newest tail.
    tail_rows = gzip.decompress(gz_path.read_bytes()).decode("utf-8").splitlines()
    assert tail_rows and all("old-" in r for r in tail_rows)

    # DLQ replay strips `update` payload on ok=True.
    store.record_dead_letter(
        501,
        {"update_id": 501, "message": {"text": "secret-payload"}},
        attempts=3,
        error_class="unknown",
        error="boom",
        now=now,
    )
    status, claimed = store.claim_dead_letter_replay(501, now=now)
    assert status == "claimed" and claimed is not None
    store.finish_dead_letter_replay(501, ok=True, now=now + 1)
    dlq_entry = store.read_dict(store.paths.dead_letter)["501"]
    assert dlq_entry["replayed"] is True
    assert dlq_entry["payload_stripped"] is True
    assert "update" not in dlq_entry

    # record_dead_letter enforces dead_letter_max_items cap (drops replayed/oldest first).
    capped_cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="UTC",
        state_dir=store.paths.state_dir / "dlq_cap",
    )
    # Use a tiny limit via dataclass replacement.
    from dataclasses import replace

    capped_cfg = replace(capped_cfg, limits=replace(capped_cfg.limits, dead_letter_max_items=3))
    cap_store = StateStore(capped_cfg)
    for i in range(5):
        cap_store.record_dead_letter(
            100 + i,
            {"update_id": 100 + i},
            attempts=2,
            error_class="unknown",
            error="err",
            now=now + i,
        )
    assert len(cap_store.read_dict(cap_store.paths.dead_letter)) == 3
    assert set(cap_store.read_dict(cap_store.paths.dead_letter)) == {"102", "103", "104"}

    # rotate_all prunes dead_letter.json by age and triggers backup pruning in health_tick.
    cap_store.rotate_all(now=now + 40 * 86400)
    assert cap_store.read_dict(cap_store.paths.dead_letter) == {}

    pruned_calls = 0

    def _fake_prune() -> int:
        nonlocal pruned_calls
        pruned_calls += 1
        return 1

    bridge_env.daemon.updater.prune_old_backups = _fake_prune  # type: ignore[method-assign]
    bridge_env.daemon._last_rotate_ts = 0.0
    bridge_env.daemon.health_tick(now=now)
    assert pruned_calls == 1


def test_item10_privacy_command_fence_cycle_and_purge(bridge_env: BridgeEnv) -> None:
    store = bridge_env.store
    owner = bridge_env.config.owner_id
    router = bridge_env.daemon.router
    now = 1_750_000_000.0

    # Populate both purgeable classes and protected operational state.
    store.append_jsonl_locked(store.paths.history, [{"ts": now, "text": "hello"}])
    store.append_jsonl_locked(store.paths.inbox_archive, [{"ts": now, "text": "arch"}])
    store.log_dropped(901, "not_owner", 999999, 999999)
    store.record_dead_letter(902, {"update_id": 902}, attempts=5, error_class="x", error="e")
    store.write_offset(777)
    store.update_settings({"timezone": "UTC"})
    bridge_env.daemon.reminders.add(now + 3600, "keep me")
    store.update_list(store.paths.saved, lambda _cur: [{"text": "saved item"}])

    # Blocked in group chat.
    bridge_env.daemon.language.set_mode("en")
    bridge_env.transport.clear()
    group_cmd = f"/privacy@{bridge_env.config.bot_username}"
    out = router.dispatch(
        {
            "update_id": 1,
            "message": {
                "message_id": 10,
                "from": {"id": owner},
                "chat": {"id": -100777, "type": "supergroup", "title": "Team"},
                "text": group_cmd,
                "entities": [{"type": "bot_command", "offset": 0, "length": len(group_cmd)}],
            },
        }
    )
    assert out == []
    assert "private chat" in bridge_env.transport.calls[-1][1]["text"].lower()

    # Renders cleanly in EN and FA inside owner private chat.
    for lang_mode, expected_snippet in (("en", "Privacy"), ("fa", "حریم خصوصی")):
        bridge_env.daemon.language.set_mode(lang_mode)
        bridge_env.transport.clear()
        router.dispatch(_owner_msg(owner, 2, 11, "/privacy"))
        sent = [p["text"] for m, p in bridge_env.transport.calls if m == "sendMessage"]
        assert sent and expected_snippet in sent[-1]

    # Cycle retention profile via priv:cycle.
    before_ret = store.get_settings()["history_retention_days"]
    bridge_env.daemon.callbacks.handle(
        {
            "id": "cb1",
            "from": {"id": owner},
            "message": {"chat": {"id": owner, "type": "private"}, "message_id": 50},
            "data": "priv:cycle",
        }
    )
    after_ret = store.get_settings()["history_retention_days"]
    assert after_ret != before_ret

    # Confirm-gated purge: ask does not delete, confirm deletes only selected/all classes.
    bridge_env.daemon.callbacks.handle(
        {
            "id": "cb2",
            "from": {"id": owner},
            "message": {"chat": {"id": owner, "type": "private"}, "message_id": 50},
            "data": "priv:ask:all",
        }
    )
    assert store.paths.history.read_text(encoding="utf-8").strip() != ""
    bridge_env.daemon.callbacks.handle(
        {
            "id": "cb3",
            "from": {"id": owner},
            "message": {"chat": {"id": owner, "type": "private"}, "message_id": 50},
            "data": "priv:confirm:all",
        }
    )
    assert store.paths.history.read_text(encoding="utf-8") == ""
    assert store.paths.inbox_archive.read_text(encoding="utf-8") == ""
    assert store.paths.dropped.read_text(encoding="utf-8") == ""
    assert store.read_dict(store.paths.dead_letter) == {}
    # Protected state untouched.
    assert store.read_offset() == 777
    assert store.get_settings()["timezone"] == "UTC"
    assert len(bridge_env.daemon.reminders.list_pending()) == 1
    assert store.read_list(store.paths.saved) == [{"text": "saved item"}]


# ---------- Item 11: drop flood coalescing & explicit poll limit ----------


def test_item11_drop_coalescing_and_explicit_poll_limit(
    bridge_env: BridgeEnv, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = bridge_env.store
    router = bridge_env.daemon.router
    fsync_flags: list[bool] = []
    orig_append = store.append_jsonl_locked

    def _spy_append(path: Path, records: Any, lock_path: Any = None, *, fsync: bool = True) -> None:
        if path == store.paths.dropped:
            fsync_flags.append(fsync)
        orig_append(path, records, lock_path=lock_path, fsync=fsync)

    monkeypatch.setattr(store, "append_jsonl_locked", _spy_append)
    caplog.set_level(logging.INFO)
    for i in range(10):
        router.dispatch(_stranger_msg(888888, 100 + i, 200 + i, "spam secret body"))
    # First drop written immediately with fsync=False; repeats suppressed in memory.
    assert fsync_flags == [False]
    assert router.flush_drop_summaries(force=True) == 1
    assert fsync_flags == [False, False]
    rows = store.read_jsonl(store.paths.dropped)
    assert len(rows) == 2
    assert rows[1]["suppressed_count"] == 9
    assert "spam secret body" not in store.paths.dropped.read_text(encoding="utf-8")
    assert any("update_dropped_summary" in rec.message for rec in caplog.records)

    # poll_once sends explicit limit and increments poll_batches_capped when full.
    bridge_env.transport.clear()
    full_batch = [_stranger_msg(777777, 1000 + i, i, "flood") for i in range(100)]
    bridge_env.transport.queue_response("getUpdates", {"ok": True, "result": full_batch})
    bridge_env.daemon.poll_once()
    get_updates_calls = [p for m, p in bridge_env.transport.calls if m == "getUpdates"]
    assert get_updates_calls[-1]["limit"] == bridge_env.config.limits.poll_batch_limit
    snap = bridge_env.daemon.metrics.snapshot()
    assert snap["counters"].get("poll_batches_capped") == 1


# ---------- Item 12: breaker & retry semantics ----------


def test_item12_breaker_getupdates_and_retry_semantics(
    bridge_env: BridgeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = bridge_env.store
    owner = bridge_env.config.owner_id
    breaker = CircuitBreaker(failure_threshold=1, cooldown_s=60.0, mono_fn=lambda: 100.0)
    breaker.record_failure()
    assert breaker.state() == "open"

    daemon_client = TelegramClient(
        bridge_env.config, store, _FakeCreds(), breaker=breaker, sleep_fn=lambda _s: None
    )
    monkeypatch.setattr(daemon_client, "_execute_json_request", lambda *_a, **_k: {"ok": True})
    assert daemon_client.call("getUpdates", {"offset": 0})["ok"] is True
    # getUpdates success must NOT close an open breaker!
    assert breaker.state() == "open"

    # 429 retry_after retries in daemon mode too (and skips sendMessageDraft).
    calls = 0

    def _429_once(*_a: Any, **_k: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"ok": False, "error_code": 429, "parameters": {"retry_after": 0.01}}
        return {"ok": True}

    daemon_no_brk = TelegramClient(bridge_env.config, store, _FakeCreds(), sleep_fn=lambda _s: None)
    monkeypatch.setattr(daemon_no_brk, "_execute_json_request", _429_once)
    assert daemon_no_brk.call("sendMessage", {"chat_id": owner, "text": "hi"})["ok"] is True
    assert calls == 2

    draft_calls = 0

    def _429_draft(*_a: Any, **_k: Any) -> dict[str, Any]:
        nonlocal draft_calls
        draft_calls += 1
        return {"ok": False, "error_code": 429, "parameters": {"retry_after": 0.01}}

    monkeypatch.setattr(daemon_no_brk, "_execute_json_request", _429_draft)
    daemon_no_brk.call("sendMessageDraft", {"chat_id": owner, "draft_id": 1, "text": "x"})
    assert draft_calls == 1

    # Non-idempotent sends do NOT retry on 5xx/timeout even in CLI mode; idempotent methods DO.
    from dataclasses import replace

    cli_cfg = replace(bridge_env.config, cli_mode=True)
    cli_client = TelegramClient(cli_cfg, store, _FakeCreds(), sleep_fn=lambda _s: None)
    send_5xx_calls = 0

    def _502(*_a: Any, **_k: Any) -> dict[str, Any]:
        nonlocal send_5xx_calls
        send_5xx_calls += 1
        return {"ok": False, "error_code": 502, "description": "Bad Gateway"}

    monkeypatch.setattr(cli_client, "_execute_json_request", _502)
    cli_client.call("sendMessage", {"chat_id": owner, "text": "once only"})
    assert send_5xx_calls == 1

    assert "getMe" in IDEMPOTENT_METHODS
    assert "sendMessage" not in IDEMPOTENT_METHODS
    idem_calls = 0

    def _502_then_ok(*_a: Any, **_k: Any) -> dict[str, Any]:
        nonlocal idem_calls
        idem_calls += 1
        if idem_calls == 1:
            return {"ok": False, "error_code": 502, "description": "Bad Gateway"}
        return {"ok": True, "result": {}}

    monkeypatch.setattr(cli_client, "_execute_json_request", _502_then_ok)
    assert cli_client.call("getMe", {})["ok"] is True
    assert idem_calls == 2


# ---------- Item 13: locking, OSError no-quarantine, offset fail-closed, exit 78 ----------


def test_item13_locking_reentrant_timeout_and_state_edges(
    bridge_env: BridgeEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = bridge_env.store
    lock_file = tmp_path / "reentrant.lock"
    # Same-thread nested acquisition must not deadlock.
    with file_lock(lock_file, timeout=1.0), file_lock(lock_file, timeout=1.0):
        pass

    # Cross-process flock contention must time out with PID/TID diagnostics.
    holder = subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-c",
            (
                "import fcntl, sys, time; "
                "f = open(sys.argv[1], 'a+'); "
                "fcntl.flock(f.fileno(), fcntl.LOCK_EX); "
                "print('ready', flush=True); "
                "time.sleep(2.0)"
            ),
            str(lock_file),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "ready"
        with (
            pytest.raises(TimeoutError, match=r"pid=\d+.*tid=\d+"),
            file_lock(lock_file, timeout=0.08),
        ):
            pass
    finally:
        holder.terminate()
        holder.wait(timeout=5)

    # _read_json_unlocked does NOT quarantine on OSError, only on decode corruption.
    settings_path = store.paths.settings
    store.update_settings({"timezone": "UTC"})
    orig_read_text = Path.read_text

    def _boom_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == settings_path:
            raise OSError("transient EIO")
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", _boom_read)
    data, _prev, cacheable = store._read_json_unlocked(settings_path, dict)
    assert data == {} and cacheable is False
    assert settings_path.exists()
    assert store.list_quarantined_files() == []
    monkeypatch.setattr(Path, "read_text", orig_read_text)

    # Corrupt JSON still quarantines.
    bad_json = store.paths.state_dir / "bad_test.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    store._read_json_unlocked(bad_json, dict)
    assert any(n.startswith("bad_test.json.corrupt.") for n in store.list_quarantined_files())

    # read_offset returns 0 only when missing; corrupt/negative raises StateError.
    assert store.read_offset() == 0
    store.paths.offset.write_text("corrupt", encoding="utf-8")
    with pytest.raises(StateError):
        store.read_offset()
    store.paths.offset.write_text("-5", encoding="utf-8")
    with pytest.raises(StateError):
        store.read_offset()

    # atomic_write_text invokes directory fsync when fsync=True.
    fsynced: list[Path] = []
    monkeypatch.setattr("telegram_bridge.state.store._fsync_dir", lambda p: fsynced.append(p))
    out_file = store.paths.state_dir / "dir_fsync.txt"
    store.atomic_write_text(out_file, "ok", fsync=True)
    assert fsynced == [out_file.parent]

    # bin/listener.py exits 78 on FutureSchemaError; ensure-listener.sh hardened.
    import listener as listener_facade

    class _RaiseFuture:
        def __init__(self, _cfg: Any) -> None:
            pass

        def run_forever(self) -> None:
            raise FutureSchemaError("schema v99")

    monkeypatch.setattr(listener_facade, "ListenerDaemon", _RaiseFuture)
    with pytest.raises(SystemExit) as exc_info:
        listener_facade.main()
    assert exc_info.value.code == 78

    sh_text = (Path(__file__).resolve().parents[1] / "bin" / "ensure-listener.sh").read_text(
        encoding="utf-8"
    )
    assert "flock -w 15" in sh_text
    assert "exec 9>&-" in sh_text
    assert "listener.pid" in sh_text
    assert "systemd-run" not in sh_text
    assert 'tmp_hb="$HB.tmp.$$"' not in sh_text


# ---------- Item 14: claim-before-send reminders, snooze safety, capped backoff ----------


def test_item14_reminder_claim_snooze_safe_and_backoff(
    bridge_env: BridgeEnv, caplog: pytest.LogCaptureFixture
) -> None:
    svc = ReminderService(bridge_env.config, bridge_env.store)
    now = 1_750_000_000.0
    rec = svc.add(now - 10, "pay rent")
    rid = rec["id"]

    # Concurrent tick while send_fn is in flight must not double-deliver;
    # concurrent snooze during send_fn must NOT be clobbered!
    entered = threading.Event()
    proceed = threading.Event()
    sends: list[str] = []

    def _slow_send(*_a: Any, **_k: Any) -> dict[str, Any]:
        sends.append("hit")
        entered.set()
        proceed.wait(timeout=2.0)
        return {"ok": True}

    t1 = threading.Thread(target=svc.tick, args=(now, _slow_send))
    t1.start()
    assert entered.wait(timeout=2.0)
    # Overlapping tick sees active lease and sends nothing.
    assert svc.tick(now + 1, lambda *_a, **_k: (sends.append("dup"), {"ok": True})[1]) == 0
    # Owner snoozes while send_fn is in flight.
    svc.apply_action("snz", rid, now=now + 2)
    proceed.set()
    t1.join(timeout=2.0)
    assert sends == ["hit"]
    after = bridge_env.store.read_dict(bridge_env.store.paths.reminders)[rid]
    assert after.get("delivered") is None
    assert after["ts"] == now + 2 + bridge_env.config.timing.reminder_snooze_s

    # Exponential backoff up to reminder_max_attempts, then failed=True, done=True.
    caplog.set_level(logging.WARNING)
    rec2 = svc.add(now - 5, "flaky")
    rid2 = rec2["id"]
    cur_now = now
    for expected_att in range(1, bridge_env.config.timing.reminder_max_attempts + 1):
        assert svc.tick(cur_now, lambda *_a, **_k: {"ok": False}) == 0
        row = bridge_env.store.read_dict(bridge_env.store.paths.reminders)[rid2]
        assert row["attempts"] == expected_att
        if expected_att < bridge_env.config.timing.reminder_max_attempts:
            expected_delay = min(
                bridge_env.config.timing.reminder_retry_s * (2 ** (expected_att - 1)),
                bridge_env.config.timing.reminder_retry_cap_s,
            )
            assert row["ts"] == cur_now + expected_delay
            cur_now = row["ts"]
        else:
            assert row["failed"] is True and row["done"] is True
    assert any("reminder_failed" in r.message for r in caplog.records)


# ---------- Item 15: lock/cache eviction & streaming multipart uploads ----------


def test_item15_lock_cache_eviction_and_streaming_uploads(
    bridge_env: BridgeEnv, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = bridge_env.store
    # Stale bubble lock cleanup evicts _THREAD_LOCKS entry.
    stale_lock = store.paths.state_dir / "bubble_123_999.lock"
    with file_lock(stale_lock):
        pass
    key = str(stale_lock.resolve())
    assert key in state_locking._THREAD_LOCKS
    old_ts = time.time() - 9999.0
    import os

    os.utime(stale_lock, (old_ts, old_ts))
    res = store.cleanup_stale_state_files(now=time.time())
    assert res["locks"] == 1
    assert key not in state_locking._THREAD_LOCKS
    assert evict_thread_lock(stale_lock) is False

    # ThinkingManager._status_cache prunes inactive task keys.
    th = bridge_env.daemon.thinking
    th._status_cache[(str(bridge_env.config.owner_id), f"{bridge_env.config.owner_id}:1")] = 42
    th.tick()
    assert th._status_cache == {}

    # Streaming upload_file and upload_album NEVER call Path.read_bytes() and send exact length.
    f1 = tmp_path / "big1.bin"
    f2 = tmp_path / "big2.bin"
    payload1 = b"A" * 70_000 + b"END1"
    payload2 = b"B" * 12_345 + b"END2"
    f1.write_bytes(payload1)
    f2.write_bytes(payload2)

    def _forbid_read_bytes(self: Path) -> bytes:
        raise AssertionError(f"read_bytes must not be called for {self}")

    monkeypatch.setattr(Path, "read_bytes", _forbid_read_bytes)

    sent_records: list[tuple[dict[str, str], bytes]] = []

    class _MockResp:
        status = 200
        reason = "OK"

        def getheaders(self) -> list[tuple[str, str]]:
            return [("Content-Type", "application/json")]

        def read(self) -> bytes:
            return b'{"ok": true, "result": {}}'

    class _MockConn:
        sock = None

        def __init__(self, *_a: Any, **_k: Any) -> None:
            self._headers: dict[str, str] = {}
            self._buf = io.BytesIO()

        def putrequest(self, _method: str, _target: str) -> None:
            self._headers = {}
            self._buf = io.BytesIO()

        def putheader(self, k: str, v: str) -> None:
            self._headers[k] = v

        def endheaders(self) -> None:
            pass

        def send(self, data: bytes) -> None:
            self._buf.write(data)

        def getresponse(self) -> _MockResp:
            sent_records.append((dict(self._headers), self._buf.getvalue()))
            return _MockResp()

        def close(self) -> None:
            pass

    pool = _HTTPSConnectionPool(connection_factory=_MockConn)  # type: ignore[arg-type]
    client = TelegramClient(bridge_env.config, store, _FakeCreds())
    client._pool = pool

    r1 = client.upload_file("sendDocument", bridge_env.config.owner_id, "document", f1)
    assert r1["ok"] is True
    r2 = client.upload_album(
        bridge_env.config.owner_id,
        [
            {"type": "document", "media": "attach://f0"},
            {"type": "document", "media": "attach://f1"},
        ],
        [f1, f2],
    )
    assert r2["ok"] is True
    assert len(sent_records) == 2
    hdr1, body1 = sent_records[0]
    assert int(hdr1["Content-Length"]) == len(body1)
    assert payload1 in body1
    hdr2, body2 = sent_records[1]
    assert int(hdr2["Content-Length"]) == len(body2)
    assert payload1 in body2 and payload2 in body2
