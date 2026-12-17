#!/usr/bin/env python3
"""Always-on Telegram listener: sole getUpdates consumer, owner-only firewall,
zero-token commands, thinking bubbles, reminders, health/rotation."""
import html, json, os, re, socket, sys, threading, time
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tg

OWNER = tg.OWNER_ID
STATE = tg.STATE
INBOX = os.path.join(STATE, "inbox.jsonl")
INBOX_LOCK = os.path.join(STATE, "inbox.lock")
LOOP_HB = os.path.join(STATE, "loop.heartbeat")
HEARTBEAT = os.path.join(STATE, "listener.heartbeat")
SYNC_BG = os.environ.get("TG_SYNC_BG") == "1"
START_TS = time.time()
ALBUMS = {}          # media_group_id -> {items, ts}
MODES = {}           # chat_id -> {mode, prompt_id, ts} persisted in modes.json
LAST_ERROR = [""]
ALLOWED_UPDATES = ["message", "edited_message", "callback_query", "inline_query",
                   "chosen_inline_result", "message_reaction", "stopped_message_generation"]

SECRET_RE = re.compile(
    r"(\b\d{8,12}:[A-Za-z0-9_-]{30,}\b|\bsk-[A-Za-z0-9_-]{20,}"
    r"|\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{30,}"
    r"|\bglpat-[A-Za-z0-9_-]{20,}|\bhf_[A-Za-z0-9]{20,}|\bAKIA[0-9A-Z]{16}\b"
    r"|\bxox[abprs]-[A-Za-z0-9-]{10,}|\bAIza[A-Za-z0-9_-]{30,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|(?i:(?:password|passwd|pass|رمز\s*عبور|رمز|پسورد)\s*[:=]\s*\S{4,}))")

def touch(path):
    os.makedirs(STATE, exist_ok=True)
    with open(path, "w") as f:
        f.write(str(int(time.time())))

def sd_notify(msg):
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        s.connect("\0" + addr[1:] if addr.startswith("@") else addr)
        s.sendall(msg.encode()); s.close()
    except Exception:
        pass

def drop(u, reason, sid, chat_id=None):
    tg.append_jsonl_locked(os.path.join(STATE, "dropped.log"),
        [{"ts": time.time(), "update_id": u.get("update_id"), "reason": reason,
          "from_id": sid, "chat_id": chat_id}])

def sender_id(u):
    for k in ("message", "callback_query", "inline_query", "chosen_inline_result", "edited_message"):
        if u.get(k):
            return (u[k].get("from") or {}).get("id"), k
    if u.get("message_reaction"):
        return (u["message_reaction"].get("user") or {}).get("id"), "message_reaction"
    if u.get("stopped_message_generation"):
        c = u["stopped_message_generation"].get("chat") or {}
        return (c.get("id") if c.get("type") in (None, "private") else None), "stopped_message_generation"
    return None, None

def send(chat, text, buttons=None, reply_to=None, silent=False):
    payload = {"chat_id": chat, "text": text, "parse_mode": "HTML"}
    if buttons:
        payload["reply_markup"] = tg.keyboard(buttons)
    if reply_to:
        payload["reply_parameters"] = {"message_id": int(reply_to), "allow_sending_without_reply": True}
    if silent:
        payload["disable_notification"] = True
    res = tg.call("sendMessage", payload, _no_log=True)
    if not res.get("ok") and "can't parse entities" in (res.get("description") or ""):
        payload.pop("parse_mode"); payload["text"] = tg._plain(text)
        res = tg.call("sendMessage", payload, _no_log=True)
    return res

def settings_subset():
    s = tg.settings()
    return {k: s.get(k) for k in ("length", "voice_lock", "actions", "suggest", "timer", "stream")}

# ---------- message -> item ----------
def msg_item(m, typ=None):
    chat = m.get("chat") or {}
    item = {"type": typ, "message_id": m.get("message_id"), "chat_id": chat.get("id"),
            "text": m.get("text") or m.get("caption") or "",
            "message_thread_id": m.get("message_thread_id"), "thinking": "bubble"}
    if chat.get("type") in ("group", "supergroup"):
        item["type"] = "group"; item["group_title"] = chat.get("title")
    if m.get("photo"):
        item["photo_file_id"] = m["photo"][-1]["file_id"]
    if m.get("document"):
        d = m["document"]
        item["document"] = {"file_id": d["file_id"], "file_name": d.get("file_name"),
                            "mime_type": d.get("mime_type")}
    if m.get("video"):
        item["video"] = {"file_id": m["video"]["file_id"]}
    if m.get("animation"):
        item["animation_file_id"] = m["animation"]["file_id"]
    if m.get("sticker"):
        item["sticker_emoji"] = m["sticker"].get("emoji")
    for k in ("location", "venue", "contact", "poll"):
        if m.get(k):
            item[k] = m[k]
    rt = m.get("reply_to_message")
    if rt:
        item["reply_to_text"] = rt.get("text") or rt.get("caption") or ""
        item["reply_to_message_id"] = rt.get("message_id")
        if rt.get("photo"):
            item["reply_photo_file_id"] = rt["photo"][-1]["file_id"]
        if rt.get("document"):
            item["reply_document"] = {"file_id": rt["document"]["file_id"],
                                      "file_name": rt["document"].get("file_name")}
    if m.get("quote"):
        item["quoted_part"] = m["quote"].get("text")
    if m.get("forward_origin"):
        item["forwarded_from"] = str(m["forward_origin"])[:200]
    if m.get("media_group_id"):
        item["media_group_id"] = m["media_group_id"]
    return item

def group_invoked(m):
    text = m.get("text") or m.get("caption") or ""
    if f"@{tg.BOT_USERNAME}" in text:
        return True
    rt = m.get("reply_to_message") or {}
    return (rt.get("from") or {}).get("id") == tg.BOT_ID

