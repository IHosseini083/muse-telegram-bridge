"""Phase 2 regression and crash-point tests for single-path reliable delivery."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from telegram_bridge.config import BridgeConfig, BridgeTiming, TelegramLimits
from telegram_bridge.domain.router import AlbumCollector
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.errors import FutureSchemaError
from telegram_bridge.presentation.i18n import t
from telegram_bridge.state.locking import file_lock
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse
from tests.conftest import FAKE_BOT_ID, FAKE_BOT_USERNAME, FAKE_OWNER_ID, BridgeEnv, FakeTransport

REPO_ROOT = Path(__file__).resolve().parent.parent


def _msg_update(uid: int, mid: int, text: str, *, chat_id: int = FAKE_OWNER_ID) -> dict[str, Any]:
    return {
        "update_id": uid,
        "message": {
            "message_id": mid,
            "date": 1_700_000_000,
            "chat": {"id": chat_id, "type": "private"},
            "from": {"id": FAKE_OWNER_ID, "is_bot": False, "first_name": "Owner"},
            "text": text,
        },
    }


def _photo_item(mid: int, gid: str, *, pid: str, caption: str = "") -> dict[str, Any]:
    return {
        "type": None,
        "chat_id": FAKE_OWNER_ID,
        "message_id": mid,
        "media_group_id": gid,
        "photo_file_id": pid,
        "text": caption,
    }


def _make_voice_update(
    uid: int,
    mid: int,
    *,
    file_id: str = "voice_fid_1",
    file_size: int = 1024,
    duration: int = 10,
    caption: str = "",
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": mid,
        "date": 1_700_000_000,
        "chat": {"id": FAKE_OWNER_ID, "type": "private"},
        "from": {"id": FAKE_OWNER_ID, "is_bot": False, "first_name": "Owner"},
        "voice": {
            "file_id": file_id,
            "file_unique_id": f"uniq_{mid}",
            "duration": duration,
            "file_size": file_size,
            "mime_type": "audio/ogg",
        },
    }
    if caption:
        msg["caption"] = caption
    return {"update_id": uid, "message": msg}


def _make_cfg(
    tmp_path: Path,
    *,
    sync_bg: bool = True,
    limits: TelegramLimits | None = None,
    timing: BridgeTiming | None = None,
) -> BridgeConfig:
    return BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
        sync_bg=sync_bg,
        limits=limits or TelegramLimits(),
        timing=timing or BridgeTiming(),
    )


def _run_hook(
    tmp_path: Path, state_dir: Path
) -> tuple[subprocess.CompletedProcess[str], list[dict[str, Any]]]:
    events_log = tmp_path / "hook_events.jsonl"
    if events_log.exists():
        events_log.unlink()
    runtime = tmp_path / "mock_runtime.sh"
    runtime.write_text(
        f"""#!/usr/bin/env bash
