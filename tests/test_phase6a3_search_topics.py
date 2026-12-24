"""Tests for Phase 6A-3: find/history filters, full-hit view, and topic lifecycle."""

from __future__ import annotations

import html
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from telegram_bridge.domain.commands_history import parse_days_token, parse_history_filters
from telegram_bridge.entrypoints.gateway_cli import build_arg_parser, dispatch_cli
from telegram_bridge.presentation.i18n import LRI, PDI, t
from telegram_bridge.transport.client import validate_api_method_payload
from tests.conftest import FAKE_BOT_USERNAME, FAKE_OWNER_ID, FAKE_STRANGER_ID, BridgeEnv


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
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    thread_id: int | None = None,
) -> dict[str, Any]:
    cmd_len = len(text.split()[0])
    extra: dict[str, Any] = {
        "text": text,
        "entities": [{"type": "bot_command", "offset": 0, "length": cmd_len}],
    }
    if thread_id is not None:
        extra["message_thread_id"] = thread_id
    return _msg_update(update_id, message_id, chat_id=chat_id, chat_type=chat_type, **extra)


def _cb_update(
    update_id: int,
    cb_id: str,
    data: str,
    *,
    chat_id: int | str = FAKE_OWNER_ID,
    chat_type: str = "private",
    message_id: int = 500,
    thread_id: int | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {
        "message_id": message_id,
        "chat": {"id": chat_id, "type": chat_type},
        "text": "card",
    }
    if thread_id is not None:
        msg["message_thread_id"] = thread_id
    return {
        "update_id": update_id,
        "callback_query": {
            "id": cb_id,
            "from": {"id": FAKE_OWNER_ID},
            "data": data,
            "message": msg,
        },
    }


def _cb_datas(payload: dict[str, Any]) -> list[str]:
    markup = payload.get("reply_markup") or {}
    return [b["callback_data"] for row in markup.get("inline_keyboard", []) for b in row]


def _seed_history(env: BridgeEnv, rows: list[dict[str, Any]]) -> None:
    env.store.append_jsonl_locked(env.store.paths.history, rows)


def test_parse_history_filters_en_persian_and_unknown_tokens() -> None:
    zone = ZoneInfo("UTC")
    now_ts = datetime(2026, 5, 10, 14, 0, tzinfo=zone).timestamp()

    q, role, days, since_ts, tid = parse_history_filters(
        "from:me since:today topic:#42 budget plan",
        default_thread=7,
        zone=zone,
        now_ts=now_ts,
    )
    assert q == "budget plan"
    assert role == "user"
    assert days == 1
    assert since_ts == datetime(2026, 5, 10, 0, 0, tzinfo=zone).timestamp()
    assert tid == 42

    q2, role2, days2, since2, tid2 = parse_history_filters(
        "role:muse since:۷d topic:here unknown:xyz alpha",
        default_thread=9,
        zone=zone,
        now_ts=now_ts,
    )
    assert q2 == "unknown:xyz alpha"
    assert role2 == "assistant"
    assert days2 == 7
    assert since2 == pytest.approx(now_ts - 7 * 86400.0)
    assert tid2 == 9

    q3, role3, days3, since3, tid3 = parse_history_filters(
        "from:bot since:۲۰۲۶-۰۵-۰۱ topic:all report",
        default_thread=9,
        zone=zone,
        now_ts=now_ts,
    )
    assert q3 == "report"
    assert role3 == "assistant"
    assert days3 == 0
    assert since3 == datetime(2026, 5, 1, 0, 0, tzinfo=zone).timestamp()
    assert tid3 is None

    # Invalid tokens stay untouched in query text.
    q4, role4, days4, since4, tid4 = parse_history_filters(
        "from:nobody since:0d since:bad-date topic:abc hello",
        default_thread=3,
        zone=zone,
        now_ts=now_ts,
    )
    assert q4 == "from:nobody since:0d since:bad-date topic:abc hello"
    assert (role4, days4, since4, tid4) == ("all", 0, None, 3)

    assert parse_days_token("7", zone) == (7, None)
    assert parse_days_token("2026-05-01", zone) == (
        0,
        datetime(2026, 5, 1, 0, 0, tzinfo=zone).timestamp(),
    )
    assert parse_days_token("not-a-date", zone) is None


def test_history_filters_custom_date_persistence_and_scope_toggle(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings({"timezone": "UTC"})
    now_ts = time.time()
    recent_day = datetime.fromtimestamp(now_ts - 2 * 86400, ZoneInfo("UTC")).strftime("%Y-%m-%d")
    old_ts = now_ts - 40 * 86400

    rows: list[dict[str, Any]] = []
    for i in range(10):
        rows.append(
            {
                "ts": now_ts - (10 - i) * 60,
                "role": "user" if i % 2 == 0 else "assistant",
                "text": f"Topic42 msg {i}",
                "thread": 42,
                "message_id": 100 + i,
            }
        )
    rows.append(
        {
            "ts": old_ts,
            "role": "user",
            "text": "Ancient message",
            "thread": 42,
            "message_id": 90,
        }
    )
    rows.append(
        {
            "ts": now_ts - 30,
            "role": "user",
            "text": "Other topic note",
            "thread": 99,
            "message_id": 200,
        }
    )
    _seed_history(bridge_env, rows)

    # Custom YYYY-MM-DD persists across role chip and pagination callbacks.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cmd_update(1, 1, f"/history since:{recent_day} topic:42", thread_id=42)
    )
    sent = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "Ancient message" not in sent["text"]
    assert "Other topic note" not in sent["text"]
    datas = _cb_datas(sent)
    assert f"hist:f:42:user:{recent_day}" in datas
    assert f"hist:p:1:42:all:{recent_day}" in datas
    assert f"hist:f::all:{recent_day}" in datas

    # Toggle role chip to user -> custom date remains preserved.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cb_update(2, "cb-hf1", f"hist:f:42:user:{recent_day}", message_id=501, thread_id=42)
    )
    edited = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "Topic42 msg 8" in edited["text"]
    assert "Topic42 msg 9" not in edited["text"]
    assert f"hist:f:42:assistant:{recent_day}" in _cb_datas(edited)

    # Scope toggle from inside topic -> All topics -> back to This topic.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cb_update(3, "cb-hf2", f"hist:f::all:{recent_day}", message_id=501, thread_id=42)
    )
    all_edit = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "Other topic note" in all_edit["text"]
    assert f"hist:f:42:all:{recent_day}" in _cb_datas(all_edit)

    # Empty filtered result keeps reset chips visible.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(4, 4, "/history from:bot topic:99"))
    empty_msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert t("history.empty", "en") in empty_msg["text"]
    assert any(d.startswith("hist:f:99:all:") for d in _cb_datas(empty_msg))

    # Malformed hist: callbacks answer cleanly with stale message.
    for idx, bad in enumerate(
        ("hist:bad", "hist:p:x", "hist:f:42:bogus:0", "hist:p:0:42:all:nope")
    ):
        bridge_env.transport.clear()
        bridge_env.daemon.router.dispatch(_cb_update(10 + idx, f"cb-hb-{idx}", bad))
        assert any(
            m == "sendMessage" and t("callback.stale", "en") in p["text"]
            for m, p in bridge_env.transport.calls
        )


