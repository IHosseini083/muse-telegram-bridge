#!/usr/bin/env python3
"""Offline tests: stranger firewall (0 API calls), owner flows, html_split, reminders."""
import os, sys, tempfile, time, json
STATE = tempfile.mkdtemp(prefix="tg-test-")
os.environ["TG_STATE"] = STATE
os.environ["TG_SYNC_BG"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bin"))
import tg, listener
tg.STATE = STATE; listener.STATE = STATE
listener.INBOX = os.path.join(STATE, "inbox.jsonl")
listener.INBOX_LOCK = listener.INBOX + ".lock"
listener.LOOP_HB = os.path.join(STATE, "loop.heartbeat")
listener.HEARTBEAT = os.path.join(STATE, "listener.heartbeat")

CALLS = []
def fake_call(method, payload=None, timeout=40, _no_log=False):
    CALLS.append((method, payload or {}))
    if method == "sendMessage":
        return {"ok": True, "result": {"message_id": 9000 + len(CALLS),
                "chat": {"id": (payload or {}).get("chat_id")}, "text": (payload or {}).get("text", "")}}
    return {"ok": True, "result": True}
tg.call = fake_call
listener.tg.call = fake_call

FAILS = []
def check(name, cond):
    print(("PASS " if cond else "FAIL ") + name)
    if not cond:
        FAILS.append(name)

OWNER, STRANGER = tg.OWNER_ID, 111222333
def msg(uid, text="hi", chat=None, mid=10, **kw):
    m = {"message_id": mid, "from": {"id": uid},
         "chat": chat or {"id": uid, "type": "private"}, "text": text}
    m.update(kw); return {"update_id": mid, "message": m}

# --- stranger firewall: every update type -> 0 calls, 0 items ---
stranger_updates = [
    msg(STRANGER), msg(STRANGER, "/menu"), msg(STRANGER, "123456789:AAEabcdefghijklmnopqrstuvwxyz0123"),
    msg(STRANGER, "", voice={"file_id": "v"}),
    {"update_id": 1, "edited_message": {"message_id": 5, "from": {"id": STRANGER},
     "chat": {"id": STRANGER, "type": "private"}, "text": "x"}},
    {"update_id": 2, "callback_query": {"id": "c", "from": {"id": STRANGER}, "data": "cmd:menu",
     "message": {"message_id": 5, "chat": {"id": STRANGER, "type": "private"}}}},
    {"update_id": 3, "inline_query": {"id": "i", "from": {"id": STRANGER}, "query": "x"}},
    {"update_id": 4, "chosen_inline_result": {"result_id": "ask", "from": {"id": STRANGER},
     "query": "x", "inline_message_id": "im"}},
    {"update_id": 5, "message_reaction": {"chat": {"id": STRANGER, "type": "private"},
     "message_id": 5, "user": {"id": STRANGER}, "new_reaction": [{"type": "emoji", "emoji": "👎"}]}},
    {"update_id": 6, "channel_post": {"message_id": 5, "chat": {"id": -100, "type": "channel"},
     "text": "x"}},
    msg(STRANGER, "@<YOUR_BOT> hi", chat={"id": -1001, "type": "supergroup", "title": "g"}),
]
for i, u in enumerate(stranger_updates):
    CALLS.clear()
    items = listener.dispatch(u)
    check(f"stranger[{i}] zero calls/items", items == [] and CALLS == [])
dropped = tg.read_jsonl(os.path.join(STATE, "dropped.log"))
check("dropped.log ids only", dropped and all("text" not in d for d in dropped))

# --- owner core ---
CALLS.clear()
items = listener.dispatch(msg(OWNER, "سلام", mid=20))
check("owner text queued", len(items) == 1 and items[0]["text"] == "سلام")
listener.queue_items(items)
hist = tg.read_jsonl(os.path.join(STATE, "history.jsonl"))
check("owner history logged", any(r.get("role") == "user" and r.get("text") == "سلام" for r in hist))
check("reaction+thinking sent", any(c[0] == "setMessageReaction" for c in CALLS))

# secret guard
CALLS.clear()
items = listener.dispatch(msg(OWNER, "token 123456789:AAEabcdefghijklmnopqrstuvwxyz0123", mid=21))
check("secret redacted stub", items and items[0]["text"] == "[REDACTED-SECRET]")
check("secret deleteMessage", any(c[0] == "deleteMessage" for c in CALLS))
blob = open(os.path.join(STATE, "history.jsonl")).read() if os.path.exists(os.path.join(STATE, "history.jsonl")) else ""
check("raw secret absent", "AAEabcdefghijklmnopqrstuvwxyz" not in blob)

# voice lock
CALLS.clear()
items = listener.dispatch(msg(OWNER, "", mid=22, voice={"file_id": "v"}))
check("voice locked", items == [] and any(c[0] == "sendMessage" for c in CALLS))

# zero-token command
CALLS.clear()
items = listener.dispatch(msg(OWNER, "/menu", mid=23))
check("/menu zero-token", items == [] and CALLS)

# group mention vs unmentioned
g = {"id": -1001, "type": "supergroup", "title": "g"}
check("group unmentioned ignored", listener.dispatch(msg(OWNER, "hi", chat=g, mid=24)) == [])
items = listener.dispatch(msg(OWNER, "@<YOUR_BOT> hi", chat=g, mid=25))
check("group mention queued", len(items) == 1 and items[0]["type"] == "group")
check("allowed_chats recorded", tg.chat_ok(-1001))
check("stranger chat refused by tg guard", not tg.chat_ok(STRANGER))

# edited
items = listener.dispatch({"update_id": 9, "edited_message": {
    "message_id": 26, "from": {"id": OWNER}, "chat": {"id": OWNER, "type": "private"},
    "text": "corrected"}})
check("edit item", items and items[0]["type"] == "edit")

# album combine
a1 = listener.msg_item({"message_id": 30, "chat": {"id": OWNER, "type": "private"},
                        "photo": [{"file_id": "p1"}], "media_group_id": "g1", "caption": "cap"})
a2 = listener.msg_item({"message_id": 31, "chat": {"id": OWNER, "type": "private"},
                        "photo": [{"file_id": "p2"}], "media_group_id": "g1"})
listener.ALBUMS.clear()
out = listener.album_collect([a1, a2], time.time())
out2 = listener.album_collect([], time.time() + 2)
check("album combined", len(out2) == 1 and out2[0]["photos"] == ["p1", "p2"])

# html_split
chunks = tg.html_split("<b>" + "واژه " * 3000 + "</b>")
check("html_split limit", all(tg.visible_len(c) <= tg.TEXT_LIMIT for c in chunks))
check("html_split balanced", all(c.count("<b>") == c.count("</b>") for c in chunks))
check("html_split no mid-word", all("واژه" in c for c in chunks))

# callback limit
try:
    tg.keyboard([[{"text": "x", "data": "x" * 65}]]); check("callback >64 rejected", False)
except ValueError:
    check("callback >64 rejected", True)

# reminders parse
ts, rest = tg.parse_when("10m تست")
check("parse 10m", ts and abs(ts - time.time() - 600) < 5 and rest == "تست")
ts, rest = tg.parse_when("فردا ساعت ۹ جلسه")
check("parse fa tomorrow", ts and rest == "جلسه")
ts, rest = tg.parse_when("۱۸:۳۰ تماس")
check("parse fa digits", ts is not None and rest == "تماس")

# stop active vs completed
listener.queue_items([{"type": None, "chat_id": OWNER, "message_id": 40, "text": "x"}])
CALLS.clear(); listener.stop_flow(OWNER, f"{OWNER}:40")
check("stop active offers continue", any("ادامه" in str(c[1]) for c in CALLS))
check("cancel recorded", tg.is_cancelled(OWNER, 40))
CALLS.clear(); listener.stop_flow(OWNER, f"{OWNER}:999")
check("stop completed honest", any("تمام شده" in str(c[1]) for c in CALLS))

# concurrent pending not clobbered
listener.queue_items([{"type": None, "chat_id": OWNER, "message_id": 50, "text": "a"}])
items = listener.mark_concurrent([{"type": None, "chat_id": OWNER, "message_id": 51, "text": "b"}])
check("concurrent tagged", items[0].get("concurrent") is True)
tg.clear_pending(OWNER, 50)
pending = tg.locked_json_read(os.path.join(STATE, "pending.json"), {})
check("pending per-task", f"{OWNER}:50" not in pending)

# wake_check recent
listener.touch(listener.LOOP_HB)
check("wake recent silent", listener.wake_check() is False)

# settings toggle via callback
CALLS.clear()
listener.dispatch({"update_id": 11, "callback_query": {"id": "c2", "from": {"id": OWNER},
    "data": "set:quiet", "message": {"message_id": 60, "chat": {"id": OWNER, "type": "private"},
    "reply_markup": {"inline_keyboard": []}}}})
check("settings toggle", tg.settings()["quiet"] is True)
tg.save_settings({"quiet": False})

# inline query owner
CALLS.clear()
listener.dispatch({"update_id": 12, "inline_query": {"id": "i2", "from": {"id": OWNER}, "query": "hi"}})
check("inline answered", any(c[0] == "answerInlineQuery" for c in CALLS))

print(f"\n{len(FAILS)} failures")
sys.exit(1 if FAILS else 0)