# ---------- dispatch ----------
def dispatch(u):
    sid, kind = sender_id(u)
    if sid != OWNER:
        chat_id = None
        for k in ("message", "edited_message", "callback_query"):
            if u.get(k):
                chat_id = ((u[k].get("message") or u[k]).get("chat") or {}).get("id")
        drop(u, "not_owner" if sid else "unsupported", sid, chat_id)
        return []
    if kind == "message":
        return handle_message(u["message"])
    if kind == "edited_message":
        m = u["edited_message"]
        if (m.get("chat") or {}).get("type") != "private" and not group_invoked(m):
            return []
        return [msg_item(m, "edit")]
    if kind == "callback_query":
        return handle_callback(u["callback_query"])
    if kind == "inline_query":
        handle_inline_query(u["inline_query"]); return []
    if kind == "chosen_inline_result":
        r = u["chosen_inline_result"]
        return [{"type": "inline", "inline_message_id": r.get("inline_message_id"),
                 "inline_kind": r.get("result_id"), "inline_task": r.get("query"),
                 "chat_id": OWNER, "message_id": None, "text": r.get("query") or ""}]
    if kind == "message_reaction":
        handle_reaction(u["message_reaction"]); return []
    if kind == "stopped_message_generation":
        c = u["stopped_message_generation"].get("chat") or {}
        stop_flow(c.get("id"), None); return []
    return []

def handle_message(m):
    chat = m.get("chat") or {}
    chat_id = chat.get("id")
    text = m.get("text") or ""
    # topic service messages
    if m.get("forum_topic_created") or m.get("forum_topic_edited") or m.get("forum_topic_closed"):
        tg.append_jsonl_locked(os.path.join(STATE, "topics.jsonl"),
            [{"ts": time.time(), "thread": m.get("message_thread_id"), "chat_id": chat_id}])
        return []
    if chat.get("type") in ("group", "supergroup"):
        if not group_invoked(m):
            return []
        tg.locked_json_update(os.path.join(STATE, "allowed_chats.json"),
            lambda c: list({*c, str(chat_id)}), [])
    # secret guard
    if text and SECRET_RE.search(text):
        res = tg.call("deleteMessage", {"chat_id": chat_id, "message_id": m["message_id"]})
        if res.get("ok"):
            send(chat_id, "🗑 حذف شد — اطلاعات محرمانه را فقط از فرم امن وارد کن، هرگز در چت نفرست.")
        else:
            send(chat_id, "⚠️ این پیام حاوی اطلاعات محرمانه است؛ خودت همین حالا حذفش کن و فقط از فرم امن واردش کن.")
        return [{"type": None, "message_id": m["message_id"], "chat_id": chat_id,
                 "text": "[REDACTED-SECRET]", "thinking": "bubble"}]
    # voice lock
    if tg.settings().get("voice_lock") and (m.get("voice") or m.get("audio") or m.get("video_note")):
        send(chat_id, "🔒 ورودی صوتی خاموش است — لطفاً تایپ کن.", reply_to=m["message_id"])
        return []
    # commands
    if text.startswith("/"):
        return handle_command(m, text)
    # mode prompt continuation
    modes = tg.locked_json_read(os.path.join(STATE, "modes.json"), {})
    pending_mode = modes.get(str(chat_id))
    if pending_mode and time.time() - pending_mode.get("ts", 0) < 600:
        tg.locked_json_update(os.path.join(STATE, "modes.json"),
            lambda c: {k: v for k, v in c.items() if k != str(chat_id)}, {})
        if pending_mode.get("prompt_id"):
            tg.call("editMessageText", {"chat_id": chat_id,
                "message_id": pending_mode["prompt_id"],
                "text": "✅ دریافت شد، در حال انجام…", "parse_mode": "HTML"}, _no_log=True)
        item = msg_item(m); item["mode"] = pending_mode["mode"]
        return [item]
    # photo without caption -> quick menu
    if m.get("photo") and not m.get("caption") and chat.get("type") == "private":
        mid = m["message_id"]
        tg.locked_json_update(os.path.join(STATE, "photo_menu.json"),
            lambda c: {**c, str(mid): {"file_id": m["photo"][-1]["file_id"], "ts": time.time()}}, {})
        send(chat_id, "📷 با این عکس چه کار کنم؟", reply_to=mid, buttons=[[
            {"text": "📝 توضیح بده", "data": f"img:desc:{mid}"},
            {"text": "🔤 متن را بخوان", "data": f"img:ocr:{mid}"}],
            [{"text": "🎨 ویرایش کن", "data": f"img:edit:{mid}"},
             {"text": "✨ مشابه بساز", "data": f"img:like:{mid}"}]])
        return []
    # reply with just a time -> reminder
    if m.get("reply_to_message") and text:
        ts, rest = tg.parse_when(text)
        if ts and not rest:
            add_reminder(ts, (m["reply_to_message"].get("text") or "یادآوری")[:200],
                         m["reply_to_message"]["message_id"])
            send(chat_id, "⏰ یادآوری ثبت شد.", reply_to=m["message_id"])
            return []
    return [msg_item(m)]

# ---------- zero-token commands ----------
MENU_BUTTONS = [
    [{"text": "🎨 عکس", "data": "cmd:image"}, {"text": "🎬 ویدیو", "data": "cmd:video"},
     {"text": "💻 کد", "data": "cmd:code"}, {"text": "🔎 جستجو", "data": "cmd:search"}],
    [{"text": "📁 فایل‌ها", "data": "cmd:files"}, {"text": "⭐ ذخیره‌شده‌ها", "data": "cmd:saved"},
     {"text": "⚙️ تنظیمات", "data": "cmd:settings"}],
    [{"text": "📡 وضعیت", "data": "cmd:status"}, {"text": "🩺 عیب‌یابی", "data": "cmd:diag"},
     {"text": "❓ راهنما", "data": "cmd:help"}],
]
HELP_FA = ("<b>راهنما</b>\nپیام بفرست تا Muse با همه ابزارهایش جوابت را بدهد.\n\n"
    "/menu منو · /new گفت‌وگوی تازه · /image /video /code /search حالت‌های ویژه\n"
    "/later 10m متن — یادآوری · /reminders یادآوری‌ها · /settings تنظیمات\n"
    "/files فایل‌های اخیر · /saved ذخیره‌شده‌ها · /find متن — جستجو در تاریخچه\n"
    "/export خروجی HTML · /diag عیب‌یابی · /test خودآزمایی · /cancel توقف")

def mode_prompt(chat_id, mode, label):
    res = send(chat_id, f"{label} — توضیحت را بفرست:", buttons=[[{"text": "❌ لغو", "data": "mode:cancel"}]])
    pid = (res.get("result") or {}).get("message_id")
    tg.locked_json_update(os.path.join(STATE, "modes.json"),
        lambda c: {**c, str(chat_id): {"mode": mode, "prompt_id": pid, "ts": time.time()}}, {})
    return []

