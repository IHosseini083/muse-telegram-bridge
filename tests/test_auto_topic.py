"""Tests for auto_topic creation on /new, fallbacks, retry_after cooldown, and scoping."""

from __future__ import annotations

import time
from typing import Any

from telegram_bridge.state.store import StateStore
from tests.conftest import FAKE_STRANGER_ID, BridgeEnv


def _msg_update(
    uid: int,
    chat_id: int,
    mid: int,
    text: str,
    *,
    chat_type: str = "private",
    thread_id: int | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": mid,
        "from": {"id": uid},
        "chat": {"id": chat_id, "type": chat_type},
        "text": text,
    }
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
    return {"update_id": mid, "message": msg}


def test_auto_topic_off_makes_no_topic_calls(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    assert bridge_env.store.get_settings()["auto_topic"] is False
    bridge_env.transport.clear()

    out = bridge_env.daemon.router.dispatch(_msg_update(owner, owner, 1, "/new"))
    assert out == []
    assert not any(m == "createForumTopic" for m, _ in bridge_env.transport.calls)
    sent = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert len(sent) == 1
    assert "message_thread_id" not in sent[0]


def test_auto_topic_on_new_in_main_chat_creates_and_routes_topic(
    bridge_env: BridgeEnv,
) -> None:
    owner = bridge_env.config.owner_id
    bridge_env.store.update_settings({"auto_topic": True, "timezone": "Asia/Tehran"})
    bridge_env.daemon.language.set_mode("en")

    bridge_env.transport.queue_response(
        "createForumTopic",
        {"ok": True, "result": {"message_thread_id": 777, "name": "created"}},
    )
    bridge_env.transport.clear()
    out = bridge_env.daemon.router.dispatch(_msg_update(owner, owner, 10, "/new"))
    assert out == []

    topic_calls = [p for m, p in bridge_env.transport.calls if m == "createForumTopic"]
    assert len(topic_calls) == 1
    created_name = str(topic_calls[0]["name"])
    assert topic_calls[0]["chat_id"] == owner
    assert "New conversation" in created_name
    assert 1 <= len(created_name) <= 128

    sent = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert len(sent) == 1
    assert sent[0]["message_thread_id"] == 777
    assert created_name in sent[0]["text"]

    # State consistency: topics.jsonl, history.jsonl marker, and threads.jsonl recorded.
    topics = bridge_env.store.read_jsonl(bridge_env.store.paths.topics)
    assert len(topics) == 1
    assert topics[0]["thread"] == 777
    assert topics[0]["name"] == created_name
    assert topics[0]["source"] == "auto_new"
    assert isinstance(topics[0]["created_at"], (int, float))

    history = bridge_env.store.read_jsonl(bridge_env.store.paths.history)
    assert any(r.get("role") == "marker" and r.get("thread") == 777 for r in history)
    sent_mid = sent[0].get("message_id")
    if isinstance(sent_mid, int):
        assert bridge_env.store.lookup_thread(sent_mid) == 777
    else:
        assert bridge_env.store.read_jsonl(bridge_env.store.paths.threads)

    # Persian localization also formats a dated topic name within Telegram's 128-char cap.
    bridge_env.daemon.language.set_mode("fa")
    bridge_env.transport.queue_response(
        "createForumTopic",
        {"ok": True, "result": {"message_thread_id": 778, "name": "created"}},
    )
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(owner, owner, 11, "/new"))
    fa_topic_name = str(
        next(p for m, p in bridge_env.transport.calls if m == "createForumTopic")["name"]
    )
    assert "گفت‌وگوی تازه" in fa_topic_name
    assert 1 <= len(fa_topic_name) <= 128