def test_history_unfiltered_private_keeps_legacy_hist_p1_callback(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    now_ts = time.time()
    _seed_history(
        bridge_env,
        [
            {"ts": now_ts - (12 - i) * 60, "role": "user", "text": f"Entry {i}", "message_id": i}
            for i in range(12)
        ],
    )
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(1, 1, "/history"))
    sent = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "hist:p:1" in _cb_datas(sent)


def test_find_filters_distinct_qids_full_hit_view_and_html_truncation(
    bridge_env: BridgeEnv,
) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.update_settings({"timezone": "UTC"})
    bridge_env.store.record_topic(77, FAKE_OWNER_ID, name="Project Alpha", status="open")
    now_ts = time.time()
    html_heavy = "needle " + ("<b>&" * 1600)
    _seed_history(
        bridge_env,
        [
            {
                "ts": now_ts - 600,
                "role": "user",
                "text": "needle from user",
                "thread": 77,
                "message_id": 301,
            },
            {
                "ts": now_ts - 300,
                "role": "assistant",
                "text": html_heavy,
                "thread": 77,
                "message_id": 302,
            },
        ],
    )

    # Same keyword with different filters must get distinct qids (no cache collision).
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(1, 1, "/find from:me needle"))
    user_msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    user_v_cb = next(d for d in _cb_datas(user_msg) if d.startswith("find:v:"))
    qid_user = user_v_cb.split(":")[2]

    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(2, 2, "/find from:bot needle"))
    bot_msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    bot_v_cb = next(d for d in _cb_datas(bot_msg) if d.startswith("find:v:"))
    qid_bot = bot_v_cb.split(":")[2]

    assert qid_user != qid_bot
    assert "needle from user" in user_msg["text"]
    assert "needle from user" not in bot_msg["text"]

    # Full-hit view escapes HTML, truncates safely under text_limit, shows topic name + Back.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(3, "cb-fv1", bot_v_cb, message_id=502))
    detail_msg = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "Project Alpha" in detail_msg["text"]
    assert "&lt;b&gt;&amp;" in detail_msg["text"]
    assert len(detail_msg["text"]) <= bridge_env.config.limits.text_limit
    detail_cbs = _cb_datas(detail_msg)
    assert "jump:302" in detail_cbs
    assert f"find:p:{qid_bot}:0" in detail_cbs

    # Out-of-range and unknown qid answer with stale.
    for idx, bad in enumerate(
        (f"find:v:{qid_bot}:99", "find:v:deadbeef:0", "find:f:deadbeef:all:0:0")
    ):
        bridge_env.transport.clear()
        bridge_env.daemon.router.dispatch(_cb_update(10 + idx, f"cb-fb-{idx}", bad))
        assert any(
            m == "sendMessage" and t("callback.stale", "en") in p["text"]
            for m, p in bridge_env.transport.calls
        )


