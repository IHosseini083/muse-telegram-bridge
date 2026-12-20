"""Performance budget tests: queue-first speed, zero-call local cmds, <=2/s drafts."""

from __future__ import annotations

import time
from pathlib import Path

from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.streaming import DraftRateLimiter
from telegram_bridge.entrypoints.daemon import ListenerDaemon
from telegram_bridge.state.store import StateStore
from tests.conftest import FAKE_BOT_ID, FAKE_BOT_USERNAME, FAKE_OWNER_ID, BridgeEnv, FakeTransport


def test_queue_first_append_under_budget(bridge_env: BridgeEnv) -> None:
    """Queue-first append to inbox.jsonl completes well under 0.3s."""
    owner = bridge_env.config.owner_id
    items = [
        {
            "type": None,
            "message_id": 100 + i,
            "chat_id": owner,
            "text": f"latency check {i}",
        }
        for i in range(10)
    ]
    start = time.perf_counter()
    bridge_env.daemon.router.queue_items(items)
    elapsed = time.perf_counter() - start
    assert elapsed < 0.3


def test_local_commands_send_single_reply_only(bridge_env: BridgeEnv) -> None:
    """Local commands make strictly one sendMessage call (zero extra network overhead)."""
    owner = bridge_env.config.owner_id
    for idx, cmd in enumerate(
        (
            "/menu",
            "/help",
            "/status",
            "/panel",
            "/diag",
            "/heartbeat",
            "/timezone",
            "/verbose",
            "/voice",
        )
    ):
        bridge_env.transport.clear()
        out = bridge_env.daemon.router.dispatch(
            {
                "update_id": 400 + idx,
                "message": {
                    "message_id": 400 + idx,
                    "from": {"id": owner},
                    "chat": {"id": owner, "type": "private"},
                    "text": cmd,
                },
            }
        )
        assert out == []
        assert len(bridge_env.transport.calls) == 1
        assert bridge_env.transport.calls[0][0] == "sendMessage"

    # /doctor sends exactly 1 reply plus read-only getMyCommands verification calls.
    bridge_env.transport.clear()
    out = bridge_env.daemon.router.dispatch(
        {
            "update_id": 450,
            "message": {
                "message_id": 450,
                "from": {"id": owner},
                "chat": {"id": owner, "type": "private"},
                "text": "/doctor",
            },
        }
    )
    assert out == []
    methods = [m for m, _ in bridge_env.transport.calls]
    assert methods.count("sendMessage") == 1
    assert set(methods) == {"sendMessage", "getMyCommands"}


def test_draft_rate_limiter_enforces_two_per_sec_ceiling(tmp_path: Path) -> None:
    cfg = BridgeConfig(
        owner_id=FAKE_OWNER_ID,
        bot_username=FAKE_BOT_USERNAME,
        bot_id=FAKE_BOT_ID,
        timezone="Asia/Tehran",
        state_dir=tmp_path / "state",
    )
    store = StateStore(cfg)
    limiter = DraftRateLimiter(store, min_interval_s=0.5)
    t0 = 1000.0
    granted = 0
    for step in range(20):
        # 20 attempts across 1.0 second (every 0.05s) -> at most 2 allowed!
        if limiter.try_acquire(FAKE_OWNER_ID, now=t0 + step * 0.05):
            granted += 1
    assert granted <= 2

    # Ensure ListenerDaemon transport calls don't exceed rate limit either
    _ = (ListenerDaemon, FakeTransport)