def handle_command(m, text):
    chat_id = (m.get("chat") or {}).get("id")
    parts = text.split(None, 1)
    cmd = parts[0].split("@")[0].lower()
    args = parts[1] if len(parts) > 1 else ""
    if cmd in ("/start", "/menu"):
        send(chat_id, "سلام! من <b>Buddy</b> هستم 🤝\nپیامت را بفرست یا از منو انتخاب کن:",
             buttons=MENU_BUTTONS)
        return []
    if cmd == "/help":
        send(chat_id, HELP_FA); return []
    if cmd == "/status" or cmd == "/panel":
        send(chat_id, status_text(), buttons=[[{"text": "🔄 تازه‌سازی", "data": "cmd:status"},
                                              {"text": "🩺 عیب‌یابی", "data": "cmd:diag"}]])
        return []
    if cmd == "/diag":
        send(chat_id, diag_text(), buttons=[[{"text": "🔄 تازه‌سازی", "data": "cmd:diag"}]])
        return []
    if cmd == "/test":
        threading.Thread(target=run_self_test, args=(chat_id,), daemon=True).start()
        return []
    if cmd == "/new":
        tg.append_jsonl_locked(os.path.join(STATE, "history.jsonl"),
            [{"ts": time.time(), "role": "marker", "text": "[new conversation]",
              "thread": m.get("message_thread_id"), "chat_id": chat_id}])
        tg.locked_json_update(os.path.join(STATE, "grants.json"), lambda c: {}, {})
        send(chat_id, "🆕 گفت‌وگوی تازه شروع شد."); return []
    if cmd in ("/image", "/video", "/code", "/search"):
        mode = cmd[1:]
        labels = {"image": "🎨 ساخت عکس", "video": "🎬 ساخت ویدیو",
                  "code": "💻 کدنویسی", "search": "🔎 جستجو"}
        if args:
            item = msg_item(m); item["text"] = args; item["mode"] = mode
            return [item]
        return mode_prompt(chat_id, mode, labels[mode])
    if cmd in ("/summary", "/recap"):
        item = msg_item(m); item["mode"] = cmd[1:]; item["text"] = args or cmd
        return [item]
    if cmd == "/cancel":
        stop_flow(chat_id, None); return []
    if cmd == "/retry":
        hist = tg.read_jsonl(os.path.join(STATE, "history.jsonl"))
        last_user = next((r for r in reversed(hist) if r.get("role") == "user"), None)
        if last_user:
            return [{"type": "action", "action": "regen", "chat_id": chat_id,
                     "message_id": last_user.get("message_id"), "text": last_user.get("text", "")}]
        send(chat_id, "چیزی برای تلاش دوباره نیست."); return []
    if cmd == "/files":
        files = tg.read_jsonl(os.path.join(STATE, "sent_files.jsonl"), 10)
        if not files:
            send(chat_id, "📁 هنوز فایلی ارسال نشده."); return []
        rows = [[{"text": f"📄 {(f.get('name') or 'فایل')[:30]}", "data": f"file:{i}"}]
                for i, f in enumerate(reversed(files))]
        send(chat_id, "📁 فایل‌های اخیر:", buttons=rows); return []
    if cmd == "/history":
        hist = [r for r in tg.read_jsonl(os.path.join(STATE, "history.jsonl"), 40)
                if r.get("role") in ("user", "assistant")][-8:]
        lines = [f"{'🧑' if r['role']=='user' else '🤖'} {html.escape((r.get('text') or '')[:120])}"
                 for r in hist] or ["تاریخچه‌ای نیست."]
        send(chat_id, "<b>🕘 تاریخچه اخیر</b>\n" + "\n".join(lines)); return []
    if cmd == "/settings":
        send(chat_id, "⚙️ <b>تنظیمات</b>", buttons=settings_buttons()); return []
    if cmd == "/topic":
        name = args.strip() or "موضوع تازه"
        res = tg.call("createForumTopic", {"chat_id": chat_id, "name": name})
        if res.get("ok"):
            send(chat_id, f"🗂 موضوع «{html.escape(name)}» ساخته شد.")
        else:
            send(chat_id, "🗂 موضوع‌ها برای این ربات فعال نیستند (از BotFather باید فعال شوند).")
        return []
    if cmd == "/export":
        path = export_history(m.get("message_thread_id"))
        tg.send_media(chat_id, "document", path, caption="📤 <b>خروجی گفت‌وگو</b>")
        return []
    if cmd == "/find":
        return find_history(chat_id, args)
    if cmd in ("/saved", "/bookmark"):
        saved = tg.locked_json_read(os.path.join(STATE, "saved.json"), [])
        if not saved:
            send(chat_id, "⭐ چیزی ذخیره نشده."); return []
        rows = [[{"text": f"⭐ {(s.get('text') or '')[:35]}", "data": f"sv:{i}"},
                 {"text": "🗑", "data": f"svd:{i}"}] for i, s in enumerate(saved[-10:])]
        send(chat_id, "⭐ ذخیره‌شده‌ها:", buttons=rows); return []
    if cmd == "/save":
        if "|" in args:
            name, body = [x.strip() for x in args.split("|", 1)]
            prompts = tg.locked_json_read(os.path.join(STATE, "prompts.json"), [])
            prompts.append({"name": name, "text": body})
            tg.locked_json_update(os.path.join(STATE, "prompts.json"), lambda c: prompts, [])
            send(chat_id, f"📝 قالب «{html.escape(name)}» ذخیره شد.")
        else:
            send(chat_id, "قالب: <code>/save نام | متن</code>")
        return []
    if cmd == "/prompts":
        prompts = tg.locked_json_read(os.path.join(STATE, "prompts.json"), [])
        if not prompts:
            send(chat_id, "📝 قالبی ذخیره نشده. با /save بساز."); return []
        rows = [[{"text": f"📝 {p['name'][:30]}", "data": f"pr:{i}"},
                 {"text": "🗑", "data": f"prd:{i}"}] for i, p in enumerate(prompts)]
        send(chat_id, "📝 قالب‌های آماده:", buttons=rows); return []
    if cmd == "/undo":
        hist = tg.read_jsonl(os.path.join(STATE, "history.jsonl"))
        last = next((r for r in reversed(hist) if r.get("role") == "assistant"
                     and r.get("message_id")), None)
        if last:
            send(chat_id, "↩️ آخرین پاسخ حذف شود؟", buttons=[[
                {"text": "✅ بله", "data": f"undo:{last['message_id']}"},
                {"text": "❌ نه", "data": "undo:0"}]])
        else:
            send(chat_id, "پاسخی برای حذف نیست.")
        return []
    if cmd in ("/later", "/remind"):
        ts, rest = tg.parse_when(args)
        if ts and rest:
            add_reminder(ts, rest, m["message_id"])
            when = datetime.fromtimestamp(ts, ZoneInfo(tg.TIMEZONE)).strftime("%H:%M")
            send(chat_id, f"⏰ یادآوری برای ساعت {when} ثبت شد.")
        else:
            send(chat_id, "قالب: <code>/later 10m متن</code> یا <code>/later فردا ساعت ۹ متن</code>")
        return []
    if cmd == "/reminders":
        rems = tg.locked_json_read(os.path.join(STATE, "reminders.json"), {})
        pending = [r for r in rems.values() if not r.get("done")]
        if not pending:
            send(chat_id, "⏰ یادآوری فعالی نیست."); return []
        rows = []
        for r in sorted(pending, key=lambda x: x["ts"]):
            when = datetime.fromtimestamp(r["ts"], ZoneInfo(tg.TIMEZONE)).strftime("%m/%d %H:%M")
            rows.append([{"text": f"⏰ {when} {r['text'][:30]}", "data": "noop"},
                         {"text": "❌", "data": f"rem:del:{r['id']}"}])
        send(chat_id, "⏰ یادآوری‌ها:", buttons=rows); return []
    send(chat_id, "دستور ناشناخته است. /help را بزن."); return []

