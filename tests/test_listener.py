#!/usr/bin/env python3
"""Offline standalone + pytest-compatible regression suite.

Verifies the backward-compatible `bin/tg.py` and `bin/listener.py` facades:
stranger firewall (0 API calls), owner flows, secret guard, voice lock,
html_split, reminders, stop/continue, concurrent pending, and callbacks.
"""

from __future__ import annotations

import os
import sys
import tempfile
import time
from typing import Any

_BIN_DIR = os.path.join(os.path.dirname(__file__), "..", "bin")
if _BIN_DIR not in sys.path:
    sys.path.insert(0, _BIN_DIR)


def run_suite() -> list[str]:
    """Run the legacy offline test suite against an isolated temp state directory."""
    state = tempfile.mkdtemp(prefix="tg-test-")
    os.environ["TG_STATE"] = state
    os.environ["TG_SYNC_BG"] = "1"

    import listener
    import tg

    orig_tg_state = tg.STATE
    orig_tg_owner = tg.OWNER_ID
    orig_tg_bot_user = tg.BOT_USERNAME
    orig_tg_bot_id = tg.BOT_ID
    orig_tg_tz = tg.TIMEZONE
    orig_listener_state = listener.STATE
    orig_listener_owner = listener.OWNER
    orig_tg_call = tg.call

    fake_owner = 111111111
    fake_stranger = 222222222
    fake_bot_id = 999999999
    fake_bot_username = "test_demo_bot"

    tg.STATE = state
    tg.OWNER_ID = fake_owner
    tg.BOT_USERNAME = fake_bot_username
    tg.BOT_ID = fake_bot_id
    tg.TIMEZONE = "Asia/Tehran"
    listener.STATE = state
    listener.OWNER = fake_owner
    listener.INBOX = os.path.join(state, "inbox.jsonl")
    listener.INBOX_LOCK = os.path.join(state, "inbox.lock")
    listener.LOOP_HB = os.path.join(state, "loop.heartbeat")
    listener.HEARTBEAT = os.path.join(state, "listener.heartbeat")
    listener.SYNC_BG = True

    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_call(
        method: str,
        payload: dict[str, Any] | None = None,
        timeout: int = 40,
        _no_log: bool = False,
    ) -> dict[str, Any]:
        body = dict(payload or {})
        calls.append((method, body))
        if method == "sendMessage":
            return {
                "ok": True,
                "result": {
                    "message_id": 9000 + len(calls),
                    "chat": {"id": body.get("chat_id")},
                    "text": body.get("text", ""),
                },
            }
        return {"ok": True, "result": True}

    tg.call = fake_call
    listener.tg.call = fake_call

    fails: list[str] = []

    def check(name: str, cond: Any) -> None:
        print(("PASS " if cond else "FAIL ") + name)
        if not cond:
            fails.append(name)

    try:
        owner, stranger = fake_owner, fake_stranger

        def msg(
            uid: int,
            text: str = "hi",
            chat: dict[str, Any] | None = None,
            mid: int = 10,
            **kw: Any,
        ) -> dict[str, Any]:
            m: dict[str, Any] = {
                "message_id": mid,
                "from": {"id": uid},
                "chat": chat or {"id": uid, "type": "private"},
                "text": text,
            }
            m.update(kw)
            return {"update_id": mid, "message": m}

        # --- stranger firewall: every update type -> 0 calls, 0 items ---
        stranger_updates: list[dict[str, Any]] = [
            msg(stranger),
            msg(stranger, "/menu"),
            msg(stranger, "123456789:" + "AAEabcdefghijklmnopqrstuvwxyz0123"),
            msg(stranger, "", voice={"file_id": "v"}),
            {
                "update_id": 1,
                "edited_message": {
                    "message_id": 5,
                    "from": {"id": stranger},
                    "chat": {"id": stranger, "type": "private"},
                    "text": "x",
                },
            },
            {
                "update_id": 2,
                "callback_query": {
                    "id": "c",
                    "from": {"id": stranger},
                    "data": "cmd:menu",
                    "message": {"message_id": 5, "chat": {"id": stranger, "type": "private"}},
                },
            },
            {"update_id": 3, "inline_query": {"id": "i", "from": {"id": stranger}, "query": "x"}},
            {
                "update_id": 4,
                "chosen_inline_result": {
                    "result_id": "ask",
                    "from": {"id": stranger},
                    "query": "x",
                    "inline_message_id": "im",
                },
            },
            {
                "update_id": 5,
                "message_reaction": {
                    "chat": {"id": stranger, "type": "private"},
                    "message_id": 5,
                    "user": {"id": stranger},
                    "new_reaction": [{"type": "emoji", "emoji": "👎"}],
                },
            },
            {
                "update_id": 6,
                "channel_post": {
                    "message_id": 5,
                    "chat": {"id": -100, "type": "channel"},
                    "text": "x",
                },
            },
            {
                "update_id": 7,
                "stopped_message_generation": {"chat": {"id": stranger, "type": "private"}},
            },
            msg(
                stranger,
                f"@{tg.BOT_USERNAME} hi",
                chat={"id": -1001, "type": "supergroup", "title": "g"},
            ),
        ]
        for i, upd in enumerate(stranger_updates):
            calls.clear()
            items = listener.dispatch(upd)
            check(f"stranger[{i}] zero calls/items", items == [] and calls == [])

        dropped = tg.read_jsonl(os.path.join(state, "dropped.log"))
        check("dropped.log ids only", bool(dropped) and all("text" not in d for d in dropped))

        # --- owner core ---
        calls.clear()
        items = listener.dispatch(msg(owner, "سلام", mid=20))
        check("owner text queued", len(items) == 1 and items[0]["text"] == "سلام")
        listener.queue_items(items)
        hist = tg.read_jsonl(os.path.join(state, "history.jsonl"))
        check(
            "owner history logged",
            any(r.get("role") == "user" and r.get("text") == "سلام" for r in hist),
        )
        check(
            "reaction+thinking sent",
            any(c[0] in ("sendMessage", "setMessageReaction") for c in calls),
        )

        # secret guard
        calls.clear()
        items = listener.dispatch(
            msg(owner, "token 123456789:" + "AAEabcdefghijklmnopqrstuvwxyz0123", mid=21)
        )
        check("secret redacted stub", bool(items) and items[0]["text"] == "[REDACTED-SECRET]")
        check("secret deleteMessage", any(c[0] == "deleteMessage" for c in calls))
        hist_path = os.path.join(state, "history.jsonl")
        if os.path.exists(hist_path):
            with open(hist_path, encoding="utf-8") as hf:
                blob = hf.read()
        else:
            blob = ""
        check("raw secret absent", "AAEabcdefghijklmnopqrstuvwxyz" not in blob)

        # voice lock
        calls.clear()
        items = listener.dispatch(msg(owner, "", mid=22, voice={"file_id": "v"}))
        check("voice locked", items == [] and any(c[0] == "sendMessage" for c in calls))

        # zero-token command
        calls.clear()
        items = listener.dispatch(msg(owner, "/menu", mid=23))
        check("/menu zero-token", items == [] and bool(calls))

        # group mention vs unmentioned
        grp = {"id": -1001, "type": "supergroup", "title": "g"}
        check(
            "group unmentioned ignored", listener.dispatch(msg(owner, "hi", chat=grp, mid=24)) == []
        )
        items = listener.dispatch(msg(owner, f"@{tg.BOT_USERNAME} hi", chat=grp, mid=25))
        check("group mention queued", len(items) == 1 and items[0]["type"] == "group")
        check("allowed_chats recorded", tg.chat_ok(-1001))
        check("stranger chat refused by tg guard", not tg.chat_ok(stranger))

        # edited
        items = listener.dispatch(
            {
                "update_id": 9,
                "edited_message": {
                    "message_id": 26,
                    "from": {"id": owner},
                    "chat": {"id": owner, "type": "private"},
                    "text": "corrected",
                },
            }
        )
        check("edit item", bool(items) and items[0]["type"] == "edit")

        # album combine
        a1 = listener.msg_item(
            {
                "message_id": 30,
                "chat": {"id": owner, "type": "private"},
                "photo": [{"file_id": "p1"}],
                "media_group_id": "g1",
                "caption": "cap",
            }
        )
        a2 = listener.msg_item(
            {
                "message_id": 31,
                "chat": {"id": owner, "type": "private"},
                "photo": [{"file_id": "p2"}],
                "media_group_id": "g1",
            }
        )
        listener.ALBUMS.clear()
        listener.album_collect([a1, a2], time.time())
        out2 = listener.album_collect([], time.time() + 2)
        check("album combined", len(out2) == 1 and out2[0]["photos"] == ["p1", "p2"])

        # html_split
        chunks = tg.html_split("<b>" + "واژه " * 3000 + "</b>")
        check("html_split limit", all(tg.visible_len(c) <= tg.TEXT_LIMIT for c in chunks))
        check("html_split balanced", all(c.count("<b>") == c.count("</b>") for c in chunks))
        check("html_split no mid-word", all("واژه" in c for c in chunks))

        # callback limit
        try:
            tg.keyboard([[{"text": "x", "data": "x" * 65}]])
            check("callback >64 rejected", False)
        except ValueError:
            check("callback >64 rejected", True)

        # reminders parse
        ts, rest = tg.parse_when("10m تست")
        check("parse 10m", ts is not None and abs(ts - time.time() - 600) < 5 and rest == "تست")
        ts, rest = tg.parse_when("فردا ساعت ۹ جلسه")
        check("parse fa tomorrow", ts is not None and rest == "جلسه")
        ts, rest = tg.parse_when("۱۸:۳۰ تماس")
        check("parse fa digits", ts is not None and rest == "تماس")

        # stop active vs completed
        listener.queue_items([{"type": None, "chat_id": owner, "message_id": 40, "text": "x"}])
        calls.clear()
        listener.stop_flow(owner, f"{owner}:40")
        check("stop active offers continue", any("ادامه" in str(c[1]) for c in calls))
        check("cancel recorded", tg.is_cancelled(owner, 40))
        calls.clear()
        listener.stop_flow(owner, f"{owner}:999")
        check("stop completed honest", any("تمام شده" in str(c[1]) for c in calls))

        # concurrent pending not clobbered
        listener.queue_items([{"type": None, "chat_id": owner, "message_id": 50, "text": "a"}])
        items = listener.mark_concurrent(
            [{"type": None, "chat_id": owner, "message_id": 51, "text": "b"}]
        )
        check("concurrent tagged", items[0].get("concurrent") is True)
        tg.clear_pending(owner, 50)
        pending = tg.locked_json_read(os.path.join(state, "pending.json"), {})
        check("pending per-task", f"{owner}:50" not in pending)

        # wake_check recent
        listener.touch(listener.LOOP_HB)
        check("wake recent silent", listener.wake_check() is False)

        # settings toggle via callback
        calls.clear()
        listener.dispatch(
            {
                "update_id": 11,
                "callback_query": {
                    "id": "c2",
                    "from": {"id": owner},
                    "data": "set:quiet",
                    "message": {
                        "message_id": 60,
                        "chat": {"id": owner, "type": "private"},
                        "reply_markup": {"inline_keyboard": []},
                    },
                },
            }
        )
        check("settings toggle", tg.settings()["quiet"] is True)
        tg.save_settings({"quiet": False})

        # inline query owner
        calls.clear()
        listener.dispatch(
            {"update_id": 12, "inline_query": {"id": "i2", "from": {"id": owner}, "query": "hi"}}
        )
        check("inline answered", any(c[0] == "answerInlineQuery" for c in calls))
    finally:
        tg.STATE = orig_tg_state
        tg.OWNER_ID = orig_tg_owner
        tg.BOT_USERNAME = orig_tg_bot_user
        tg.BOT_ID = orig_tg_bot_id
        tg.TIMEZONE = orig_tg_tz
        listener.STATE = orig_listener_state
        listener.OWNER = orig_listener_owner
        tg.call = orig_tg_call
        listener.tg.call = orig_tg_call

    return fails


def test_legacy_facade_suite() -> None:
    """Pytest hook for the backward-compatible facade regression suite."""
    assert run_suite() == []


if __name__ == "__main__":
    failures = run_suite()
    print(f"\n{len(failures)} failures")
    sys.exit(1 if failures else 0)
