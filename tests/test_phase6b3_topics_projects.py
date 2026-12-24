"""Tests for Phase 6B-3 (Item 10): topics as projects, cross-topic search, and handoffs."""

from __future__ import annotations

import time
from typing import Any

from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from telegram_bridge.presentation.i18n import LRI, PDI, t
from tests.conftest import FAKE_BOT_USERNAME, FAKE_OWNER_ID, FAKE_STRANGER_ID, BridgeEnv

_FAKE_SECRET = "sk-proj-" + "d" * 32


def _set_lang(env: BridgeEnv, lang: str) -> None:
    env.gateway.language.set_mode(lang)


def _msg_update(
    update_id: int,
    message_id: int,
    *,
    from_id: int = FAKE_OWNER_ID,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    **fields: Any,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": message_id,
        "from": {"id": from_id},
        "chat": {"id": chat_id, "type": chat_type},
    }
    msg.update(fields)
    return {"update_id": update_id, "message": msg}


def _cmd_update(
    update_id: int,
    message_id: int,
    text: str,
    *,
    from_id: int = FAKE_OWNER_ID,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    thread_id: int | None = None,
    **extra_fields: Any,
) -> dict[str, Any]:
    cmd_len = len(text.split()[0])
    extra: dict[str, Any] = {
        "text": text,
        "entities": [{"type": "bot_command", "offset": 0, "length": cmd_len}],
        **extra_fields,
    }
    if thread_id is not None:
        extra["message_thread_id"] = thread_id
    return _msg_update(
        update_id,
        message_id,
        from_id=from_id,
        chat_id=chat_id,
        chat_type=chat_type,
        **extra,
    )


def _cb_update(
    update_id: int,
    cb_id: str,
    data: str,
    *,
    from_id: int = FAKE_OWNER_ID,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    message_id: int = 500,
    thread_id: int | None = None,
    text: str = "card",
    title: str = "",
) -> dict[str, Any]:
    chat_obj: dict[str, Any] = {"id": chat_id, "type": chat_type}
    if title:
        chat_obj["title"] = title
    msg: dict[str, Any] = {
        "message_id": message_id,
        "chat": chat_obj,
        "text": text,
    }
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
    return {
        "update_id": update_id,
        "callback_query": {
            "id": cb_id,
            "from": {"id": from_id},
            "data": data,
            "message": msg,
        },
    }


def _cb_datas(payload: dict[str, Any]) -> list[str]:
    markup = payload.get("reply_markup") or {}
    return [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]