def settings_buttons():
    s = tg.settings()
    def on(v): return "✅" if v else "⬜️"
    return [
        [{"text": f"📏 طول پاسخ: {s['length']}", "data": "set:length"}],
        [{"text": f"{on(s['actions'])} دکمه‌های پاسخ", "data": "set:actions"},
         {"text": f"{on(s['suggest'])} پیشنهادها", "data": "set:suggest"}],
        [{"text": f"{on(s['effects'])} افکت پیام", "data": "set:effects"},
         {"text": f"{on(s['timer'])} ⏱ تایمر", "data": "set:timer"}],
        [{"text": f"{on(s['stream'])} ⌨️ تایپ‌نما", "data": "set:stream"},
         {"text": f"{on(s['quiet'])} 🌙 سکوت شبانه", "data": "set:quiet"}],
        [{"text": f"{on(s['anim'])} ایموجی متحرک", "data": "set:anim"},
         {"text": f"{on(s['auto_topic'])} 🗂 موضوع خودکار", "data": "set:auto_topic"}],
        [{"text": "✔️ بستن", "data": "set:close"}],
    ]

def status_text():
    pending = tg.locked_json_read(os.path.join(STATE, "pending.json"), {})
    return (f"📡 <b>وضعیت پل</b>\nربات: @{tg.BOT_USERNAME}\n"
            f"کارهای فعال: {len(pending)}\nشنونده: فعال ✅")

def diag_text():
    def age(p):
        try: return int(time.time() - os.path.getmtime(p))
        except Exception: return -1
    dropped = tg.read_jsonl(os.path.join(STATE, "dropped.log"))
    recent = sum(1 for d in dropped if time.time() - d.get("ts", 0) < 86400)
    inbox_n = 0
    try:
        with open(INBOX) as f: inbox_n = sum(1 for l in f if l.strip())
    except Exception: pass
    pending = tg.locked_json_read(os.path.join(STATE, "pending.json"), {})
    return ("🩺 <b>عیب‌یابی</b>\n"
            f"آپتایم شنونده: {int(time.time()-START_TS)//60} دقیقه · PID {os.getpid()}\n"
            f"ضربان حلقه: {age(LOOP_HB)} ثانیه پیش · ضربان شنونده: {age(HEARTBEAT)} ثانیه پیش\n"
            f"صف ورودی: {inbox_n} · کارهای فعال: {len(pending)}\n"
            f"غریبه‌های ردشده (۲۴ ساعت): {recent}\n"
            f"آخرین خطا: {html.escape(LAST_ERROR[0] or '—')}")