HOOK_EVENTS="{events_log}"
silent() {{
  jq -nc --arg k silent --arg m "$1" '{{kind:$k,msg:$m}}' >> "$HOOK_EVENTS"
  exit 0
}}
log() {{
  local payload="${{2:-}}"
  [ -n "$payload" ] || payload='{{}}'
  jq -nc --arg k log --arg e "$1" --argjson d "$payload" \
    '{{kind:$k,event:$e,data:$d}}' >> "$HOOK_EVENTS"
}}
wake() {{
  jq -nc --arg k wake --arg m "$1" --argjson p "$2" \
    '{{kind:$k,msg:$m,payload:$p}}' >> "$HOOK_EVENTS"
  exit 0
}}
""",
        encoding="utf-8",
    )
    runtime.chmod(0o700)

    # Deliberately omit TG_OWNER_ID, TG_BOT_USERNAME, TG_TIMEZONE to prove minimal hook env works.
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "TG_STATE": str(state_dir),
        "TG_BIN_DIR": str(REPO_ROOT / "bin"),
        "TG_PYTHON": sys.executable,
        "HATCH_HOOK_RUNTIME": str(runtime),
        "HATCH_HOOK_DRY_RUN": "1",
    }
    bash_bin = shutil.which("bash") or "/bin/bash"
    proc = subprocess.run(  # noqa: S603
        [bash_bin, str(REPO_ROOT / "hooks" / "telegram-inbox.sh")],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    events: list[dict[str, Any]] = []
    if events_log.exists():
        events = [
            json.loads(line)
            for line in events_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
    return proc, events


# ---------------------------------------------------------------------------
# 1. FIFO overflow cap & localized owner drop alert
# ---------------------------------------------------------------------------


def test_fifo_overflow_incremental_and_cap_drop_alerts(tmp_path: Path) -> None:
    cfg = _make_cfg(
        tmp_path,
        limits=TelegramLimits(inbox_max_items=3, inbox_overflow_max_items=2),
    )
    store = StateStore(cfg)
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)

    # Incremental append 1: fill primary [0, 1, 2]
    r1 = store.append_inbox_detailed([{"id": i, "text": f"m{i}"} for i in range(3)])
    assert (r1.written, r1.spilled, r1.dropped) == (3, 0, 0)

    # Incremental append 2: spill [3, 4] into overflow (still FIFO!)
    r2 = store.append_inbox_detailed([{"id": i, "text": f"m{i}"} for i in range(3, 5)])
    assert (r2.written, r2.spilled, r2.dropped, r2.overflow_total) == (0, 2, 0, 2)

    # Incremental append 3: [5, 6] exceed total cap (3+2=5) -> drop newest [5, 6]
    r3 = store.append_inbox_detailed([{"id": i, "text": f"m{i}"} for i in range(5, 7)])
    assert (r3.written, r3.spilled, r3.dropped, r3.overflow_total) == (0, 0, 2, 2)

    # Primary and overflow preserve strict FIFO order [0, 1, 2] then [3, 4]
    _, batch1 = store.drain_inbox_locked()
    _, batch2 = store.drain_inbox_locked()
    assert [m["id"] for m in batch1] == [0, 1, 2]
    assert [m["id"] for m in batch2] == [3, 4]

    # Router sends both overflow and drop alerts with localized text (EN and FA)
    store.update_settings({"language": "en"})
    big_items = [{"chat_id": FAKE_OWNER_ID, "message_id": i, "text": f"x{i}"} for i in range(1, 9)]
    daemon.router.queue_items(big_items)  # type: ignore[arg-type]
    sent_texts_en = [
        str(body.get("text") or "") for method, body in transport.calls if method == "sendMessage"
    ]
    assert any("FIFO order" in txt for txt in sent_texts_en)
    assert any(
        t("inbox.overflow_dropped_alert", "en", dropped=3, cap=5) == txt for txt in sent_texts_en
    )

    # Reset alert cooldowns and verify FA alert matches catalog
    transport.clear()
    daemon.router._last_overflow_alert_ts = 0.0
    daemon.router._last_drop_alert_ts = 0.0
    store.update_settings({"language": "fa"})
    daemon.router.queue_items(
        [{"chat_id": FAKE_OWNER_ID, "message_id": 100 + i, "text": f"y{i}"} for i in range(4)]
    )  # type: ignore[arg-type]
    sent_texts_fa = [
        str(body.get("text") or "") for method, body in transport.calls if method == "sendMessage"
    ]
    assert any(
        t("inbox.overflow_dropped_alert", "fa", dropped=4, cap=5) == txt for txt in sent_texts_fa
    )


# ---------------------------------------------------------------------------
# 2. Crash window 1: dispatch -> queue (journal + idempotency_key dedupe)
# ---------------------------------------------------------------------------


def test_crash_dispatch_to_queue_journal_and_local_side_effect_once(bridge_env: BridgeEnv) -> None:
    daemon = bridge_env.daemon
    store = bridge_env.store

    local_calls = 0
    msg_dispatch_calls = 0
    orig_dispatch = daemon.router.dispatch

    def _spy_dispatch(upd: Mapping[str, Any]) -> Any:
        nonlocal local_calls, msg_dispatch_calls
        uid = upd.get("update_id")
        if uid == 101:
            local_calls += 1
        elif uid == 102:
            msg_dispatch_calls += 1
        return orig_dispatch(upd)

    daemon.router.dispatch = _spy_dispatch  # type: ignore[method-assign]

    upd_local = _msg_update(101, 1, "/status")
    upd_msg = _msg_update(102, 2, "hello after queue crash")

    orig_queue = daemon.router.queue_items
    fail_once = [True]

    def _flaky_queue(items: list[Any]) -> None:
        if fail_once[0]:
            fail_once[0] = False
            raise RuntimeError("disk full during queue_items")
        orig_queue(items)

    daemon.router.queue_items = _flaky_queue  # type: ignore[method-assign]

    bridge_env.transport.queue_response("getUpdates", {"ok": True, "result": [upd_local, upd_msg]})
    _, delay1 = daemon.poll_once()
    assert delay1 is None
    assert local_calls == 1
    assert msg_dispatch_calls == 1
    # Local command is already marked processed; queued message is persisted in dispatch_journal
    assert store.is_update_processed(101) is True
    assert store.is_update_processed(102) is False
    assert store.get_dispatch_journal_entry(102) is not None

    # Redelivery of both updates: local command does NOT re-execute, msg recovers from journal!
    bridge_env.transport.queue_response("getUpdates", {"ok": True, "result": [upd_local, upd_msg]})
    _, delay2 = daemon.poll_once()
    assert delay2 == 0.0
    assert local_calls == 1
    assert msg_dispatch_calls == 1
    assert store.is_update_processed(102) is True
    assert store.get_dispatch_journal_entry(102) is None

    status, drained = store.drain_inbox_locked()
    assert status == "drained"
    assert [m["text"] for m in drained] == ["hello after queue crash"]


def test_crash_after_append_before_mark_processed_dedupes_on_idempotency_key(
    bridge_env: BridgeEnv,
) -> None:
    store = bridge_env.store
    item = {
        "chat_id": FAKE_OWNER_ID,
        "message_id": 50,
        "update_id": 505,
        "idempotency_key": "upd:505",
        "text": "only once",
    }
    bridge_env.daemon.router.queue_items([item])  # type: ignore[list-item]
    # Simulate crash before mark_update_processed -> redelivered item hits append & drain dedupe
    res_dup = store.append_inbox_detailed([item])
    assert (res_dup.written, res_dup.spilled, res_dup.deduped) == (0, 0, 1)

    status1, msgs1 = store.drain_inbox_locked()
    assert status1 == "drained"
    assert len(msgs1) == 1
    assert msgs1[0]["text"] == "only once"

    # Even after drain, re-appending the same idempotency_key is ignored via inbox_drained.json
    res_after = store.append_inbox_detailed([item])
    assert (res_after.written, res_after.spilled, res_after.deduped) == (0, 0, 1)
    assert store.drain_inbox_locked() == ("empty", [])


# ---------------------------------------------------------------------------
# 3. Crash window 2: archive -> unlink, FIFO orphan recovery, per-line quarantine
# ---------------------------------------------------------------------------


def test_crash_archive_to_unlink_and_fifo_orphan_and_partial_corrupt(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    store = StateStore(cfg)

    store.append_inbox_detailed(
        [
            {"id": 1, "idempotency_key": "k:1", "text": "first"},
            {"id": 2, "idempotency_key": "k:2", "text": "second"},
        ]
    )

    orig_unlink = store._unlink_staged_batch
    crashed_work: list[Path] = []

    def _crash_on_unlink(work: Path) -> None:
        crashed_work.append(work)
        raise RuntimeError("simulated kill between archive+ack and unlink")

    store._unlink_staged_batch = _crash_on_unlink  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="simulated kill"):
        store.drain_inbox_locked()
    store._unlink_staged_batch = orig_unlink  # type: ignore[method-assign]
    assert crashed_work and crashed_work[0].exists()

    # New message arrives after the crash
    store.append_inbox_detailed([{"id": 3, "idempotency_key": "k:3", "text": "third"}])
    # Next drain sees already-acked orphan, unlinks it (0 duplicates), delivers only #3
    status, drained = store.drain_inbox_locked()
    assert status == "drained"
    assert [m["id"] for m in drained] == [3]
    assert not crashed_work[0].exists()

    # Unacked orphan (crash before archive) MUST prepend strictly FIFO ahead of newer inbox items
    unacked = store.paths.state_dir / "inbox.processing.unacked_999"
    unacked.write_text(
        json.dumps({"id": 10, "idempotency_key": "k:10", "text": "older-orphan"}) + "\n",
        encoding="utf-8",
    )
    store.append_inbox_detailed([{"id": 11, "idempotency_key": "k:11", "text": "newer"}])
    status2, drained2 = store.drain_inbox_locked()
    assert status2 == "drained"
    assert [m["id"] for m in drained2] == [10, 11]
    assert not unacked.exists()

    # Mixed batch with corrupt line quarantines ONLY the bad line and delivers valid messages
    store.paths.inbox.write_text(
        "\n".join(
            [
                json.dumps({"id": 20, "idempotency_key": "k:20", "text": "good1"}),
                "{truncated-json",
                json.dumps({"id": 21, "idempotency_key": "k:21", "text": "good2"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    status3, drained3 = store.drain_inbox_locked()
    assert status3 == "drained"
    assert [m["id"] for m in drained3] == [20, 21]
    corrupt_files = list(store.paths.state_dir.glob("inbox.corrupt.*"))
    assert len(corrupt_files) == 1
    assert corrupt_files[0].read_text(encoding="utf-8").strip() == "{truncated-json"


# ---------------------------------------------------------------------------
# 4. Crash window 3: send -> mark-delivered (in_flight claim + text_hash)
# ---------------------------------------------------------------------------


def test_crash_send_to_mark_delivered_blocks_duplicate_and_concurrent_send(
    bridge_env: BridgeEnv,
) -> None:
    gw = bridge_env.gateway
    store = bridge_env.store
    owner = bridge_env.config.owner_id

    orig_record = store.record_sent_idempotency

    def _crash_after_send(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("crash between sendMessage ok and record_sent_idempotency")

    store.record_sent_idempotency = _crash_after_send  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="crash between sendMessage"):
        gw.send_text(owner, "hello once", no_thinking=True, idempotency_key="send:once")
    store.record_sent_idempotency = orig_record  # type: ignore[method-assign]

    # Immediate retry refuses duplicate send (0 API calls) because in_flight lease is held
    bridge_env.transport.clear()
    retry_res = gw.send_text(owner, "hello once", no_thinking=True, idempotency_key="send:once")
    assert retry_res["ok"] is False
    assert retry_res.get("deduplicated") is True
    assert retry_res.get("in_flight") is True
    assert bridge_env.transport.calls == []

    # Concurrent threads with same idempotency_key send strictly once
    entered = threading.Event()
    release = threading.Event()
    orig_call = bridge_env.transport.call

    def _slow_call(method: str, payload: Mapping[str, Any] | None = None, **kw: Any) -> ApiResponse:
        if method == "sendMessage":
            entered.set()
            release.wait(timeout=2.0)
        return orig_call(method, payload, **kw)

    bridge_env.transport.call = _slow_call  # type: ignore[method-assign]
    results: list[ApiResponse] = []
    t1 = threading.Thread(
        target=lambda: results.append(
            gw.send_text(owner, "race text", no_thinking=True, idempotency_key="send:race")
        )
    )
    t1.start()
    assert entered.wait(timeout=2.0)
    res_dup = gw.send_text(owner, "race text", no_thinking=True, idempotency_key="send:race")
    release.set()
    t1.join(timeout=2.0)
    bridge_env.transport.call = orig_call  # type: ignore[method-assign]

    assert res_dup.get("in_flight") is True
    assert sum(1 for m, _ in bridge_env.transport.calls if m == "sendMessage") == 1
    assert len(results) == 1 and results[0]["ok"] is True

    # text_hash mismatch refuses to skip chunk 0 from a different message
    long_a = ("متن آزمایشی اول برای بررسی هش متن. " * 200).strip()
    long_b = ("متن آزمایشی دوم کاملاً متفاوت برای تست هش. " * 200).strip()
    bridge_env.transport.clear()
    bridge_env.transport.queue_response("sendMessage", {"ok": True, "result": {"message_id": 701}})
    bridge_env.transport.queue_response(
        "sendMessage", {"ok": False, "error_code": 500, "description": "boom"}
    )
    r_fail = gw.send_text(
        owner, long_a, long_mode="split", no_thinking=True, idempotency_key="send:hash"
    )
    assert r_fail["ok"] is False
    # Retry with DIFFERENT text -> must NOT skip chunk 0 (sends all chunks of long_b)
    bridge_env.transport.clear()
    r_diff = gw.send_text(
        owner, long_b, long_mode="split", no_thinking=True, idempotency_key="send:hash"
    )
    assert r_diff["ok"] is True
    sent_texts = [
        str(b.get("text") or "") for m, b in bridge_env.transport.calls if m == "sendMessage"
    ]
    assert sent_texts[0].startswith("متن آزمایشی دوم")


# ---------------------------------------------------------------------------
# 5. Crash window 4: claim -> finish DLQ replay lease & dedupe
# ---------------------------------------------------------------------------


def test_dlq_claim_lease_reclaim_and_crash_replay_dedupes(bridge_env: BridgeEnv) -> None:
    store = bridge_env.store
    daemon = bridge_env.daemon
    upd = _msg_update(8801, 401, "dlq payload")
    store.record_dead_letter(8801, upd, attempts=5, error_class="unknown", error="boom")

    # 1. Legacy stuck claim without replaying_since is reclaimed automatically
    store.update_dict(
        store.paths.dead_letter,
        lambda cur: {**cur, "8801": {**cur["8801"], "replaying": True}},
    )
    assert store.reclaim_stale_dead_letter_claims() == 1

    # 2. Dead PID claim is reclaimed automatically
    store.update_dict(
        store.paths.dead_letter,
        lambda cur: {
            **cur,
            "8801": {
                **cur["8801"],
                "replaying": True,
                "replaying_since": time.time(),
                "replaying_pid": 999999,
            },
        },
    )
    st_dead, _ = store.claim_dead_letter_replay(8801)
    assert st_dead == "claimed"

    # 3. Expired lease claim is reclaimed automatically
    old_ts = time.time() - 500.0
    store.update_dict(
        store.paths.dead_letter,
        lambda cur: {
            **cur,
            "8801": {
                **cur["8801"],
                "replaying": True,
                "replaying_since": old_ts,
                "replaying_pid": os.getpid(),
            },
        },
    )
    st_exp, _ = store.claim_dead_letter_replay(8801, lease_s=120.0)
    assert st_exp == "claimed"

    # Reset replaying=False, inject crash after queue_items before finish_dead_letter_replay
    store.finish_dead_letter_replay(8801, ok=False, error_class="reset", error="retry")
    orig_finish = store.finish_dead_letter_replay

    def _crash_finish(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("crash before finish_dead_letter_replay")

    store.finish_dead_letter_replay = _crash_finish  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="crash before finish"):
        daemon.replay_dead_letter(8801)
    store.finish_dead_letter_replay = orig_finish  # type: ignore[method-assign]

    # Simulate lease expiry and replay again -> idempotency_key guarantees zero duplicate delivery!
    store.update_dict(
        store.paths.dead_letter,
        lambda cur: {
            **cur,
            "8801": {**cur["8801"], "replaying_since": time.time() - 500.0},
        },
    )
    res2 = daemon.replay_dead_letter(8801)
    assert res2["ok"] is True
    status, drained = store.drain_inbox_locked()
    assert status == "drained"
    assert len(drained) == 1
    assert drained[0]["text"] == "dlq payload"


# ---------------------------------------------------------------------------
# 6. Crash window 5: album flush -> queue, sliding window, dedupe, size cap
# ---------------------------------------------------------------------------


def test_album_collector_two_phase_sliding_dedupe_and_cap(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path)
    store = StateStore(cfg)
    collector = AlbumCollector(buffer_seconds=1.2, store=store, max_items=10, max_wait_s=5.0)

    # Sliding window keeps slow parts (0.8s apart) together until max_wait_s or quiet gap
    assert collector.collect([_photo_item(1, "g1", pid="p1", caption="alb")], now=10.0) == []  # type: ignore[list-item]
    assert collector.collect([_photo_item(2, "g1", pid="p2")], now=10.8) == []  # type: ignore[list-item]
    # Duplicate message_id inside group is deduplicated
    assert collector.collect([_photo_item(2, "g1", pid="p2")], now=11.0) == []  # type: ignore[list-item]
    assert collector.collect([_photo_item(3, "g1", pid="p3")], now=11.6) == []  # type: ignore[list-item]
    # 1.1s after last item (11.6 -> 12.7) -> still buffered
    assert collector.collect([], now=12.7) == []
    # 1.3s after last item (11.6 -> 12.9) -> flushed as ONE album with 3 unique photos
    out = collector.collect([], now=12.9)
    assert len(out) == 1
    assert out[0]["photos"] == ["p1", "p2", "p3"]
    assert out[0]["text"] == "alb"

    # Failing flush_all(queue_fn=...) preserves albums_pending.json intact!
    collector.collect([_photo_item(10, "g2", pid="q1", caption="save me")], now=20.0)  # type: ignore[list-item]

    def _boom_queue(_items: list[Any]) -> None:
        raise RuntimeError("queue unavailable")

    with pytest.raises(RuntimeError, match="queue unavailable"):
        collector.flush_all(queue_fn=_boom_queue)
    assert collector.has_pending is True
    reloaded = AlbumCollector(buffer_seconds=1.2, store=store, max_items=10, max_wait_s=5.0)
    recovered = reloaded.flush_all()
    assert len(recovered) == 1
    assert recovered[0]["photos"] == ["q1"]
    assert recovered[0]["text"] == "save me"

    # Group size cap (10): 12 photos split cleanly into [10, 2] with zero loss
    items_12 = [_photo_item(100 + i, "g3", pid=f"c{i}") for i in range(12)]
    out_now = reloaded.collect(items_12, now=30.0)  # type: ignore[arg-type]
    assert len(out_now) == 1
    assert len(out_now[0]["photos"]) == 10
    tail = reloaded.collect([], now=32.0)
    assert len(tail) == 1
    assert len(tail[0]["photos"]) == 2
    assert out_now[0]["photos"] + tail[0]["photos"] == [f"c{i}" for i in range(12)]


def test_process_updates_preserves_album_on_queue_failure(bridge_env: BridgeEnv) -> None:
    daemon = bridge_env.daemon
    store = bridge_env.store
    # Seed a ready buffered album on disk so _process_updates triggers a flush immediately.
    daemon.albums.collect_pending(
        [_photo_item(201, "g_proc", pid="pf1", caption="survive queue failure")],  # type: ignore[list-item]
        now=time.time() - 5.0,
    )
    assert "g_proc" in store.load_pending_albums()

    orig_queue = daemon.router.queue_items
    fail_once = [True]

    def _flaky_queue(items: list[Any]) -> None:
        if fail_once[0]:
            fail_once[0] = False
            raise RuntimeError("transient queue failure during album flush")
        orig_queue(items)

    daemon.router.queue_items = _flaky_queue  # type: ignore[method-assign]

    _notice, delay, _retry = daemon._process_updates([])
    assert delay is None
    # Two-phase commit MUST preserve albums_pending.json intact after queue_items raises.
    assert "g_proc" in store.load_pending_albums()
    assert daemon.albums.has_pending is True

    # Retry succeeds and commits the album with zero loss.
    _notice2, delay2, _retry2 = daemon._process_updates([])
    assert delay2 == 0.0
    assert "g_proc" not in store.load_pending_albums()
    status, drained = store.drain_inbox_locked()
    assert status == "drained"
    assert len(drained) == 1
    assert drained[0]["photos"] == ["pf1"]
    assert drained[0]["text"] == "survive queue failure"


# ---------------------------------------------------------------------------
# 7. Shell-hook parity tests (real bash hooks/telegram-inbox.sh + bin/tg.py)
# ---------------------------------------------------------------------------


def test_shell_hook_parity_via_single_python_drain(tmp_path: Path) -> None:
    cfg = _make_cfg(
        tmp_path,
        limits=TelegramLimits(inbox_max_items=2, inbox_overflow_max_items=10),
    )
    store = StateStore(cfg)

    # (a) Overflow FIFO promotion when inbox.jsonl is empty
    store.ensure_dir()
    store.paths.inbox_overflow.write_text(
        "\n".join(
            [
                json.dumps({"id": 1, "idempotency_key": "hk:1", "text": "ov1"}),
                json.dumps({"id": 2, "idempotency_key": "hk:2", "text": "ov2"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    proc, events = _run_hook(tmp_path, store.paths.state_dir)
    assert proc.returncode == 0
    assert events and events[-1]["kind"] == "wake"
    assert [m["id"] for m in events[-1]["payload"]["messages"]] == [1, 2]

    # (b) Orphan-after-archive: already-acked batch is unlinked with 0 dup, only newer woken
    acked_id = "acked_batch_42"
    store._record_drained_manifest(acked_id, ["hk:1", "hk:2"])
    (store.paths.state_dir / f"inbox.processing.{acked_id}").write_text(
        json.dumps({"id": 1, "idempotency_key": "hk:1", "text": "dup"}) + "\n",
        encoding="utf-8",
    )
    store.append_inbox_detailed([{"id": 3, "idempotency_key": "hk:3", "text": "fresh"}])
    proc, events = _run_hook(tmp_path, store.paths.state_dir)
    assert proc.returncode == 0
    assert events[-1]["kind"] == "wake"
    assert [m["id"] for m in events[-1]["payload"]["messages"]] == [3]
    assert not (store.paths.state_dir / f"inbox.processing.{acked_id}").exists()

    # (c) Orphan-before-archive: unacked orphan prepends strictly FIFO before newer item
    (store.paths.state_dir / "inbox.processing.unacked_7").write_text(
        json.dumps({"id": 4, "idempotency_key": "hk:4", "text": "orphan-first"}) + "\n",
        encoding="utf-8",
    )
    store.append_inbox_detailed([{"id": 5, "idempotency_key": "hk:5", "text": "newer-second"}])
    proc, events = _run_hook(tmp_path, store.paths.state_dir)
    assert proc.returncode == 0
    assert events[-1]["kind"] == "wake"
    assert [m["id"] for m in events[-1]["payload"]["messages"]] == [4, 5]

    # (d) Mixed corrupt + valid line: only bad line quarantined, valid lines woken
    store.paths.inbox.write_text(
        "\n".join(
            [
                json.dumps({"id": 6, "idempotency_key": "hk:6", "text": "ok-a"}),
                "{not-json",
                json.dumps({"id": 7, "idempotency_key": "hk:7", "text": "ok-b"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    proc, events = _run_hook(tmp_path, store.paths.state_dir)
    assert proc.returncode == 0
    assert events[-1]["kind"] == "wake"
    assert [m["id"] for m in events[-1]["payload"]["messages"]] == [6, 7]
    assert len(list(store.paths.state_dir.glob("inbox.corrupt.*"))) == 1

    # (e) All-corrupt batch: quarantined, silent, zero wake
    store.paths.inbox.write_text("{bad-only\n", encoding="utf-8")
    proc, events = _run_hook(tmp_path, store.paths.state_dir)
    assert proc.returncode == 0
    assert any(e["kind"] == "log" and e["event"] == "inbox_corrupt_quarantined" for e in events)
    assert events[-1]["kind"] == "silent"

    # (f) Held drain.lock exits cleanly via silent "previous run still active"
    store.append_inbox_detailed([{"id": 8, "idempotency_key": "hk:8", "text": "wait"}])
    with file_lock(store.paths.drain_lock):
        proc, events = _run_hook(tmp_path, store.paths.state_dir)
    assert proc.returncode == 0
    assert events[-1] == {"kind": "silent", "msg": "previous run still active"}


# ---------------------------------------------------------------------------
# 8. Guarded poll loop, decoupled dispatch, dedicated watchdog, lock-free thinker, async voice
# ---------------------------------------------------------------------------


def test_run_forever_survives_poll_exception_and_propagates_future_schema(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, sync_bg=True)
    store = StateStore(cfg)
    transport = FakeTransport()
    sleeps: list[float] = []
    daemon = ListenerDaemon(
        cfg,
        store=store,
        transport=transport,
        sleep_fn=lambda s: sleeps.append(float(s)),
    )
    calls = 0

    def _flaky_poll(*, notice_due: bool = False) -> tuple[bool, float | None]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("transient poll explosion")
        daemon.request_stop()
        return False, 0.0

    daemon.poll_once = _flaky_poll  # type: ignore[method-assign]
    daemon.run_forever()
    assert calls == 2
    assert len(sleeps) == 1 and sleeps[0] > 0.0

    # FutureSchemaError MUST propagate out of run_forever (fail-closed schema invariant)
    daemon2 = ListenerDaemon(cfg, store=store, transport=transport, sleep_fn=lambda _s: None)

    def _future_poll(*, notice_due: bool = False) -> tuple[bool, float | None]:
        raise FutureSchemaError("future schema 999")

    daemon2.poll_once = _future_poll  # type: ignore[method-assign]
    with pytest.raises(FutureSchemaError):
        daemon2.run_forever()


def test_decoupled_async_dispatch_spools_and_recovers(tmp_path: Path) -> None:
    cfg = _make_cfg(tmp_path, sync_bg=False)
    store = StateStore(cfg)
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)

    entered = threading.Event()
    release = threading.Event()
    orig_dispatch = daemon.router.dispatch

    def _slow_dispatch(upd: Mapping[str, Any]) -> Any:
        entered.set()
        release.wait(timeout=3.0)
        return orig_dispatch(upd)

    daemon.router.dispatch = _slow_dispatch  # type: ignore[method-assign]
    daemon.start_dispatch_worker()
    try:
        upd = _msg_update(7001, 51, "async msg")
        transport.queue_response("getUpdates", {"ok": True, "result": [upd]})
        t0 = time.monotonic()
        _n, delay = daemon.poll_once()
        elapsed = time.monotonic() - t0
        assert delay == 0.0
        assert elapsed < 0.5  # poll_once did NOT block on slow dispatch!
        assert entered.wait(timeout=2.0)
        # Durable spool persisted BEFORE cursor advanced
        assert len(store.load_pending_updates()) == 1
        release.set()
    finally:
        daemon.stop_dispatch_worker(timeout=3.0)
        daemon.router.stop_voice_worker(timeout=2.0)

    assert store.load_pending_updates() == []
    status, drained = store.drain_inbox_locked()
    assert status == "drained"
    assert [m["text"] for m in drained] == ["async msg"]


def test_watchdog_thread_pings_while_health_tick_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _make_cfg(
        tmp_path,
        timing=BridgeTiming(watchdog_notify_interval_s=0.05, health_tick_s=0.05),
    )
    store = StateStore(cfg)
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)
    store.touch_heartbeat(store.paths.loop_heartbeat)
    store.record_pending([f"{FAKE_OWNER_ID}:99"], now=time.time())

    pings: list[str] = []
    monkeypatch.setattr("telegram_bridge.entrypoints.daemon.sd_notify", lambda m: pings.append(m))

    health_entered = threading.Event()
    health_release = threading.Event()
    orig_call = transport.call

    def _blocking_typing(
        method: str, payload: Mapping[str, Any] | None = None, **kw: Any
    ) -> ApiResponse:
        if method == "sendChatAction":
            health_entered.set()
            health_release.wait(timeout=2.0)
        return orig_call(method, payload, **kw)

    transport.call = _blocking_typing  # type: ignore[method-assign]
    wd = threading.Thread(target=daemon._watchdog_loop, daemon=True)
    daemon._watchdog_thread = wd
    hl = threading.Thread(target=daemon._health_loop, daemon=True)
    wd.start()
    hl.start()
    try:
        assert health_entered.wait(timeout=2.0)
        pings.clear()
        time.sleep(0.2)
        assert "WATCHDOG=1" in pings
    finally:
        daemon.request_stop()
        health_release.set()
        wd.join(timeout=2.0)
        hl.join(timeout=2.0)


def test_thinker_ticks_release_bubble_lock_during_network_io(bridge_env: BridgeEnv) -> None:
    store = bridge_env.store
    thinking = bridge_env.daemon.thinking
    transport = bridge_env.transport
    owner = bridge_env.config.owner_id
    now = 1_700_000_000.0
    key = f"{owner}:33"
    store.update_dict(
        store.paths.thinking,
        lambda _cur: {
            key: {
                "chat_id": owner,
                "mode": "bubble",
                "bubble_id": 555,
                "start": now,
                "done": False,
                "last_edit": now - 10.0,
                "last_phase": "old",
                "lang": "en",
            }
        },
    )

    entered = threading.Event()
    release = threading.Event()
    orig_call = transport.call

    def _slow_edit(method: str, payload: Mapping[str, Any] | None = None, **kw: Any) -> ApiResponse:
        if method == "editMessageText":
            entered.set()
            release.wait(timeout=3.0)
        return orig_call(method, payload, **kw)

    transport.call = _slow_edit  # type: ignore[method-assign]
    t_tick = threading.Thread(
        target=lambda: thinking._tick_bubble(
            key, store.read_dict(store.paths.thinking)[key], now + 10.0, verbosity="normal"
        )
    )
    t_tick.start()
    assert entered.wait(timeout=2.0)

    # consume_state MUST acquire bubble lock immediately without waiting on network I/O
    t0 = time.monotonic()
    thinking.consume_state(owner, 33)
    assert (time.monotonic() - t0) < 0.3

    release.set()
    t_tick.join(timeout=2.0)
    # Slow tick must NOT clobber done=True!
    assert store.read_dict(store.paths.thinking)[key]["done"] is True


def test_async_voice_prechecks_and_recovery(tmp_path: Path) -> None:
    cfg = _make_cfg(
        tmp_path,
        sync_bg=False,
        limits=TelegramLimits(download_max_bytes=2048, voice_max_duration_s=60),
    )
    store = StateStore(cfg)
    store.update_settings({"voice_lock": False})
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport)

    # Pre-check rejects oversized file and over-duration file synchronously (0 downloads)
    assert daemon.router.dispatch(_make_voice_update(1, 10, file_size=5000, duration=5)) == []
    assert daemon.router.dispatch(_make_voice_update(2, 11, file_size=500, duration=120)) == []
    assert transport.downloads == []

    # Valid voice download runs asynchronously in tg-voice without blocking dispatch()
    entered = threading.Event()
    release = threading.Event()
    orig_dl = transport.download_file

    def _slow_dl(file_id: str, out_path: Path) -> ApiResponse:
        entered.set()
        release.wait(timeout=3.0)
        return orig_dl(file_id, out_path)

    transport.download_file = _slow_dl  # type: ignore[method-assign]
    t0 = time.monotonic()
    out = daemon.router.dispatch(_make_voice_update(3, 12, file_size=512, duration=15))
    assert out == []
    assert (time.monotonic() - t0) < 0.3
    assert entered.wait(timeout=2.0)
    assert "upd:3" in store.list_pending_voices()
    release.set()
    daemon.router.stop_voice_worker(timeout=3.0)

    status, drained = store.drain_inbox_locked()
    assert status == "drained"
    assert len(drained) == 1
    assert drained[0]["voice"]["local_path"].endswith(".ogg")
    assert store.list_pending_voices() == {}

    # Simulated crash leaving voice_pending.json recovers cleanly on startup
    store.record_pending_voice(
        "upd:4",
        {
            "item": {
                "chat_id": FAKE_OWNER_ID,
                "message_id": 13,
                "update_id": 4,
                "idempotency_key": "upd:4",
                "text": "",
            },
            "voice_kind": "voice",
            "voice_meta": {
                "kind": "voice",
                "file_id": "voice_fid_recover",
                "file_size": 256,
                "duration": 5,
            },
            "voice_forwarded": False,
            "lang": "en",
            "combined_text": "",
        },
    )
    recovered = daemon.router.recover_pending_voices()
    assert recovered == 1
    daemon.router.stop_voice_worker(timeout=3.0)
    status2, drained2 = store.drain_inbox_locked()
    assert status2 == "drained"
    assert drained2[0]["update_id"] == 4
    assert store.list_pending_voices() == {}


def test_tick_draft_releases_bubble_lock_during_network_io(bridge_env: BridgeEnv) -> None:
    store = bridge_env.store
    thinking = bridge_env.daemon.thinking
    owner = bridge_env.config.owner_id
    now = 1_700_000_000.0
    key = f"{owner}:44"
    store.update_settings({"stream": True})
    store.update_dict(
        store.paths.thinking,
        lambda _cur: {
            key: {
                "chat_id": owner,
                "mode": "draft",
                "draft_id": 77,
                "start": now,
                "done": False,
                "last_edit": now - 20.0,
                "last_phase": "old",
                "last_semantic_sig": "old",
                "lang": "en",
            }
        },
    )

    entered = threading.Event()
    release = threading.Event()
    orig_send_draft = thinking.streamer.send_draft

    def _slow_draft(*args: Any, **kwargs: Any) -> tuple[bool, ApiResponse]:
        entered.set()
        release.wait(timeout=3.0)
        return True, {"ok": True, "result": True}

    thinking.streamer.send_draft = _slow_draft  # type: ignore[method-assign]
    thinking.streamer.is_enabled = lambda: True  # type: ignore[method-assign]
    t_tick = threading.Thread(
        target=lambda: thinking._tick_draft(
            key, now + 20.0, bridge_env.daemon.commands.send_local, verbosity="normal"
        )
    )
    t_tick.start()
    assert entered.wait(timeout=2.0)

    t0 = time.monotonic()
    thinking.consume_state(owner, 44)
    assert (time.monotonic() - t0) < 0.3

    release.set()
    t_tick.join(timeout=2.0)
    thinking.streamer.send_draft = orig_send_draft  # type: ignore[method-assign]
    assert store.read_dict(store.paths.thinking)[key]["done"] is True


def test_dispatch_loop_retries_transient_failure_and_recovers_spooled_updates(
    tmp_path: Path,
) -> None:
    cfg = _make_cfg(
        tmp_path,
        sync_bg=False,
        timing=BridgeTiming(backoff_initial_s=0.02, backoff_max_s=0.05),
    )
    store = StateStore(cfg)
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=store, transport=transport, sleep_fn=lambda _s: None)

    # Simulate crashed listener leaving spooled update on disk before dispatch finished
    upd = _msg_update(9101, 61, "recover me after crash")
    store.spool_pending_updates([upd])

    orig_dispatch = daemon.router.dispatch
    attempts = 0

    def _fail_once(u: Mapping[str, Any]) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient dispatch error")
        return orig_dispatch(u)

    daemon.router.dispatch = _fail_once  # type: ignore[method-assign]

    def _stop_poll(*, notice_due: bool = False) -> tuple[bool, float | None]:
        # Wait briefly for async dispatch worker to retry and finish before stopping.
        for _ in range(50):
            if store.is_update_processed(9101):
                break
            time.sleep(0.02)
        daemon.request_stop()
        return False, 0.0

    daemon.poll_once = _stop_poll  # type: ignore[method-assign]
    daemon.run_forever()

    assert attempts == 2
    assert store.is_update_processed(9101) is True
    assert store.load_pending_updates() == []
    status, drained = store.drain_inbox_locked()
    assert status == "drained"
    assert [m["text"] for m in drained] == ["recover me after crash"]