def test_topic_context_summary_pin_honesty_unpin_and_worker_injection(
    bridge_env: BridgeEnv,
) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.record_topic(42, FAKE_OWNER_ID, name="Launch", status="open")

    # Missing/empty topic_projects.json reads tolerantly.
    assert bridge_env.daemon.commands.topic_projects.get_project(FAKE_OWNER_ID, 42) == {
        "chat_id": FAKE_OWNER_ID,
        "thread_id": 42,
    }

    # Setting context inside topic sends project card and pins it.
    bridge_env.transport.clear()
    bridge_env.transport.queue_response("pinChatMessage", {"ok": True, "result": True})
    bridge_env.daemon.router.dispatch(
        _cmd_update(1, 1, "/topic context Ship phase 6 safely", thread_id=42)
    )
    assert any(
        m == "pinChatMessage" and p["chat_id"] == FAKE_OWNER_ID
        for m, p in bridge_env.transport.calls
    )
    proj = bridge_env.daemon.commands.topic_projects.get_project(FAKE_OWNER_ID, 42)
    assert proj["context"] == "Ship phase 6 safely"
    assert proj["pin_ok"] is True
    pinned_mid = proj["pinned_message_id"]
    assert isinstance(pinned_mid, int) and pinned_mid > 0

    # Inbound owner message inside topic receives worker topic_project context.
    items = bridge_env.daemon.router.dispatch(
        _msg_update(2, 2, text="Next step?", message_thread_id=42)
    )
    bridge_env.daemon.router.queue_items(items)
    inbox = bridge_env.store.read_jsonl(bridge_env.store.paths.inbox)
    assert inbox
    last_item = inbox[-1]
    assert last_item["topic_project"] == {
        "thread_id": 42,
        "name": "Launch",
        "context": "Ship phase 6 safely",
    }

    # Honest pinChatMessage failure marks pin_ok=False and shows pin_failed note.
    bridge_env.store.record_topic(77, FAKE_OWNER_ID, name="Ops", status="open")
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "pinChatMessage",
        {"ok": False, "error_code": 400, "description": "Bad Request: not enough rights"},
    )
    bridge_env.daemon.router.dispatch(
        _cmd_update(3, 3, "/topic context Check backups", thread_id=77)
    )
    proj_77 = bridge_env.daemon.commands.topic_projects.get_project(FAKE_OWNER_ID, 77)
    assert proj_77["pin_ok"] is False
    assert any(
        m == "editMessageText" and t("topic.pin_failed", "en") in p["text"]
        for m, p in bridge_env.transport.calls
    )

    # Clearing context when summary is also empty unpins cleanly.
    bridge_env.transport.clear()
    bridge_env.transport.queue_response("unpinChatMessage", {"ok": True, "result": True})
    bridge_env.daemon.router.dispatch(_cmd_update(4, 4, "/topic context clear", thread_id=42))
    assert any(
        m == "unpinChatMessage" and p["message_id"] == pinned_mid
        for m, p in bridge_env.transport.calls
    )
    cleared = bridge_env.daemon.commands.topic_projects.get_project(FAKE_OWNER_ID, 42)
    assert "context" not in cleared
    assert "pinned_message_id" not in cleared

    # Secret policy blocks secrets in /topic context and /topic summary (no state written).
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cmd_update(5, 5, f"/topic context {_FAKE_SECRET}", thread_id=42)
    )
    bridge_env.daemon.router.dispatch(
        _cmd_update(6, 6, f"/topic summary {_FAKE_SECRET}", thread_id=42)
    )
    after_secret = bridge_env.daemon.commands.topic_projects.get_project(FAKE_OWNER_ID, 42)
    assert "context" not in after_secret
    assert "summary" not in after_secret
    assert not any(_FAKE_SECRET in str(p.get("text") or "") for _, p in bridge_env.transport.calls)