def test_store_list_topics_and_router_service_messages(bridge_env: BridgeEnv) -> None:
    # Legacy row without status defaults to open; invalid/non-positive threads skipped.
    bridge_env.store.append_jsonl_locked(
        bridge_env.store.paths.topics,
        [
            {"ts": 100.0, "thread": 11, "chat_id": FAKE_OWNER_ID},
            {"ts": 105.0, "thread": 0, "chat_id": FAKE_OWNER_ID},
            {"ts": 106.0, "thread": True, "chat_id": FAKE_OWNER_ID},
            {"ts": 110.0, "thread": 22, "chat_id": 999999, "name": "OtherChat"},
        ],
    )
    bridge_env.daemon.router.dispatch(
        _msg_update(
            1,
            1,
            message_thread_id=12,
            forum_topic_created={"name": "Alpha"},
        )
    )
    bridge_env.daemon.router.dispatch(
        _msg_update(
            2,
            2,
            message_thread_id=12,
            forum_topic_edited={"name": "Alpha Renamed"},
        )
    )
    bridge_env.daemon.router.dispatch(
        _msg_update(
            3,
            3,
            message_thread_id=12,
            forum_topic_closed={},
        )
    )
    # Non-owner service message must produce zero writes and zero API calls.
    bridge_env.transport.clear()
    assert (
        bridge_env.daemon.router.dispatch(
            _msg_update(
                4,
                4,
                from_id=FAKE_STRANGER_ID,
                chat_id=FAKE_STRANGER_ID,
                message_thread_id=55,
                forum_topic_created={"name": "Intruder"},
            )
        )
        == []
    )
    assert bridge_env.transport.calls == []

    topics = bridge_env.store.list_topics(chat_id=FAKE_OWNER_ID)
    assert [t_item["thread"] for t_item in topics] == [11, 12]
    assert topics[0]["status"] == "open"
    assert topics[1]["name"] == "Alpha Renamed"
    assert topics[1]["status"] == "closed"

    bridge_env.daemon.router.dispatch(
        _msg_update(
            5,
            5,
            message_thread_id=12,
            forum_topic_reopened={},
        )
    )
    topics_after = bridge_env.store.list_topics(chat_id=FAKE_OWNER_ID)
    assert topics_after[0]["thread"] == 12
    assert topics_after[0]["status"] == "open"