def export_history(thread):
    rows = [r for r in tg.read_jsonl(os.path.join(STATE, "history.jsonl"))
            if r.get("role") in ("user", "assistant")
            and (thread is None or str(r.get("thread")) == str(thread))]
    body = "\n".join(
        f"<div class='{'u' if r['role']=='user' else 'a'}'><b>{'شما' if r['role']=='user' else 'Muse'}</b>"
        f"<p>{html.escape(r.get('text') or '')}</p></div>" for r in rows)
    doc = ("<!doctype html><html lang='fa' dir='rtl'><meta charset='utf-8'>"
           "<title>گفت‌وگو</title><style>body{font-family:sans-serif;max-width:720px;margin:auto;"
           "padding:16px;background:#fff;color:#111}@media(prefers-color-scheme:dark)"
           "{body{background:#111;color:#eee}}.u{background:#e8f0fe}.a{background:#f1f1f1}"
           "@media(prefers-color-scheme:dark){.u{background:#1c2b45}.a{background:#222}}"
           "div{border-radius:12px;padding:10px;margin:8px 0}p{white-space:pre-wrap}</style>"
           + body + "</html>")
    os.makedirs(os.path.join(STATE, "exports"), exist_ok=True)
    path = os.path.join(STATE, "exports", f"chat-{int(time.time())}.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(doc)
    return path

def _norm(s):
    return (s or "").replace("ي", "ی").replace("ك", "ک").lower()

def find_history(chat_id, query):
    if not query.strip():
        send(chat_id, "قالب: <code>/find متن</code>"); return []
    q = _norm(query)
    hits = [r for r in tg.read_jsonl(os.path.join(STATE, "history.jsonl"))
            if q in _norm(r.get("text"))][-8:]
    if not hits:
        send(chat_id, "🔍 چیزی پیدا نشد."); return []
    lines, rows = [], []
    for r in hits:
        lines.append(f"{'🧑' if r.get('role')=='user' else '🤖'} {html.escape((r.get('text') or '')[:100])}")
        if r.get("message_id"):
            rows.append([{"text": "↗️ پرش به پیام", "data": f"jump:{r['message_id']}"}])
    send(chat_id, "<b>🔍 نتایج</b>\n" + "\n".join(lines), buttons=rows or None)
    return []

# ---------- callbacks / inline / reactions / stop ----------
def handle_callback(cb):
    data = cb.get("data") or ""
    msg = cb.get("message") or {}
    chat_id = (msg.get("chat") or {}).get("id", OWNER)
    label = ""
    for row in (msg.get("reply_markup") or {}).get("inline_keyboard", []):
        for b in row:
            if b.get("callback_data") == data:
                label = b.get("text", "")
    tg.call("answerCallbackQuery", {"callback_query_id": cb["id"],
            "text": f"✓ {label}"[:60] if label else "✓"})
    # mark selected on one-shot menus (not persistent rows)
    persistent = data.startswith(("act:", "file:", "stop:", "sug:", "set:", "save:"))
    if not persistent and msg.get("message_id") and label and not label.startswith("✓"):
        rows = []
        for row in (msg.get("reply_markup") or {}).get("inline_keyboard", []):
            rows.append([{"text": ("✓ " + b["text"]) if b.get("callback_data") == data else b["text"],
                          "data": b.get("callback_data", "noop")} if b.get("callback_data")
                         else {"text": b["text"], "url": b.get("url", "https://t.me")} for b in row])
        tg.call("editMessageReplyMarkup", {"chat_id": chat_id,
                "message_id": msg["message_id"], "reply_markup": tg.keyboard(rows)}, _no_log=True)
    if data == "noop":
        return []
    if data.startswith("cmd:"):
        name = data[4:]
        fake = {"chat": {"id": chat_id, "type": "private"}, "message_id": msg.get("message_id"),
                "text": "/" + name}
        return handle_command(fake, "/" + name)
    if data == "mode:cancel":
        tg.locked_json_update(os.path.join(STATE, "modes.json"),
            lambda c: {k: v for k, v in c.items() if k != str(chat_id)}, {})
        tg.call("editMessageText", {"chat_id": chat_id, "message_id": msg.get("message_id"),
                "text": "❌ لغو شد.", "parse_mode": "HTML"}, _no_log=True)
        return []
    if data.startswith("set:"):
        key = data[4:]
        if key == "close":
            tg.call("deleteMessage", {"chat_id": chat_id, "message_id": msg.get("message_id")})
            return []
        s = tg.settings()
        if key == "length":
            order = ["short", "normal", "detailed"]
            tg.save_settings({"length": order[(order.index(s["length"]) + 1) % 3]})
        elif key in s:
            tg.save_settings({key: not s[key]})
        tg.call("editMessageText", {"chat_id": chat_id, "message_id": msg.get("message_id"),
                "text": "⚙️ <b>تنظیمات</b>", "parse_mode": "HTML",
                "reply_markup": tg.keyboard(settings_buttons())}, _no_log=True)
        return []
    if data.startswith("stop:"):
        stop_flow(chat_id, data[5:]); return []
    if data.startswith("act:"):
        _, action, src = data.split(":", 2)
        item = {"type": "action", "action": action, "chat_id": chat_id,
                "message_id": int(src) if src.isdigit() else None,
                "answer_text": msg.get("text") or "", "text": ""}
        if action == "cont":
            item["progress"] = [r for r in tg.read_jsonl(os.path.join(STATE, "progress.jsonl"))
                                if str(r.get("task")) == src][-20:]
        return [item]
    if data.startswith("sug:"):
        sug = tg.locked_json_read(os.path.join(STATE, "suggestions.json"), {})
        rec = sug.get(data[4:])
        if rec:
            return [{"type": None, "chat_id": chat_id, "message_id": msg.get("message_id"),
                     "text": rec["q"], "suggested": True, "thinking": "bubble"}]
        send(chat_id, "این پیشنهاد منقضی شده."); return []
    if data == "save:0":
        saved = tg.locked_json_read(os.path.join(STATE, "saved.json"), [])
        saved.append({"text": msg.get("text") or "", "message_id": msg.get("message_id"),
                      "chat_id": chat_id, "ts": time.time()})
        tg.locked_json_update(os.path.join(STATE, "saved.json"), lambda c: saved[-100:], [])
        send(chat_id, "⭐ ذخیره شد."); return []
    if data.startswith("svd:") or data.startswith("sv:"):
        saved = tg.locked_json_read(os.path.join(STATE, "saved.json"), [])
        idx = int(data.split(":")[1])
        if idx < len(saved):
            if data.startswith("svd:"):
                saved.pop(idx)
                tg.locked_json_update(os.path.join(STATE, "saved.json"), lambda c: saved, [])
                send(chat_id, "🗑 حذف شد.")
            else:
                s = saved[idx]
                if s.get("message_id"):
                    tg.call("copyMessage", {"chat_id": chat_id, "from_chat_id": s.get("chat_id", chat_id),
                            "message_id": s["message_id"]})
                else:
                    send(chat_id, html.escape(s.get("text") or ""))
        return []
    if data.startswith("prd:") or data.startswith("pr:"):
        prompts = tg.locked_json_read(os.path.join(STATE, "prompts.json"), [])
        idx = int(data.split(":")[1])
        if idx < len(prompts):
            if data.startswith("prd:"):
                prompts.pop(idx)
                tg.locked_json_update(os.path.join(STATE, "prompts.json"), lambda c: prompts, [])
                send(chat_id, "🗑 حذف شد."); return []
            return [{"type": None, "chat_id": chat_id, "message_id": msg.get("message_id"),
                     "text": prompts[idx]["text"], "template": prompts[idx]["name"],
                     "thinking": "bubble"}]
        return []
    if data.startswith("file:"):
        files = tg.read_jsonl(os.path.join(STATE, "sent_files.jsonl"), 10)
        idx = int(data[5:])
        rev = list(reversed(files))
        if idx < len(rev):
            f = rev[idx]
            method = {"photo": "sendPhoto", "video": "sendVideo"}.get(f.get("kind"), "sendDocument")
            key = {"sendPhoto": "photo", "sendVideo": "video"}.get(method, "document")
            tg.call(method, {"chat_id": chat_id, key: f["file_id"]})
        return []
    if data.startswith("jump:"):
        send(chat_id, "↗️", reply_to=int(data[5:])); return []
    if data.startswith("undo:"):
        mid = int(data[5:])
        if mid:
            tg.call("deleteMessage", {"chat_id": chat_id, "message_id": mid})
            tg.append_jsonl_locked(os.path.join(STATE, "history.jsonl"),
                [{"ts": time.time(), "role": "marker", "text": f"[undo {mid}]", "chat_id": chat_id}])
            send(chat_id, "↩️ حذف شد.")
        return []
    if data.startswith("img:"):
        _, action, mid = data.split(":", 2)
        menu = tg.locked_json_read(os.path.join(STATE, "photo_menu.json"), {})
        rec = menu.get(mid, {})
        return [{"type": None, "chat_id": chat_id, "message_id": int(mid),
                 "photo_file_id": rec.get("file_id"), "image_action": action,
                 "text": "", "thinking": "bubble"}]
    if data.startswith("rem:"):
        _, act, rid = data.split(":", 2)
        rems = tg.locked_json_read(os.path.join(STATE, "reminders.json"), {})
        if rid in rems:
            if act == "done":
                rems[rid]["done"] = True
            elif act == "snz":
                rems[rid]["ts"] = time.time() + 600; rems[rid]["done"] = False
                rems[rid].pop("delivered", None)
            elif act == "del":
                rems.pop(rid)
            tg.locked_json_update(os.path.join(STATE, "reminders.json"), lambda c: rems, {})
        return []
    if data.startswith("appr:"):
        _, decision, aid = data.split(":", 2)
        approvals = tg.locked_json_read(os.path.join(STATE, "approvals.json"), {})
        rec = approvals.pop(aid, None)
        tg.locked_json_update(os.path.join(STATE, "approvals.json"), lambda c: approvals, {})
        if not rec or rec.get("expires", 0) < time.time():
            send(chat_id, "این درخواست تأیید منقضی شده."); return []
        if decision == "session":
            tg.locked_json_update(os.path.join(STATE, "grants.json"),
                lambda c: {**c, rec["category"]: time.time() + 86400}, {})
        return [{"type": "approval", "decision": decision, "title": rec["title"],
                 "plan": rec["plan"], "category": rec["category"], "chat_id": chat_id,
                 "message_id": rec.get("reply_to"), "text": ""}]
    if data.startswith("cred_done:"):
        return [{"type": "button", "button_data": data, "button_label": label,
                 "chat_id": chat_id, "message_id": msg.get("message_id"), "text": ""}]
    if data.startswith("cron_cancel:") or data.startswith("pick:"):
        return [{"type": "button", "button_data": data, "button_label": label,
                 "chat_id": chat_id, "message_id": msg.get("message_id"),
                 "buttons_message_text": msg.get("text") or "", "text": ""}]
    send(chat_id, "این دکمه دیگر فعال نیست.")
    return []

def handle_inline_query(q):
    query = q.get("query") or ""
    options = [("ask", "🧠 بپرس"), ("tr", "🌐 ترجمه"), ("rw", "✍️ بازنویسی"), ("srch", "🔎 جستجو")]
    results = []
    for rid, title in options:
        results.append({"type": "article", "id": rid, "title": title,
                        "description": query[:80],
                        "input_message_content": {"message_text": "🧠 در حال فکر کردن…"},
                        "reply_markup": tg.keyboard([[{"text": "⏹ توقف", "data": "noop"}]])})
    tg.call("answerInlineQuery", {"inline_query_id": q["id"], "results": results,
            "cache_time": 0, "is_personal": True})

def handle_reaction(r):
    chat_id = (r.get("chat") or {}).get("id")
    new = r.get("new_reaction") or []
    emojis = [x.get("emoji") for x in new if x.get("type") == "emoji"]
    tg.append_jsonl_locked(os.path.join(STATE, "history.jsonl"),
        [{"ts": time.time(), "role": "reaction", "text": " ".join(emojis),
          "chat_id": chat_id, "message_id": r.get("message_id")}])
    if "👎" in emojis and chat_id == OWNER:
        send(chat_id, "متأسفم که خوب نبود. چه کار کنم؟", buttons=[[
            {"text": "🔄 دوباره تلاش کن", "data": f"act:regen:{r.get('message_id')}"},
            {"text": "📖 بیشتر توضیح بده", "data": f"act:long:{r.get('message_id')}"}]])

def stop_flow(chat_id, key):
    pending = tg.locked_json_read(os.path.join(STATE, "pending.json"), {})
    if key is None:
        keys = [k for k in pending if k.startswith(f"{chat_id}:")]
        key = keys[-1] if keys else None
    if not key:
        send(chat_id, "✅ کار فعالی برای توقف نیست."); return
    src = key.split(":")[-1]
    was_active = key in pending
    tg.locked_json_update(os.path.join(STATE, "cancel.json"),
        lambda c: {**c, key: time.time()}, {})
    tg.locked_json_update(os.path.join(STATE, "thinking.json"),
        lambda c: {k: ({**v, "done": True} if k == key else v) for k, v in c.items()}, {})
    tg.clear_pending(chat_id, src)
    if was_active:
        send(chat_id, "⏹ متوقف شد — کار ناتمام ماند.", buttons=[[
            {"text": "▶️ ادامه بده", "data": f"act:cont:{src}"},
            {"text": "🔄 از اول", "data": f"act:regen:{src}"}]])
    else:
        send(chat_id, "✅ آن کار قبلاً تمام شده بود.")

# ---------- reminders ----------
def add_reminder(ts, text, reply_to=None):
    rid = str(int(time.time() * 1000))
    rec = {"id": rid, "ts": ts, "text": text, "reply_to": reply_to, "done": False}
    tg.locked_json_update(os.path.join(STATE, "reminders.json"),
                          lambda c: {**c, rid: rec}, {})
    return rid

def reminders_tick(now):
    rems = tg.locked_json_read(os.path.join(STATE, "reminders.json"), {})
    changed = False
    for rid, r in list(rems.items()):
        if r.get("done") or r.get("delivered"):
            continue
        if r["ts"] <= now:
            late = " (کمی دیر شد؛ Muse خواب بود)" if now - r["ts"] > 300 else ""
            res = send(OWNER, f"⏰ <b>یادآوری:</b> {html.escape(r['text'])}{late}",
                       reply_to=r.get("reply_to"), buttons=[[
                           {"text": "✅ انجام شد", "data": f"rem:done:{rid}"},
                           {"text": "⏰ ۱۰ دقیقه دیگر", "data": f"rem:snz:{rid}"}]])
            if res.get("ok"):
                r["delivered"] = now
            else:
                r["ts"] = now + 30
            changed = True
    if changed:
        tg.locked_json_update(os.path.join(STATE, "reminders.json"), lambda c: rems, {})

# ---------- thinking / health / rotation ----------
PHASES = [(0, "🧠 در حال فکر کردن"), (7, "🔎 در حال بررسی"),
          (20, "✍️ در حال نوشتن"), (60, "⚙️ هنوز در حال کار")]
def _thinker():
    while True:
        try:
            th = tg.locked_json_read(os.path.join(STATE, "thinking.json"), {})
            now = time.time()
            for key, rec in list(th.items()):
                if rec.get("done") or not rec.get("bubble_id"):
                    continue
                elapsed = now - rec.get("start", now)
                if elapsed > 600:
                    tg.call("editMessageText", {"chat_id": rec["chat_id"],
                        "message_id": rec["bubble_id"],
                        "text": "⚙️ هنوز در حال کارم — نتیجه را وقتی آماده شد می‌فرستم.",
                        "parse_mode": "HTML"}, _no_log=True)
                    tg.locked_json_update(os.path.join(STATE, "thinking.json"),
                        lambda c: {k: ({**v, "done": True} if k == key else v)
                                   for k, v in c.items()}, {})
                    continue
                if now - rec.get("last_edit", 0) < 3.5:
                    continue
                label = rec.get("phase") or [p for t, p in PHASES if elapsed >= t][-1]
                dots = "." * (1 + int(now) % 3)
                tg.call("editMessageText", {"chat_id": rec["chat_id"],
                    "message_id": rec["bubble_id"], "text": f"{label}{dots}",
                    "parse_mode": "HTML",
                    "reply_markup": tg.keyboard([[{"text": "⏹ توقف", "data": f"stop:{key}"}]])},
                    _no_log=True)
                tg.locked_json_update(os.path.join(STATE, "thinking.json"),
                    lambda c: {k: ({**v, "last_edit": now} if k == key else v)
                               for k, v in c.items()}, {})
        except Exception as e:
            LAST_ERROR[0] = str(e)[:200]
        time.sleep(1.5)

def start_thinking(item):
    chat_id, mid = item.get("chat_id"), item.get("message_id")
    if not mid:
        return
    key = tg.task_key(chat_id, mid)
    res = send(chat_id, "🧠 در حال فکر کردن…", reply_to=mid, silent=True,
               buttons=[[{"text": "⏹ توقف", "data": f"stop:{key}"}]])
    bubble = (res.get("result") or {}).get("message_id")
    tg.locked_json_update(os.path.join(STATE, "thinking.json"),
        lambda c: {**c, key: {"chat_id": chat_id, "bubble_id": bubble,
                              "start": time.time(), "done": False}}, {})

def _health():
    last_rotate = 0; last_typing = 0
    while True:
        try:
            now = time.time()
            try:
                hb_age = now - os.path.getmtime(LOOP_HB)
            except Exception:
                hb_age = 999
            if hb_age < 90:
                sd_notify("WATCHDOG=1"); touch(HEARTBEAT)
            # expire approvals
            approvals = tg.locked_json_read(os.path.join(STATE, "approvals.json"), {})
            live = {k: v for k, v in approvals.items() if v.get("expires", 0) > now}
            if len(live) != len(approvals):
                tg.locked_json_update(os.path.join(STATE, "approvals.json"), lambda c: live, {})
            reminders_tick(now)
            # permission nudge
            pending = tg.locked_json_read(os.path.join(STATE, "pending.json"), {})
            nudged = tg.locked_json_read(os.path.join(STATE, "nudged.json"), [])
            try:
                last_send = float(open(os.path.join(STATE, "last_send")).read())
            except Exception:
                last_send = 0
            for key, start in pending.items():
                age = now - start
                if 60 <= age <= 900 and last_send < start and key not in nudged:
                    send(OWNER, "⚙️ هنوز در حال کارم — اگر Muse کارت «Allow» نشان داد، "
                                "لطفاً در اپ Muse تأییدش کن.")
                    nudged.append(key)
                    tg.locked_json_update(os.path.join(STATE, "nudged.json"),
                                          lambda c: nudged[-100:], [])
            if now - last_rotate > 600:
                last_rotate = now; rotate_state(now)
            fresh = [k for k, s in pending.items() if now - s < 600]
            if fresh and now - last_typing >= 4:
                last_typing = now
                tg.call("sendChatAction", {"chat_id": OWNER, "action": "typing"})
        except Exception as e:
            LAST_ERROR[0] = str(e)[:200]
        time.sleep(3)

def rotate_state(now):
    caps = {"history.jsonl": 4000, "inbox.archive.jsonl": 3000, "sent_msgs.jsonl": 3000,
            "progress.jsonl": 400, "dropped.log": 2000, "threads.jsonl": 6000,
            "sent_files.jsonl": 500}
    for name, cap in caps.items():
        path = os.path.join(STATE, name)
        try:
            with open(path, encoding="utf-8") as f:
                lines = f.readlines()
            if len(lines) > cap * 1.2:
                if name == "history.jsonl":
                    import gzip
                    with gzip.open(path + ".old.gz", "ab") as gz:
                        gz.writelines([l.encode() for l in lines[:-cap]])
                with open(path + ".lock", "a+") as lf:
                    import fcntl; fcntl.flock(lf, fcntl.LOCK_EX)
                    with open(path, "w", encoding="utf-8") as f:
                        f.writelines(lines[-cap:])
        except Exception:
            pass
    exp = os.path.join(STATE, "exports")
    try:
        for fn in os.listdir(exp):
            p = os.path.join(exp, fn)
            if now - os.path.getmtime(p) > 7 * 86400:
                os.remove(p)
    except Exception:
        pass

def wake_check():
    try:
        gap = time.time() - os.path.getmtime(LOOP_HB)
    except Exception:
        return False
    if gap <= 600:
        return False
    try:
        if os.path.getsize(INBOX) > 0:
            return False
    except Exception:
        pass
    pending = tg.locked_json_read(os.path.join(STATE, "pending.json"), {})
    # task started shortly before sleep (heartbeat mtime approx sleep start)
    sleep_start = time.time() - gap
    if any(sleep_start - s < 900 for s in pending.values()):
        tg.append_jsonl_locked(INBOX, [{"type": "resume", "chat_id": OWNER,
            "message_id": None, "text": "continue unfinished task"}], lock_path=INBOX_LOCK)
        return False
    return True

def album_collect(items, now):
    out, ready = [], []
    for it in items:
        gid = it.get("media_group_id")
        if gid:
            ALBUMS.setdefault(gid, {"items": [], "ts": now})["items"].append(it)
        else:
            out.append(it)
    for gid in list(ALBUMS):
        if now - ALBUMS[gid]["ts"] >= 1.2:
            group = ALBUMS.pop(gid)["items"]
            base = dict(group[0])
            base["photos"] = [g["photo_file_id"] for g in group if g.get("photo_file_id")]
            base["documents"] = [g["document"] for g in group if g.get("document")]
            base["videos"] = [g["video"] for g in group if g.get("video")]
            base["text"] = next((g["text"] for g in group if g.get("text")), "")
            ready.append(base)
    return out + ready

def mark_concurrent(items):
    pending = tg.locked_json_read(os.path.join(STATE, "pending.json"), {})
    fresh = {k: v for k, v in pending.items() if time.time() - v < 600}
    if fresh:
        hist = tg.read_jsonl(os.path.join(STATE, "history.jsonl"))
        for it in items:
            it["concurrent"] = True
            it["active_task_id"] = list(fresh)[-1]
    return items

def queue_items(items):
    if not items:
        return
    items = mark_concurrent(items)
    for it in items:
        it["prefs"] = settings_subset()
    tg.append_jsonl_locked(INBOX, items, lock_path=INBOX_LOCK)
    def add_pending(cur):
        for it in items:
            if it.get("message_id"):
                cur[tg.task_key(it["chat_id"], it["message_id"])] = time.time()
        return cur
    tg.locked_json_update(os.path.join(STATE, "pending.json"), add_pending, {})
    hist = [{"ts": time.time(), "role": "user", "text": it.get("text") or "",
             "thread": it.get("message_thread_id"), "chat_id": it.get("chat_id"),
             "message_id": it.get("message_id")} for it in items
            if it.get("type") in (None, "group", "edit") and it.get("text")]
    if hist:
        tg.append_jsonl_locked(os.path.join(STATE, "history.jsonl"), hist)
    def feedback():
        for it in items:
            if it.get("message_id") and it.get("chat_id"):
                tg.call("setMessageReaction", {"chat_id": it["chat_id"],
                        "message_id": it["message_id"],
                        "reaction": [{"type": "emoji", "emoji": "👀"}]})
                start_thinking(it)
                tg.call("sendChatAction", {"chat_id": it["chat_id"], "action": "typing"})
    if SYNC_BG:
        feedback()
    else:
        threading.Thread(target=feedback, daemon=True).start()

def run_self_test(chat_id):
    results = []
    def check(name, fn):
        try:
            ok = bool(fn()); results.append((name, ok))
        except Exception:
            results.append((name, False))
    status = send(chat_id, "🧪 در حال خودآزمایی…")
    sid = (status.get("result") or {}).get("message_id")
    check("getMe", lambda: tg.call("getMe", {}).get("ok"))
    tmp = []
    def _send():
        r = send(chat_id, "🧪 تست ارسال"); tmp.append((r.get("result") or {}).get("message_id"))
        return r.get("ok")
    check("send", _send)
    check("edit", lambda: tg.call("editMessageText", {"chat_id": chat_id,
          "message_id": tmp[0], "text": "🧪 تست ویرایش", "parse_mode": "HTML"},
          _no_log=True).get("ok"))
    check("reaction", lambda: tg.call("setMessageReaction", {"chat_id": chat_id,
          "message_id": tmp[0], "reaction": [{"type": "emoji", "emoji": "👌"}]}).get("ok"))
    check("typing", lambda: tg.call("sendChatAction",
          {"chat_id": chat_id, "action": "typing"}).get("ok"))
    check("html fallback", lambda: tg.send_text(chat_id, "<b>خراب", no_log=True,
          no_thinking=True).get("ok"))
    check("html_split", lambda: all(tg.visible_len(c) <= tg.TEXT_LIMIT
          for c in tg.html_split("<b>" + "واژه " * 2000 + "</b>")))
    check("heartbeat", lambda: time.time() - os.path.getmtime(LOOP_HB) < 90)
    for mid in tmp:
        if mid:
            tg.call("deleteMessage", {"chat_id": chat_id, "message_id": mid})
    passed = sum(1 for _, ok in results if ok)
    lines = "\n".join(f"{'✅' if ok else '❌'} {n}" for n, ok in results)
    tg.call("editMessageText", {"chat_id": chat_id, "message_id": sid,
            "text": f"🧪 <b>{passed} / {len(results)} قبول</b>\n"
                    f"<blockquote expandable>{lines}</blockquote>",
            "parse_mode": "HTML",
            "reply_markup": tg.keyboard([[{"text": "🔄 اجرای دوباره", "data": "cmd:test"}]])},
            _no_log=True)

def read_offset():
    try:
        return int(open(os.path.join(STATE, "offset")).read())
    except Exception:
        return 0

def write_offset(v):
    tmp = os.path.join(STATE, f"offset.tmp.{os.getpid()}")
    with open(tmp, "w") as f:
        f.write(str(v))
    os.replace(tmp, os.path.join(STATE, "offset"))

def main():
    os.makedirs(STATE, exist_ok=True)
    notice_due = wake_check()
    touch(LOOP_HB)
    threading.Thread(target=_health, daemon=True).start()
    threading.Thread(target=_thinker, daemon=True).start()
    sd_notify("READY=1")
    tg.call("deleteWebhook", {"drop_pending_updates": False})
    backoff = 1
    while True:
        touch(LOOP_HB)
        timeout = 0 if notice_due else (1 if ALBUMS else 50)
        resp = tg.call("getUpdates", {"timeout": timeout,
                       "allowed_updates": ALLOWED_UPDATES, "offset": read_offset()},
                       timeout=65)
        if not resp.get("ok"):
            LAST_ERROR[0] = (resp.get("description") or "getUpdates failed")[:200]
            time.sleep(30 if resp.get("error_code") == 401 else backoff)
            backoff = min(backoff * 2, 30)
            continue
        backoff = 1
        updates = resp.get("result") or []
        if notice_due:
            notice_due = False
            owner_updates = [u for u in updates if sender_id(u)[0] == OWNER]
            if not owner_updates:
                send(OWNER, "🟢 بیدارم و آماده‌ام.")
        items = []
        for u in updates:
            try:
                items += dispatch(u)
            except Exception as e:
                LAST_ERROR[0] = str(e)[:200]
        items = album_collect(items, time.time())
        queue_items(items)
        if updates:
            write_offset(max(u["update_id"] for u in updates) + 1)

if __name__ == "__main__":
    main()