def test_cross_topic_search_and_find_badges_and_name_filter(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    now_ts = time.time()
    bridge_env.store.record_topic(10, FAKE_OWNER_ID, name="Alpha", status="open")
    bridge_env.store.record_topic(20, FAKE_OWNER_ID, name="Beta", status="closed")
    bridge_env.daemon.commands.topic_projects.set_context(
        FAKE_OWNER_ID, 10, "گزارش بودجه سالانه", lang="en", pin=False, now=now_ts
    )
    bridge_env.store.append_jsonl_locked(
        bridge_env.store.paths.history,
        [
            {
                "ts": now_ts - 60,
                "role": "user",
                "text": "بررسی گزارش نهایی پروژه",
                "thread": 20,
                "message_id": 201,
            },
            {
                "ts": now_ts - 30,
                "role": "assistant",
                "text": "Alpha status report ready",
                "thread": 10,
                "message_id": 101,
            },
        ],
    )

    # /topic search matches Arabic-variant query across context + history.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(1, 1, "/topic search گزارش"))
    res_msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "Alpha" in res_msg["text"]
    assert "Beta" in res_msg["text"]
    datas = _cb_datas(res_msg)
    assert "topic:card:10" in datas
    assert "topic:card:20" in datas
    assert "topic:reopen:20:0" in datas

    # /find cross-topic shows compact topic badges.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(2, 2, "/find report"))
    find_msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert f"{LRI}Alpha{PDI}" in find_msg["text"]

    # /find topic:<name> resolves topic by name.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(3, 3, "/find topic:Beta گزارش"))
    filtered = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "بررسی گزارش نهایی پروژه" in filtered["text"]
    assert "Alpha status report" not in filtered["text"]

    # /topics list shows project preview + card button alongside close/reopen.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(4, 4, "/topics"))
    topics_msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "گزارش بودجه" in topics_msg["text"]
    assert "topic:card:10" in _cb_datas(topics_msg)
    assert "topic:close:10:0" in _cb_datas(topics_msg)


def test_close_with_summary_handoff_and_wsumm(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.record_topic(33, FAKE_OWNER_ID, name="Docs", status="open")
    bridge_env.store.append_jsonl_locked(
        bridge_env.store.paths.history,
        [
            {
                "ts": time.time() - 30,
                "role": "assistant",
                "text": "Drafted README updates",
                "thread": 33,
                "message_id": 330,
            }
        ],
    )

    # API failure must NOT flip topic status or post handoff card.
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "closeForumTopic",
        {"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_ID_INVALID"},
    )
    bridge_env.daemon.router.dispatch(_cmd_update(1, 1, "/topic close-summary 33 | Done"))
    assert bridge_env.store.list_topics(chat_id=FAKE_OWNER_ID)[0]["status"] == "open"
    assert not any(
        m == "sendMessage" and "closed" in p["text"].lower() and "message_thread_id" not in p
        for m, p in bridge_env.transport.calls
    )

    # Successful close-with-summary posts handoff to owner MAIN private chat (no thread_id).
    bridge_env.transport.clear()
    bridge_env.transport.queue_response("closeForumTopic", {"ok": True, "result": True})
    bridge_env.daemon.router.dispatch(_cmd_update(2, 2, "/topic close-summary 33 | Shipped v2"))
    assert bridge_env.store.list_topics(chat_id=FAKE_OWNER_ID)[0]["status"] == "closed"
    handoff = next(
        p for m, p in bridge_env.transport.calls if m == "sendMessage" and "Shipped v2" in p["text"]
    )
    assert handoff["chat_id"] == FAKE_OWNER_ID
    assert "message_thread_id" not in handoff
    h_datas = _cb_datas(handoff)
    assert "topic:reopen:33:0" in h_datas
    assert "topic:priv:33" in h_datas
    assert "save:0" in h_datas

    # topic:wsumm:<tid> queues a worker summary request.
    bridge_env.transport.clear()
    ws_items = bridge_env.daemon.router.dispatch(_cb_update(3, "cb-ws", "topic:wsumm:33"))
    bridge_env.daemon.router.queue_items(ws_items)
    inbox = bridge_env.store.read_jsonl(bridge_env.store.paths.inbox)
    assert inbox[-1]["type"] == "topic_summary"
    assert inbox[-1]["message_thread_id"] == 33


def test_continue_in_private_group_topic_and_firewall(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    group_id = -100777

    # Group answer with actions=True swaps save:0 for act:priv:<reply_to>.
    bridge_env.transport.clear()
    res = bridge_env.gateway.send_text(
        group_id,
        "Group reply text",
        reply_to=55,
        actions=True,
        no_thinking=True,
    )
    assert res["ok"] is True
    sent_grp = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    grp_datas = _cb_datas(sent_grp)
    assert "act:priv:55" in grp_datas
    assert "save:0" not in grp_datas

    # Non-owner stranger clicking act:priv or running /private gets ZERO API calls / items.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cb_update(
            1,
            "cb-str",
            "act:priv:55",
            from_id=FAKE_STRANGER_ID,
            chat_id=group_id,
            chat_type="supergroup",
            title="Team",
        )
    )
    bridge_env.daemon.router.dispatch(
        _cmd_update(
            2,
            20,
            f"/private@{FAKE_BOT_USERNAME} peek",
            from_id=FAKE_STRANGER_ID,
            chat_id=group_id,
            chat_type="supergroup",
        )
    )
    assert bridge_env.transport.calls == []
    assert bridge_env.store.read_jsonl(bridge_env.store.paths.inbox) == []

    # Owner invoking /private in group sends private handoff card ONLY to owner chat.
    bridge_env.transport.clear()
    priv_items = bridge_env.daemon.router.dispatch(
        _cmd_update(
            3,
            21,
            f"/private@{FAKE_BOT_USERNAME} follow up privately",
            chat_id=group_id,
            chat_type="supergroup",
            reply_to_message={"message_id": 55, "text": "Public group context"},
        )
    )
    bridge_env.daemon.router.queue_items(priv_items)
    priv_cards = [
        p
        for m, p in bridge_env.transport.calls
        if m == "sendMessage" and p["chat_id"] == FAKE_OWNER_ID
    ]
    grp_msgs = [
        p for m, p in bridge_env.transport.calls if m == "sendMessage" and p["chat_id"] == group_id
    ]
    assert len(priv_cards) == 1
    assert "Public group context" in priv_cards[0]["text"]
    assert "message_thread_id" not in priv_cards[0]
    assert len(grp_msgs) == 1
    assert "Public group context" not in grp_msgs[0]["text"]
    inbox = bridge_env.store.read_jsonl(bridge_env.store.paths.inbox)
    assert inbox[-1]["type"] == "continue_private"
    assert inbox[-1]["chat_id"] == FAKE_OWNER_ID
    assert inbox[-1]["handoff_source"]["kind"] == "group"

    # Secret in group excerpt is blocked cleanly.
    bridge_env.transport.clear()
    prev_len = len(inbox)
    sec_items = bridge_env.daemon.router.dispatch(
        _cb_update(
            4,
            "cb-sec",
            "act:priv:56",
            chat_id=group_id,
            chat_type="supergroup",
            text=f"Leaked {_FAKE_SECRET}",
            title="Team",
        )
    )
    bridge_env.daemon.router.queue_items(sec_items)
    assert len(bridge_env.store.read_jsonl(bridge_env.store.paths.inbox)) == prev_len
    assert not any(_FAKE_SECRET in str(p.get("text") or "") for _, p in bridge_env.transport.calls)

    # Private topic handoff to main private chat carries project context.
    bridge_env.store.record_topic(61, FAKE_OWNER_ID, name="Roadmap", status="open")
    bridge_env.daemon.commands.topic_projects.set_context(
        FAKE_OWNER_ID, 61, "Q1 launch goals", lang="en", pin=False
    )
    bridge_env.transport.clear()
    tp_items = bridge_env.daemon.router.dispatch(_cb_update(5, "cb-tp", "topic:priv:61"))
    bridge_env.daemon.router.queue_items(tp_items)
    last_item = bridge_env.store.read_jsonl(bridge_env.store.paths.inbox)[-1]
    assert last_item["type"] == "continue_private"
    assert last_item["message_thread_id"] is None
    assert last_item["handoff_source"]["context"] == "Q1 launch goals"