def test_topic_commands_and_honest_error_classification(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    bridge_env.store.record_topic(15, FAKE_OWNER_ID, name="Sprint Notes", status="open")

    # /topics lists recorded topics.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(1, 1, "/topics"))
    listed = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "Sprint Notes" in listed["text"]
    assert "topic:close:15:0" in _cb_datas(listed)

    # /topic close without id/name outside a topic -> guidance.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cmd_update(2, 2, "/topic close"))
    need = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert need["text"] == t("topic.need_thread", "en")

    # /topic archive by name resolves and closes.
    bridge_env.transport.clear()
    bridge_env.transport.queue_response("closeForumTopic", {"ok": True, "result": True})
    bridge_env.daemon.router.dispatch(_cmd_update(3, 3, "/topic archive Sprint Notes"))
    assert any(
        m == "closeForumTopic" and p["message_thread_id"] == 15
        for m, p in bridge_env.transport.calls
    )
    assert bridge_env.store.list_topics(chat_id=FAKE_OWNER_ID)[0]["status"] == "closed"

    # TOPIC_NOT_MODIFIED syncs local status cleanly with already_closed message.
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "closeForumTopic",
        {"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_NOT_MODIFIED"},
    )
    bridge_env.daemon.router.dispatch(_cmd_update(4, 4, "/topic close 15"))
    already = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "already closed" in already["text"].lower()

    # TOPIC_ID_INVALID must NOT be misclassified as topic.disabled.
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "reopenForumTopic",
        {"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_ID_INVALID"},
    )
    bridge_env.daemon.router.dispatch(_cmd_update(5, 5, "/topic reopen 15"))
    invalid_msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert "TOPIC_ID_INVALID" in invalid_msg["text"]
    assert "BotFather" not in invalid_msg["text"]
    # Failed reopen must not flip stored status.
    assert bridge_env.store.list_topics(chat_id=FAKE_OWNER_ID)[0]["status"] == "closed"

    # Real forum-disabled error maps to topic.disabled.
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "createForumTopic",
        {"ok": False, "error_code": 400, "description": "Bad Request: chat is not a forum"},
    )
    bridge_env.daemon.router.dispatch(_cmd_update(6, 6, "/topic Design"))
    disabled_msg = next(p for m, p in bridge_env.transport.calls if m == "sendMessage")
    assert disabled_msg["text"] == t("topic.disabled", "en")


def test_topic_callbacks_pagination_and_private_fences(bridge_env: BridgeEnv) -> None:
    _set_lang(bridge_env, "en")
    for i in range(12):
        bridge_env.store.record_topic(
            100 + i,
            FAKE_OWNER_ID,
            name=f"Topic {i}",
            status="open",
            created_at=1000.0 + i,
        )

    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(1, "cb-tl", "topic:list", message_id=600))
    page0 = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "topic:p:1" in _cb_datas(page0)

    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(2, "cb-tp", "topic:p:1", message_id=600))
    page1 = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "topic:close:100:1" in _cb_datas(page1)

    # Close from page 1 refreshes page 1 in place.
    bridge_env.transport.clear()
    bridge_env.transport.queue_response("closeForumTopic", {"ok": True, "result": True})
    bridge_env.daemon.router.dispatch(_cb_update(3, "cb-tc", "topic:close:100:1", message_id=600))
    after_close = next(p for m, p in bridge_env.transport.calls if m == "editMessageText")
    assert "topic:reopen:100:1" in _cb_datas(after_close)

    # API failure does not mutate status or edit message.
    bridge_env.transport.clear()
    bridge_env.transport.queue_response(
        "reopenForumTopic",
        {"ok": False, "error_code": 400, "description": "Bad Request: TOPIC_ID_INVALID"},
    )
    bridge_env.daemon.router.dispatch(_cb_update(4, "cb-tr", "topic:reopen:100:1", message_id=600))
    assert not any(m == "editMessageText" for m, _ in bridge_env.transport.calls)
    assert next(t_i for t_i in bridge_env.store.list_topics() if t_i["thread"] == 100)[
        "status"
    ] == ("closed")

    # Malformed topic: callback answers cleanly.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(_cb_update(5, "cb-tb", "topic:close:0", message_id=600))
    assert any(
        m == "sendMessage" and t("callback.stale", "en") in p["text"]
        for m, p in bridge_env.transport.calls
    )

    # Group fences block /topics and topic: callbacks with zero forum API calls.
    bridge_env.transport.clear()
    bridge_env.daemon.router.dispatch(
        _cmd_update(6, 6, f"/topics@{FAKE_BOT_USERNAME}", chat_id=-100777, chat_type="supergroup")
    )
    bridge_env.daemon.router.dispatch(
        _cb_update(
            7,
            "cb-tg",
            "topic:close:100:0",
            chat_id=-100777,
            chat_type="supergroup",
            message_id=700,
        )
    )
    assert not any(
        m in ("closeForumTopic", "reopenForumTopic", "createForumTopic")
        for m, _ in bridge_env.transport.calls
    )


