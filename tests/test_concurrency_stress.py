"""Concurrency stress tests: parallel dispatch, callback storms, expiry & lock contention."""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from telegram_bridge.config import BridgeConfig
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.state.store import StateStore
from tests.conftest import FAKE_BOT_ID, FAKE_BOT_USERNAME, FAKE_OWNER_ID, FakeTransport


def test_parallel_dispatch_callback_storm_and_approval_race(tmp_path: Path) -> None:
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

    # Create a single approval card and race 12 threads to consume it simultaneously
    rec = daemon.approvals.create(
        chat_id=FAKE_OWNER_ID,
        reply_to=50,
        title="Deploy",
        details="push release",
        plan="run deploy",
        category="deploy",
        risk="high",
        ttl=120,
    )
    aid = rec["id"]

    results: list[list[dict[str, Any]]] = []
    lock = threading.Lock()
    barrier = threading.Barrier(12)

    def _worker(idx: int) -> None:
        barrier.wait()
        cb_upd = {
            "update_id": 8000 + idx,
            "callback_query": {
                "id": f"cb_{idx}",
                "from": {"id": FAKE_OWNER_ID},
                "data": f"appr:once:{aid}",
                "message": {"message_id": 900, "chat": {"id": FAKE_OWNER_ID, "type": "private"}},
            },
        }
        out = daemon.router.dispatch(cb_upd)
        with lock:
            results.append(out)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(12)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=10)

    winners = [r for r in results if r]
    assert len(winners) == 1  # Strictly single-use even under 12-way race!


def test_parallel_dispatch_settings_and_cli_store_contention(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
        sync_bg=True,
    )
    daemon_store = StateStore(cfg)
    cli_store = StateStore(cfg)
    transport = FakeTransport()
    daemon = ListenerDaemon(cfg, store=daemon_store, transport=transport)

    errors: list[BaseException] = []

    def _dispatch_burst(start_id: int) -> None:
        try:
            for i in range(15):
                uid = start_id + i
                items = daemon.router.dispatch(
                    {
                        "update_id": uid,
                        "message": {
                            "message_id": uid,
                            "from": {"id": FAKE_OWNER_ID},
                            "chat": {"id": FAKE_OWNER_ID, "type": "private"},
                            "text": f"concurrent item {uid}",
                        },
                    }
                )
                daemon.router.queue_items(items)
        except BaseException as exc:
            errors.append(exc)

    def _cli_burst() -> None:
        try:
            for i in range(15):
                cli_store.record_pending([f"{FAKE_OWNER_ID}:{9000 + i}"])
                cli_store.clear_pending(FAKE_OWNER_ID, 9000 + i)
                cli_store.update_settings({"timer": bool(i % 2)})
        except BaseException as exc:
            errors.append(exc)

    threads = [
        threading.Thread(target=_dispatch_burst, args=(100,)),
        threading.Thread(target=_dispatch_burst, args=(200,)),
        threading.Thread(target=_cli_burst),
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=15)

    assert not errors
    inbox_rows = daemon_store.read_jsonl(daemon_store.paths.inbox)
    assert len(inbox_rows) == 30


def test_grant_revocation_mid_task_and_stale_callback_storm(tmp_path: Path) -> None:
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

    rec = daemon.approvals.create(
        chat_id=FAKE_OWNER_ID,
        reply_to=10,
        title="Shell",
        details="run cmd",
        plan="plan",
        category="shell",
        risk="medium",
    )
    daemon.approvals.consume(rec["id"], "session", now=1000.0)
    assert (
        daemon.approvals.is_granted(
            "shell", target="Shell", chat_id=FAKE_OWNER_ID, task_id=10, now=1001.0
        )
        is True
    )

    # Revoke via /new mid-task
    daemon.router.dispatch(
        {
            "update_id": 500,
            "message": {
                "message_id": 500,
                "from": {"id": FAKE_OWNER_ID},
                "chat": {"id": FAKE_OWNER_ID, "type": "private"},
                "text": "/new",
            },
        }
    )
    assert (
        daemon.approvals.is_granted(
            "shell", target="Shell", chat_id=FAKE_OWNER_ID, task_id=10, now=1002.0
        )
        is False
    )

    # Stale/malformed callback storm never raises
    for i, data in enumerate(
        ["", "unknown:x", "appr:once:missing", "panel:missing", "hb:bad", "rem:done:nope"]
    ):
        out = daemon.router.dispatch(
            {
                "update_id": 600 + i,
                "callback_query": {
                    "id": f"stale_{i}",
                    "from": {"id": FAKE_OWNER_ID},
                    "data": data,
                    "message": {"message_id": 10, "chat": {"id": FAKE_OWNER_ID, "type": "private"}},
                },
            }
        )
        assert out == []