def test_cli_topic_projects_and_bilingual_smoke(bridge_env: BridgeEnv) -> None:
    parser = build_arg_parser(FAKE_OWNER_ID)
    bridge_env.store.record_topic(90, FAKE_OWNER_ID, name="Specs", status="open")

    for bad_cmd in (
        ["topic-info", "--thread", "0"],
        ["topic-context", "--thread", "-1", "--text", "hi"],
        ["topic-summary", "--thread", "abc", "--clear"],
        ["topic-close-summary", "--thread", "0"],
    ):
        res_bad = dispatch_cli(bridge_env.gateway, parser.parse_args(bad_cmd))
        assert res_bad["ok"] is False

    res_sec = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["topic-context", "--thread", "90", "--text", _FAKE_SECRET]),
    )
    assert res_sec["ok"] is False and res_sec.get("secret_blocked") is True

    res_ctx = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["topic-context", "--thread", "90", "--text", "Goal A", "--no-pin"]),
    )
    assert res_ctx["ok"] is True

    res_sum = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(["topic-summary", "--thread", "90", "--text", "Halfway", "--no-pin"]),
    )
    assert res_sum["ok"] is True

    res_info = dispatch_cli(bridge_env.gateway, parser.parse_args(["topic-info", "--thread", "90"]))
    assert res_info["ok"] is True
    assert res_info["name"] == "Specs"
    assert res_info["project"]["context"] == "Goal A"
    assert res_info["project"]["summary"] == "Halfway"

    bridge_env.transport.queue_response("closeForumTopic", {"ok": True, "result": True})
    res_csum = dispatch_cli(
        bridge_env.gateway,
        parser.parse_args(
            ["topic-close-summary", "--thread", "90", "--summary", "Wrapped", "--no-handoff"]
        ),
    )
    assert res_csum["ok"] is True and res_csum["status"] == "closed"

    # FA/EN bilingual rendering smoke + malformed topic callbacks.
    for lang in ("fa", "en"):
        _set_lang(bridge_env, lang)
        card, rows = bridge_env.daemon.commands.topic_projects.render_project_card(
            FAKE_OWNER_ID, 90, lang
        )
        assert f"{LRI}Specs{PDI}" in card
        assert rows
        bridge_env.transport.clear()
        bridge_env.daemon.router.dispatch(_cb_update(50, f"cb-bad-{lang}", "topic:card:0"))
        assert any(
            m == "sendMessage" and t("callback.stale", lang) in p["text"]
            for m, p in bridge_env.transport.calls
        )