def test_cli_topics_and_transport_schema(bridge_env: BridgeEnv) -> None:
    parser = build_arg_parser(FAKE_OWNER_ID)
    bridge_env.store.record_topic(88, FAKE_OWNER_ID, name="CLI Topic", status="open")

    res_list = dispatch_cli(bridge_env.gateway, parser.parse_args(["topics"]))
    assert res_list["ok"] is True
    assert any(item["thread"] == 88 for item in res_list["topics"])

    for bad_tid in ("0", "-5", "abc"):
        res_bad = dispatch_cli(
            bridge_env.gateway, parser.parse_args(["topic-close", "--thread", bad_tid])
        )
        assert res_bad["ok"] is False and "invalid" in res_bad["description"]

    bridge_env.transport.queue_response("closeForumTopic", {"ok": True, "result": True})
    res_close = dispatch_cli(
        bridge_env.gateway, parser.parse_args(["topic-close", "--thread", "88"])
    )
    assert res_close["ok"] is True
    assert bridge_env.store.list_topics(chat_id=FAKE_OWNER_ID)[0]["status"] == "closed"

    bridge_env.transport.queue_response("reopenForumTopic", {"ok": True, "result": True})
    res_reopen = dispatch_cli(
        bridge_env.gateway, parser.parse_args(["topic-reopen", "--thread", "88"])
    )
    assert res_reopen["ok"] is True
    assert bridge_env.store.list_topics(chat_id=FAKE_OWNER_ID)[0]["status"] == "open"

    assert (
        validate_api_method_payload(
            "closeForumTopic", {"chat_id": FAKE_OWNER_ID, "message_thread_id": 88}
        )
        is None
    )
    assert (
        validate_api_method_payload(
            "reopenForumTopic", {"chat_id": FAKE_OWNER_ID, "message_thread_id": 88}
        )
        is None
    )
    assert validate_api_method_payload("closeForumTopic", {"chat_id": FAKE_OWNER_ID}) is not None
    assert (
        validate_api_method_payload(
            "reopenForumTopic", {"chat_id": FAKE_OWNER_ID, "message_thread_id": True}
        )
        is not None
    )


def test_bilingual_fa_en_smoke_filters_detail_and_topics(bridge_env: BridgeEnv) -> None:
    bridge_env.store.update_settings({"timezone": "UTC"})
    bridge_env.store.record_topic(42, FAKE_OWNER_ID, name="Docs", status="open")
    _seed_history(
        bridge_env,
        [
            {
                "ts": time.time() - 120,
                "role": "assistant",
                "text": "Smoke item <tag>",
                "thread": 42,
                "message_id": 901,
            }
        ],
    )
    for lang in ("fa", "en"):
        _set_lang(bridge_env, lang)
        h_text, h_btns = bridge_env.daemon.commands.history_cmds.render_history_page(
            42, lang, role="assistant", days=7
        )
        assert h_btns is not None
        assert t("filter.role.assistant", lang) in h_text

        f_text, f_btns = bridge_env.daemon.commands.history_cmds.render_find_page(
            "Smoke", lang, thread_id=42
        )
        assert f_btns is not None
        assert "Smoke item" in f_text
        v_cb = next(b["data"] for row in f_btns for b in row if b["data"].startswith("find:v:"))
        qid, idx = v_cb.split(":")[2], int(v_cb.split(":")[3])
        detail = bridge_env.daemon.commands.history_cmds.render_find_hit_detail(qid, idx, lang)
        assert detail is not None
        assert html.escape("<tag>") in detail[0]

        t_text, _t_btns = bridge_env.daemon.commands.history_cmds.render_topics_view(
            FAKE_OWNER_ID, lang
        )
        expected_label = f"{LRI}Docs{PDI}"
        assert expected_label in t_text