def test_auto_topic_failure_and_retry_after_degrade_gracefully(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    bridge_env.store.update_settings({"auto_topic": True})
    bridge_env.daemon.language.set_mode("en")

    # 1. Topics disabled error -> falls back to main chat with one clear note, no retry loop.
    bridge_env.transport.queue_response(
        "createForumTopic",
        {"ok": False, "error_code": 400, "description": "Bad Request: topics are not enabled"},
    )
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(owner, owner, 20, "/new"))
    assert sum(1 for m, _ in bridge_env.transport.calls if m == "createForumTopic") == 1
    sent = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert len(sent) == 1
    assert "message_thread_id" not in sent[0]
    assert "Topics are not enabled" in sent[0]["text"]

    # 2. 429 retry_after=120 -> sets full uncapped cooldown and does not retry immediately.
    bridge_env.transport.queue_response(
        "createForumTopic",
        {
            "ok": False,
            "error_code": 429,
            "description": "Too Many Requests",
            "parameters": {"retry_after": 120},
        },
    )
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(owner, owner, 21, "/new"))
    assert sum(1 for m, _ in bridge_env.transport.calls if m == "createForumTopic") == 1
    sent_429 = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert "120s" in sent_429[0]["text"]

    # Next /new inside cooldown window skips createForumTopic completely (honors retry_after).
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(owner, owner, 22, "/new"))
    assert not any(m == "createForumTopic" for m, _ in bridge_env.transport.calls)
    sent_cool = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert "rate-limited" in sent_cool[0]["text"].lower()

    # Reset cooldown and verify generic failure also degrades cleanly.
    bridge_env.daemon.commands.history_cmds._topic_retry_until_mono = time.monotonic() - 1.0
    bridge_env.transport.queue_response(
        "createForumTopic",
        {"ok": False, "error_code": 500, "description": "Internal Server Error"},
    )
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(owner, owner, 23, "/new"))
    assert sum(1 for m, _ in bridge_env.transport.calls if m == "createForumTopic") == 1
    sent_500 = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert "Could not create a new topic" in sent_500[0]["text"]


def test_auto_topic_send_thread_not_found_falls_back_to_main(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    bridge_env.store.update_settings({"auto_topic": True})
    bridge_env.transport.queue_response(
        "createForumTopic",
        {"ok": True, "result": {"message_thread_id": 888, "name": "t"}},
    )
    bridge_env.transport.queue_response(
        "sendMessage",
        {"ok": False, "error_code": 400, "description": "Bad Request: message thread not found"},
    )
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(owner, owner, 30, "/new"))
    sends = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert len(sends) == 2
    assert sends[0]["message_thread_id"] == 888
    assert "message_thread_id" not in sends[1]


def test_auto_topic_scope_exclusions_and_existing_topic(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    bridge_env.store.update_settings({"auto_topic": True})

    # 1. /new inside an existing topic keeps behavior in that topic (no new topic created).
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(owner, owner, 40, "/new", thread_id=55))
    assert not any(m == "createForumTopic" for m, _ in bridge_env.transport.calls)
    sent = [p for m, p in bridge_env.transport.calls if m == "sendMessage"]
    assert sent[0]["message_thread_id"] == 55
    hist = bridge_env.store.read_jsonl(bridge_env.store.paths.history)
    assert any(r.get("role") == "marker" and r.get("thread") == 55 for r in hist)

    # 2. Group chat /new never creates a topic.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _msg_update(
            owner,
            -100777,
            41,
            f"/new@{bridge_env.config.bot_username}",
            chat_type="supergroup",
        )
    )
    assert not any(m == "createForumTopic" for m, _ in bridge_env.transport.calls)

    # 3. Callback query cmd:new never creates a topic.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        {
            "update_id": 42,
            "callback_query": {
                "id": "cb_new",
                "from": {"id": owner},
                "data": "cmd:new",
                "message": {"message_id": 42, "chat": {"id": owner, "type": "private"}},
            },
        }
    )
    assert not any(m == "createForumTopic" for m, _ in bridge_env.transport.calls)

    # 4. Inline query never creates a topic.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        {"update_id": 43, "inline_query": {"id": "iq1", "from": {"id": owner}, "query": "/new"}}
    )
    assert not any(m == "createForumTopic" for m, _ in bridge_env.transport.calls)

    # 5. Stranger /new gets strictly zero API calls.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_msg_update(FAKE_STRANGER_ID, FAKE_STRANGER_ID, 44, "/new"))
    assert bridge_env.transport.calls == []


def test_manual_topic_clamps_name_and_records_topics_jsonl(bridge_env: BridgeEnv) -> None:
    owner = bridge_env.config.owner_id
    long_name = "A" * 200
    bridge_env.transport.queue_response(
        "createForumTopic",
        {"ok": True, "result": {"message_thread_id": 912, "name": long_name[:128]}},
    )
    bridge_env.transport.clear()
    out = bridge_env.daemon.router.dispatch(_msg_update(owner, owner, 50, f"/topic {long_name}"))
    assert out == []
    topic_call = next(p for m, p in bridge_env.transport.calls if m == "createForumTopic")
    assert len(topic_call["name"]) == 128

    store = StateStore(bridge_env.config)
    rows = store.read_jsonl(store.paths.topics)
    assert any(r.get("thread") == 912 and r.get("source") == "manual" for r in rows)
