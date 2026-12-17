#!/usr/bin/env python3
"""Single gateway to Telegram Bot API + shared state utilities.
Owner-only bridge: refuses any chat other than OWNER_ID or owner-invoked groups.
Token never touches disk: surrogate from dynamic_credentials, swapped at egress.
"""
import argparse, fcntl, html, json, os, re, sys, time, urllib.request, urllib.error
from datetime import datetime
from zoneinfo import ZoneInfo

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
try:
    from dynamic_credentials import dynamic_credential_entry, read_json_response
except Exception:  # offline tests monkeypatch call()
    dynamic_credential_entry = read_json_response = None

OWNER_ID = 0
BOT_USERNAME = "<YOUR_BOT>"
BOT_ID = 0
TIMEZONE = "Asia/Tehran"
HOST = "api.telegram.org"
CRED = "custom.telegram-bot"
STATE = os.path.expanduser(os.environ.get("TG_STATE", "~/hooks/state/telegram"))
CLI_MODE = False  # set True in main(); listener import must not touch last_send

TEXT_LIMIT = 3900
CAPTION_LIMIT = 1024
CALLBACK_LIMIT = 64

DEFAULT_SETTINGS = {"length": "normal", "anim": True, "actions": True, "effects": True,
                    "suggest": True, "timer": True, "stream": True, "quiet": False,
                    "quiet_from": "23:00", "quiet_to": "07:30", "timezone": TIMEZONE,
                    "auto_topic": False, "voice_lock": True}

EFFECTS = {"celebrate": "5046509860389126442", "fire": "5104841245755180586",
           "like": "5107584321108051014", "heart": "5159385139981059251"}

# ---------- locked state helpers ----------
def _ensure_state():
    os.makedirs(STATE, exist_ok=True)

def locked_json_read(path, default):
    _ensure_state()
    try:
        with open(path + ".lock", "a+") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX)
            try:
                with open(path, encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return default() if callable(default) else default
    except Exception:
        return default() if callable(default) else default

def locked_json_update(path, fn, default):
    _ensure_state()
    with open(path + ".lock", "a+") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            with open(path, encoding="utf-8") as f:
                cur = json.load(f)
        except Exception:
            cur = default() if callable(default) else default
        new = fn(cur)
        tmp = f"{path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(new, f, ensure_ascii=False)
        os.replace(tmp, path)
        return new

def append_jsonl_locked(path, records, lock_path=None):
    if not records:
        return
    _ensure_state()
    with open(lock_path or (path + ".lock"), "a+") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        with open(path, "a", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
            f.flush(); os.fsync(f.fileno())

def read_jsonl(path, limit=None):
    try:
        with open(path, encoding="utf-8") as f:
            rows = [json.loads(l) for l in f if l.strip()]
    except Exception:
        return []
    return rows[-limit:] if limit else rows

def settings():
    s = dict(DEFAULT_SETTINGS)
    s.update(locked_json_read(os.path.join(STATE, "settings.json"), {}))
    return s

def save_settings(patch):
    def fn(cur):
        cur = dict(DEFAULT_SETTINGS); cur.update(cur if isinstance(cur, dict) else {})
        cur.update(patch); return cur
    # merge over stored
    stored = locked_json_read(os.path.join(STATE, "settings.json"), {})
    stored.update(patch)
    return locked_json_update(os.path.join(STATE, "settings.json"), lambda c: stored, {})

def chat_ok(chat):
    try:
        if int(chat) == OWNER_ID:
            return True
    except Exception:
        pass
    allowed = locked_json_read(os.path.join(STATE, "allowed_chats.json"), [])
    return str(chat) in [str(x) for x in allowed]

def task_key(chat_id, message_id):
    return f"{chat_id}:{message_id}"

# ---------- transport ----------
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        raise RuntimeError("redirect refused")

def _url(method, file=False):
    entry = dynamic_credential_entry(CRED)
    return f"https://{HOST}/{'file/' if file else ''}bot{str(entry['surrogate']).strip()}/{method}"

def _raw_call(method, payload, timeout=40):
    data = json.dumps(payload or {}).encode()
    req = urllib.request.Request(_url(method), data=data,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=timeout) as r:
            return read_json_response(r)
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:
            return {"ok": False, "error_code": e.code, "description": str(e)}
    except Exception as e:
        return {"ok": False, "description": f"{type(e).__name__}: {e}"}

def _quiet_now():
    s = settings()
    if not s.get("quiet"):
        return False
    try:
        now = datetime.now(ZoneInfo(s.get("timezone", TIMEZONE))).strftime("%H:%M")
        a, b = s["quiet_from"], s["quiet_to"]
        return a <= now < b if a < b else (now >= a or now < b)
    except Exception:
        return False

SEND_METHODS = {"sendMessage", "sendPhoto", "sendVideo", "sendAnimation", "sendDocument",
                "sendMediaGroup", "sendPoll", "copyMessage", "forwardMessage"}

def call(method, payload=None, timeout=40, _no_log=False):
    payload = dict(payload or {})
    if method != "getChat":
        for key in ("chat_id", "from_chat_id"):
            if key in payload and not chat_ok(payload[key]):
                return {"ok": False, "description": f"{key} not allowed (owner-only bridge)"}
    if method in SEND_METHODS and str(payload.get("chat_id")) == str(OWNER_ID):
        if _quiet_now() and "disable_notification" not in payload:
            payload["disable_notification"] = True
    res = _raw_call(method, payload, timeout)
    if CLI_MODE and not res.get("ok") and (res.get("parameters") or {}).get("retry_after"):
        for _ in range(2):
            time.sleep(min(int(res["parameters"]["retry_after"]), 30))
            res = _raw_call(method, payload, timeout)
            if res.get("ok"):
                break
    _after(method, payload, res, _no_log)
    return res

def _plain(html_text):
    t = re.sub(r"<br\s*/?>", "\n", html_text or "")
    t = re.sub(r"<[^>]+>", "", t)
    return html.unescape(t).strip()

def _after(method, payload, res, no_log=False):
    if not res.get("ok"):
        return
    result = res.get("result")
    msgs = result if isinstance(result, list) else ([result] if isinstance(result, dict) else [])
    sent, hist = [], []
    for m in msgs:
        if not isinstance(m, dict) or "message_id" not in m:
            continue
        chat_id = (m.get("chat") or {}).get("id", payload.get("chat_id"))
        sent.append({"ts": time.time(), "chat_id": chat_id, "message_id": m["message_id"],
                     "thread": m.get("message_thread_id")})
        if CLI_MODE and not no_log and method in SEND_METHODS | {"editMessageText"}:
            text = m.get("text") or m.get("caption") or payload.get("text") or payload.get("caption") or ""
            if text:
                hist.append({"ts": time.time(), "role": "assistant", "text": _plain(text),
                             "thread": m.get("message_thread_id"), "chat_id": chat_id,
                             "message_id": m["message_id"]})
        if m.get("document") or m.get("photo") or m.get("video"):
            fid = None; kind = None
            for k in ("document", "video", "animation"):
                if m.get(k):
                    fid, kind = m[k].get("file_id"), k
            if m.get("photo"):
                fid, kind = m["photo"][-1].get("file_id"), "photo"
            if fid:
                append_jsonl_locked(os.path.join(STATE, "sent_files.jsonl"),
                    [{"ts": time.time(), "file_id": fid, "kind": kind,
                      "name": (m.get("document") or {}).get("file_name", kind),
                      "caption": _plain(m.get("caption") or "")[:120]}])
    if sent:
        append_jsonl_locked(os.path.join(STATE, "sent_msgs.jsonl"), sent)
    if hist:
        append_jsonl_locked(os.path.join(STATE, "history.jsonl"), hist)
    if CLI_MODE and method != "sendChatAction" and method in SEND_METHODS | {"editMessageText", "editMessageCaption"}:
        _ensure_state()
        with open(os.path.join(STATE, "last_send"), "w") as f:
            f.write(str(time.time()))

# ---------- HTML split ----------
TAG_RE = re.compile(r"(<[^>]+>)")
VOID = {"br"}

def visible_len(s):
    return len(_plain(s).encode("utf-16-le")) // 2

def html_split(text, limit=TEXT_LIMIT):
    if visible_len(text) <= limit:
        return [text]
    tokens = []
    for part in TAG_RE.split(text):
        if not part:
            continue
        if part.startswith("<"):
            tokens.append(part)
        else:
            tokens.extend(re.split(r"(\n\n|\n|\s+)", part))
    tokens = [t for t in tokens if t]
    chunks, cur, stack, cur_len = [], [], [], 0
    break_points = []  # (index_in_cur, len_at, kind)
    def flush(upto=None):
        nonlocal cur, cur_len, break_points
        piece = cur if upto is None else cur[:upto]
        rest = [] if upto is None else cur[upto:]
        # compute stack at split
        st = []
        for t in piece:
            _stack_apply(st, t)
        closing = "".join(f"</{n}>" for n, _ in reversed(st))
        chunks.append("".join(piece) + closing)
        reopen = [raw for _, raw in st]
        cur = reopen + rest
        cur_len = visible_len("".join(cur))
        break_points = []
    for tok in tokens:
        tl = 0 if tok.startswith("<") else len(html.unescape(tok).encode("utf-16-le")) // 2
        if cur_len + tl > limit and cur:
            # best break: paragraph >=45%, line >=30%, else whitespace
            chosen = None
            for kind, frac in (("para", .45), ("line", .30), ("ws", 0)):
                cands = [i for i, l, k in break_points if k == kind and l >= limit * frac]
                if cands:
                    chosen = cands[-1]; break
            if chosen:
                rest_tokens = cur[chosen:]
                flush(chosen)
                # reprocess rest length already in cur; continue with tok
            else:
                flush()
        if tok in ("\n\n", "\n") or (tok.isspace() and tok):
            kind = "para" if tok == "\n\n" else ("line" if tok == "\n" else "ws")
            break_points.append((len(cur), cur_len, kind))
        cur.append(tok); cur_len += tl
        _stack_apply(stack, tok)
    if cur:
        st = []
        for t in cur:
            _stack_apply(st, t)
        chunks.append("".join(cur) + "".join(f"</{n}>" for n, _ in reversed(st)))
    return [c for c in chunks if _plain(c) or "<pre" in c]

def _stack_apply(stack, tok):
    if not tok.startswith("<"):
        return
    m = re.match(r"</\s*([a-zA-Z0-9-]+)", tok)
    if m:
        name = m.group(1).lower()
        for i in range(len(stack) - 1, -1, -1):
            if stack[i][0] == name:
                del stack[i:]; break
        return
    m = re.match(r"<\s*([a-zA-Z0-9-]+)", tok)
    if m and m.group(1).lower() not in VOID and not tok.endswith("/>"):
        stack.append((m.group(1).lower(), tok))

# ---------- keyboards ----------
def keyboard(spec):
    rows = []
    for row in spec or []:
        out = []
        for b in row:
            btn = {"text": b["text"]}
            if "data" in b:
                data = str(b["data"])
                if len(data.encode()) > CALLBACK_LIMIT:
                    raise ValueError(f"callback data >64 bytes: {data[:40]}")
                btn["callback_data"] = data
            elif "url" in b:
                btn["url"] = b["url"]
            elif "copy" in b:
                btn["copy_text"] = {"text": str(b["copy"])[:256]}
            elif "inline" in b:
                btn["switch_inline_query_current_chat"] = b["inline"]
            if b.get("style") in ("success", "danger", "primary"):
                btn["style"] = b["style"]
            out.append(btn)
        rows.append(out)
    return {"inline_keyboard": rows}

# ---------- thinking / pending / cancel ----------
def consume_thinking(chat_id, task_id):
    """Mark thinking done; return fallback bubble message_id or None."""
    path = os.path.join(STATE, "thinking.json")
    bubble = [None]
    def fn(cur):
        key = task_key(chat_id, task_id) if task_id else None
        for k in list(cur.keys()):
            if key is None or k == key:
                bubble[0] = cur[k].get("bubble_id")
                cur[k]["done"] = True
        return cur
    try:
        locked_json_update(path, fn, {})
    except Exception:
        pass
    if task_id:
        clear_pending(chat_id, task_id)
    return bubble[0]

def clear_pending(chat_id, task_id):
    key = task_key(chat_id, task_id)
    try:
        locked_json_update(os.path.join(STATE, "pending.json"),
                           lambda c: {k: v for k, v in c.items() if k != key}, {})
    except Exception:
        pass

def is_cancelled(chat_id, task_id):
    if not task_id:
        return False
    cancels = locked_json_read(os.path.join(STATE, "cancel.json"), {})
    ts = cancels.get(task_key(chat_id, task_id))
    return bool(ts and time.time() - ts < 3600)

def rich_to_basic(text):
    text = re.sub(r"<details>(.*?)</details>", r"<blockquote expandable>\1</blockquote>", text, flags=re.S)
    text = re.sub(r"</?(table|thead|tbody|tr|td|th)[^>]*>", "\n", text)
    text = text.replace("☐", "⬜️").replace("[ ]", "⬜️").replace("[x]", "☑️")
    return text

# ---------- send core ----------
def send_text(chat_id, text, reply_to=None, buttons=None, quote=None, silent=False,
              preview=None, effect=None, thread=None, task=None, no_thinking=False,
              no_timer=False, keep_typing=False, no_log=False, long_mode="auto",
              title=None, file_name=None, summary=None, actions=False, suggest=None,
              rich=False):
    if is_cancelled(chat_id, task or reply_to):
        return {"ok": False, "cancelled": True}
    s = settings()
    if rich:
        text = rich_to_basic(text)
    task_id = task or reply_to
    bubble = None
    if not no_thinking:
        bubble = consume_thinking(chat_id, task_id)
    if s.get("timer") and not no_timer and task_id:
        pending = locked_json_read(os.path.join(STATE, "pending.json"), {})
        start = pending.get(task_key(chat_id, task_id))
        # pending may already cleared by consume; check thinking start
        if not start:
            th = locked_json_read(os.path.join(STATE, "thinking.json"), {})
            start = (th.get(task_key(chat_id, task_id)) or {}).get("start")
        if start and time.time() - start >= 45:
            dur = int(time.time() - start)
            text += f"\n\n✅ انجام شد · ⏱ {dur//60}:{dur%60:02d}"
    chunks = html_split(text)
    if long_mode == "file" or (long_mode == "auto" and len(chunks) > 3):
        return _send_as_file(chat_id, text, reply_to, title, file_name, summary, thread, no_log)
    extra_rows = []
    if actions and reply_to and s.get("actions"):
        extra_rows.append([
            {"text": "🔄 دوباره", "data": f"act:regen:{reply_to}"},
            {"text": "✂️ کوتاه‌تر", "data": f"act:short:{reply_to}"},
            {"text": "📖 بیشتر", "data": f"act:long:{reply_to}"},
            {"text": "📄 فایل", "data": f"act:file:{reply_to}"},
            {"text": "⭐ ذخیره", "data": "save:0"}])
    if suggest and s.get("suggest"):
        sug = locked_json_read(os.path.join(STATE, "suggestions.json"), {})
        row = []
        for q in suggest[:3]:
            sid = str(abs(hash((q, time.time()))) % 10**8)
            sug[sid] = {"q": q, "ts": time.time()}
            row.append({"text": q[:40], "data": f"sug:{sid}"})
        locked_json_update(os.path.join(STATE, "suggestions.json"), lambda c: sug, {})
        extra_rows.append(row)
    last = None
    for i, chunk in enumerate(chunks):
        payload = {"chat_id": chat_id, "text": chunk, "parse_mode": "HTML"}
        if i == 0 and reply_to:
            rp = {"message_id": int(reply_to), "allow_sending_without_reply": True}
            if quote:
                rp["quote"] = quote[:1024]
            payload["reply_parameters"] = rp
        if thread:
            payload["message_thread_id"] = int(thread)
        if silent:
            payload["disable_notification"] = True
        if preview is not None:
            payload["link_preview_options"] = preview
        if effect and s.get("effects") and str(chat_id) == str(OWNER_ID) and i == 0:
            payload["message_effect_id"] = EFFECTS.get(effect, effect)
        if i == len(chunks) - 1:
            rows = (buttons or []) + extra_rows
            if rows:
                payload["reply_markup"] = keyboard(rows)
        # edit fallback bubble for first chunk
        if i == 0 and bubble and len(chunks) == 1:
            ep = {"chat_id": chat_id, "message_id": bubble, "text": chunk, "parse_mode": "HTML"}
            if payload.get("reply_markup"):
                ep["reply_markup"] = payload["reply_markup"]
            res = call("editMessageText", ep, _no_log=no_log)
            if res.get("ok"):
                last = res; continue
        res = call("sendMessage", payload, _no_log=no_log)
        if not res.get("ok") and "can't parse entities" in (res.get("description") or ""):
            payload.pop("parse_mode", None)
            payload["text"] = _plain(chunk)
            res = call("sendMessage", payload, _no_log=no_log)
            res["fallback_plain"] = True
        if not res.get("ok") and effect and "message_effect_id" in payload:
            payload.pop("message_effect_id")
            res = call("sendMessage", payload, _no_log=no_log)
        if not res.get("ok") and thread and "message thread not found" in (res.get("description") or ""):
            payload.pop("message_thread_id", None)
            res = call("sendMessage", payload, _no_log=no_log)
        last = res
        if not res.get("ok"):
            break
    if keep_typing and task_id:
        locked_json_update(os.path.join(STATE, "pending.json"),
            lambda c: {**c, task_key(chat_id, task_id): time.time()}, {})
    return last or {"ok": False, "description": "no chunks"}

def _send_as_file(chat_id, text, reply_to, title, file_name, summary, thread, no_log):
    plain = _plain(text)
    name = file_name or ((title or "answer").replace(" ", "-")[:40] + ".md")
    path = f"/tmp/tg_{int(time.time())}_{name}"
    with open(path, "w", encoding="utf-8") as f:
        f.write(plain)
    cap = summary or (f"<b>{html.escape(title or 'پاسخ کامل')}</b>\n<i>متن کامل در فایل پیوست است.</i>")
    return send_media(chat_id, "document", path, caption=cap, reply_to=reply_to,
                      thread=thread, no_log=no_log)

def send_media(chat_id, kind, path, caption=None, reply_to=None, thread=None,
               spoiler=False, above=False, no_log=False, task=None):
    if is_cancelled(chat_id, task or reply_to):
        return {"ok": False, "cancelled": True}
    method = {"photo": "sendPhoto", "video": "sendVideo", "animation": "sendAnimation",
              "document": "sendDocument"}[kind]
    call("sendChatAction", {"chat_id": chat_id,
         "action": {"photo": "upload_photo", "video": "upload_video"}.get(kind, "upload_document")})
    consume_thinking(chat_id, task or reply_to)
    extra = {}
    if caption:
        if visible_len(caption) > CAPTION_LIMIT:
            extra_text = caption
            caption = html_split(caption, CAPTION_LIMIT)[0]
        else:
            extra_text = None
        extra["caption"] = caption; extra["parse_mode"] = "HTML"
    else:
        extra_text = None
    if reply_to:
        extra["reply_parameters"] = {"message_id": int(reply_to), "allow_sending_without_reply": True}
    if thread:
        extra["message_thread_id"] = int(thread)
    if spoiler and kind in ("photo", "video", "animation"):
        extra["has_spoiler"] = True
    if above and kind in ("photo", "video", "animation"):
        extra["show_caption_above_media"] = True
    if kind == "video":
        extra["supports_streaming"] = True
        try:
            import subprocess
            out = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json",
                                  "-show_streams", "-show_format", path],
                                 capture_output=True, text=True, timeout=15).stdout
            info = json.loads(out)
            vs = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
            if vs.get("width"): extra["width"] = vs["width"]
            if vs.get("height"): extra["height"] = vs["height"]
            if info.get("format", {}).get("duration"):
                extra["duration"] = int(float(info["format"]["duration"]))
        except Exception:
            pass
    res = _upload(method, chat_id, kind, path, extra)
    _after(method, {"chat_id": chat_id, **extra}, res, no_log)
    if res.get("ok") and extra_text:
        send_text(chat_id, extra_text, reply_to=reply_to, thread=thread, no_log=no_log)
    return res

def _upload(method, chat_id, kind, path, fields):
    if not chat_ok(chat_id):
        return {"ok": False, "description": "chat_id not allowed (owner-only bridge)"}
    boundary = "----tg" + str(int(time.time() * 1000))
    body = b""
    def part(name, value):
        return (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
                f"{value}\r\n").encode()
    body += part("chat_id", chat_id)
    for k, v in fields.items():
        body += part(k, json.dumps(v) if isinstance(v, (dict, list)) else v)
    fname = os.path.basename(path)
    with open(path, "rb") as f:
        data = f.read()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{kind}\"; "
             f"filename=\"{fname}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    body += data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(_url(method), data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=120) as r:
            return read_json_response(r)
    except urllib.error.HTTPError as e:
        try: return json.loads(e.read().decode())
        except Exception: return {"ok": False, "description": str(e)}
    except Exception as e:
        return {"ok": False, "description": f"{type(e).__name__}: {e}"}

# ---------- reminders parse (shared) ----------
FA_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
def parse_when(text, tz=TIMEZONE):
    t = (text or "").strip().translate(FA_DIGITS).lower()
    now = datetime.now(ZoneInfo(tz))
    m = re.match(r"(?:in\s*)?(\d+)\s*(m|min|دقیقه|دقيقه)\b", t)
    if m: return time.time() + int(m.group(1)) * 60, t[m.end():].strip(" :")
    m = re.match(r"(?:in\s*)?(\d+)\s*h(?:\s*(\d+)\s*m?)?\b", t)
    if m: return time.time() + int(m.group(1)) * 3600 + int(m.group(2) or 0) * 60, t[m.end():].strip(" :")
    m = re.match(r"(\d+)\s*ساعت(?:\s*(?:و\s*)?(\d+)\s*دقیقه)?", t)
    if m: return time.time() + int(m.group(1)) * 3600 + int(m.group(2) or 0) * 60, t[m.end():].strip(" :")
    tomorrow = t.startswith(("tomorrow", "فردا"))
    t2 = re.sub(r"^(tomorrow|فردا)\s*(ساعت\s*)?", "", t)
    m = re.match(r"(?:ساعت\s*)?(\d{1,2})(?::(\d{2}))?\b", t2)
    if m:
        from datetime import timedelta
        dt = now.replace(hour=int(m.group(1)), minute=int(m.group(2) or 0), second=0, microsecond=0)
        if tomorrow: dt += timedelta(days=1)
        elif dt <= now: dt += timedelta(days=1)
        return dt.timestamp(), t2[m.end():].strip(" :")
    return None, text

# ---------- CLI ----------
def _read_text_arg(v):
    return sys.stdin.read() if v == "-" else (v or "")

def main(argv=None):
    global CLI_MODE
    CLI_MODE = True
    p = argparse.ArgumentParser(prog="tg.py")
    sub = p.add_subparsers(dest="cmd", required=True)
    def add(name, **kw):
        return sub.add_parser(name, **kw)
    s = add("send"); s.add_argument("--chat", required=True); s.add_argument("--text", default="-")
    s.add_argument("--html", action="store_true"); s.add_argument("--reply-to"); s.add_argument("--quote")
    s.add_argument("--buttons"); s.add_argument("--silent", action="store_true")
    s.add_argument("--no-preview", action="store_true"); s.add_argument("--preview-url")
    s.add_argument("--preview-small", action="store_true"); s.add_argument("--preview-large", action="store_true")
    s.add_argument("--preview-above", action="store_true"); s.add_argument("--effect")
    s.add_argument("--long", default="auto", choices=["auto", "split", "file"])
    s.add_argument("--title"); s.add_argument("--file-name"); s.add_argument("--summary")
    s.add_argument("--actions", action="store_true"); s.add_argument("--suggest", nargs="*")
    s.add_argument("--rich", action="store_true"); s.add_argument("--task"); s.add_argument("--thread")
    s.add_argument("--no-thinking", action="store_true"); s.add_argument("--no-timer", action="store_true")
    s.add_argument("--keep-typing", action="store_true"); s.add_argument("--no-log", action="store_true")
    e = add("edit"); e.add_argument("--chat"); e.add_argument("--message-id"); e.add_argument("--inline-message-id")
    e.add_argument("--text", default="-"); e.add_argument("--html", action="store_true")
    e.add_argument("--buttons"); e.add_argument("--no-log", action="store_true"); e.add_argument("--task")
    ph = add("phase"); ph.add_argument("--text", required=True); ph.add_argument("--progress", type=int)
    ph.add_argument("--task"); ph.add_argument("--chat", default=str(OWNER_ID))
    r = add("react"); r.add_argument("--chat", required=True); r.add_argument("--message-id", required=True)
    r.add_argument("--emoji", required=True)
    for kind in ("photo", "video", "animation", "document"):
        m = add(kind); m.add_argument("--chat", required=True); m.add_argument("--path", required=True)
        m.add_argument("--caption"); m.add_argument("--spoiler", action="store_true")
        m.add_argument("--above", action="store_true"); m.add_argument("--with-original", action="store_true")
        m.add_argument("--reply-to"); m.add_argument("--thread"); m.add_argument("--task")
    al = add("album"); al.add_argument("--chat", required=True); al.add_argument("--paths", nargs="+", required=True)
    al.add_argument("--caption"); al.add_argument("--reply-to"); al.add_argument("--thread")
    co = add("code"); co.add_argument("--chat", required=True); co.add_argument("--path", required=True)
    co.add_argument("--lang"); co.add_argument("--title"); co.add_argument("--reply-to"); co.add_argument("--thread")
    po = add("poll"); po.add_argument("--chat", required=True); po.add_argument("--question", required=True)
    po.add_argument("--option", action="append", required=True); po.add_argument("--quiz", type=int)
    po.add_argument("--explanation"); po.add_argument("--multiple", action="store_true")
    ap = add("approve"); ap.add_argument("--chat", required=True); ap.add_argument("--reply-to")
    ap.add_argument("--title", required=True); ap.add_argument("--details", required=True)
    ap.add_argument("--plan", required=True); ap.add_argument("--category", required=True)
    ap.add_argument("--risk", default="medium"); ap.add_argument("--ttl", type=int, default=300)
    cg = add("check-grant"); cg.add_argument("--category", required=True)
    sl = add("secure-link"); sl.add_argument("--chat", required=True); sl.add_argument("--url", required=True)
    sl.add_argument("--service", required=True); sl.add_argument("--provider", required=True)
    cc = add("check-cancel"); cc.add_argument("--chat", required=True); cc.add_argument("--message-id", required=True)
    hi = add("history"); hi.add_argument("--thread"); hi.add_argument("--last", type=int, default=30)
    tc = add("topic-create"); tc.add_argument("--name", required=True); tc.add_argument("--emoji")
    tr = add("topic-rename"); tr.add_argument("--thread", required=True); tr.add_argument("--name", required=True)
    tr.add_argument("--emoji")
    rm = add("remind"); rm.add_argument("--when", required=True); rm.add_argument("--text", required=True)
    rm.add_argument("--reply-to")
    add("reminders"); add("settings"); add("set-profile"); add("thinking-status")
    ty = add("typing"); ty.add_argument("--chat", required=True); ty.add_argument("--action", default="typing")
    dl = add("download"); dl.add_argument("--file-id", required=True); dl.add_argument("--out", required=True)
    add("get-me"); add("delete-webhook"); add("get-updates")
    a = p.parse_args(argv)
    out = dispatch_cli(a)
    print(json.dumps(out, ensure_ascii=False))
    return 0 if out.get("ok", True) else 1

def dispatch_cli(a):
    if a.cmd == "send":
        preview = None
        if a.no_preview: preview = {"is_disabled": True}
        elif a.preview_url or a.preview_small or a.preview_large or a.preview_above:
            preview = {"url": a.preview_url, "prefer_small_media": a.preview_small,
                       "prefer_large_media": a.preview_large, "show_above_text": a.preview_above}
            preview = {k: v for k, v in preview.items() if v}
        return send_text(a.chat, _read_text_arg(a.text), reply_to=a.reply_to, quote=a.quote,
            buttons=json.loads(a.buttons) if a.buttons else None, silent=a.silent, preview=preview,
            effect=a.effect, thread=a.thread, task=a.task, no_thinking=a.no_thinking,
            no_timer=a.no_timer, keep_typing=a.keep_typing, no_log=a.no_log, long_mode=a.long,
            title=a.title, file_name=a.file_name, summary=a.summary, actions=a.actions,
            suggest=a.suggest, rich=a.rich)
    if a.cmd == "edit":
        text = _read_text_arg(a.text)
        if a.inline_message_id:
            payload = {"inline_message_id": a.inline_message_id, "text": html_split(text)[0],
                       "parse_mode": "HTML"}
        else:
            if is_cancelled(a.chat, a.task):
                return {"ok": False, "cancelled": True}
            consume_thinking(a.chat, a.task)
            payload = {"chat_id": a.chat, "message_id": int(a.message_id),
                       "text": html_split(text)[0], "parse_mode": "HTML"}
        if a.buttons is not None:
            payload["reply_markup"] = keyboard(json.loads(a.buttons))
        res = call("editMessageText", payload, _no_log=a.no_log)
        if not res.get("ok") and "can't parse entities" in (res.get("description") or ""):
            payload.pop("parse_mode"); payload["text"] = _plain(payload["text"])
            res = call("editMessageText", payload, _no_log=a.no_log); res["fallback_plain"] = True
        return res
    if a.cmd == "phase":
        label = a.text
        if a.progress is not None:
            filled = round(a.progress / 10)
            label += f"\n{'▰'*filled}{'▱'*(10-filled)} {a.progress}%"
        def fn(cur):
            key = task_key(a.chat, a.task) if a.task else None
            for k in cur:
                if key is None or k == key:
                    cur[k]["phase"] = label
            return cur
        locked_json_update(os.path.join(STATE, "thinking.json"), fn, {})
        append_jsonl_locked(os.path.join(STATE, "progress.jsonl"),
            [{"ts": time.time(), "task": a.task, "phase": a.text}])
        return {"ok": True}
    if a.cmd == "react":
        return call("setMessageReaction", {"chat_id": a.chat, "message_id": int(a.message_id),
                    "reaction": [{"type": "emoji", "emoji": a.emoji}]})
    if a.cmd in ("photo", "video", "animation", "document"):
        res = send_media(a.chat, a.cmd, a.path, caption=a.caption, reply_to=a.reply_to,
                         thread=a.thread, spoiler=a.spoiler, above=a.above, task=a.task)
        if a.with_original and res.get("ok") and a.cmd != "document":
            send_media(a.chat, "document", a.path, reply_to=a.reply_to, thread=a.thread)
        return res
    if a.cmd == "album":
        media = []
        for i, path in enumerate(a.paths[:10]):
            ext = os.path.splitext(path)[1].lower()
            kind = "video" if ext in (".mp4", ".mov") else "photo"
            item = {"type": kind, "media": f"attach://f{i}"}
            if i == 0 and a.caption:
                item["caption"] = a.caption; item["parse_mode"] = "HTML"
            media.append(item)
        # multipart with multiple files
        return _upload_album(a, media)
    if a.cmd == "code":
        with open(a.path, encoding="utf-8", errors="replace") as f:
            code = f.read()
        lang = a.lang or os.path.splitext(a.path)[1].lstrip(".") or "text"
        if len(code) <= 3000:
            text = (f"<b>{html.escape(a.title or os.path.basename(a.path))}</b>\n"
                    f"<pre><code class=\"language-{lang}\">{html.escape(code)}</code></pre>")
            return send_text(a.chat, text, reply_to=a.reply_to, thread=a.thread)
        return send_media(a.chat, "document", a.path, caption=f"<b>{html.escape(a.title or 'کد')}</b>",
                          reply_to=a.reply_to, thread=a.thread)
    if a.cmd == "poll":
        payload = {"chat_id": a.chat, "question": a.question,
                   "options": [{"text": o} for o in a.option],
                   "is_anonymous": False, "allows_multiple_answers": a.multiple}
        if a.quiz is not None:
            payload.update(type="quiz", correct_option_id=a.quiz, explanation=a.explanation or "")
        return call("sendPoll", payload)
    if a.cmd == "approve":
        grants = locked_json_read(os.path.join(STATE, "grants.json"), {})
        if grants.get(a.category, 0) > time.time():
            return {"ok": True, "auto": True}
        aid = str(int(time.time() * 1000))
        rec = {"id": aid, "title": a.title, "details": a.details, "plan": a.plan,
               "category": a.category, "risk": a.risk, "expires": time.time() + a.ttl,
               "reply_to": a.reply_to, "chat_id": a.chat}
        locked_json_update(os.path.join(STATE, "approvals.json"),
                           lambda c: {**c, aid: rec}, {})
        risk_fa = {"low": "کم", "medium": "متوسط", "high": "بالا"}.get(a.risk, a.risk)
        text = (f"⚠️ <b>تأیید لازم است: {html.escape(a.title)}</b>\n"
                f"{html.escape(a.details)}\n<i>سطح خطر: {risk_fa}</i>")
        return send_text(a.chat, text, reply_to=a.reply_to, no_thinking=True, buttons=[[
            {"text": "✅ یک بار", "data": f"appr:once:{aid}"},
            {"text": "✅ این نشست", "data": f"appr:session:{aid}"},
            {"text": "❌ رد", "data": f"appr:deny:{aid}"}]])
    if a.cmd == "check-grant":
        grants = locked_json_read(os.path.join(STATE, "grants.json"), {})
        return {"ok": True, "granted": grants.get(a.category, 0) > time.time()}
    if a.cmd == "secure-link":
        if not a.url.startswith("https://"):
            return {"ok": False, "description": "url must be https"}
        return send_text(a.chat,
            f"🔐 برای اتصال <b>{html.escape(a.service)}</b> روی دکمه زیر بزن و اطلاعات را فقط در فرم امن وارد کن. هرگز در چت نفرست.",
            no_thinking=True, buttons=[[{"text": "🔐 فرم امن", "url": a.url}],
                                       [{"text": "✅ وارد کردم", "data": f"cred_done:{a.provider}"}]])
    if a.cmd == "check-cancel":
        return {"ok": True, "cancelled": is_cancelled(a.chat, a.message_id)}
    if a.cmd == "history":
        rows = read_jsonl(os.path.join(STATE, "history.jsonl"))
        if a.thread:
            rows = [r for r in rows if str(r.get("thread")) == str(a.thread)]
        return {"ok": True, "history": rows[-a.last:]}
    if a.cmd == "topic-create":
        return call("createForumTopic", {"chat_id": OWNER_ID, "name": a.name})
    if a.cmd == "topic-rename":
        return call("editForumTopic", {"chat_id": OWNER_ID, "message_thread_id": int(a.thread),
                                       "name": a.name})
    if a.cmd == "remind":
        ts, rest = parse_when(a.when)
        if not ts:
            return {"ok": False, "description": "could not parse --when"}
        rid = str(int(time.time() * 1000))
        rec = {"id": rid, "ts": ts, "text": a.text, "reply_to": a.reply_to, "done": False}
        locked_json_update(os.path.join(STATE, "reminders.json"),
                           lambda c: {**c, rid: rec}, {})
        return {"ok": True, "id": rid, "at": ts}
    if a.cmd == "reminders":
        return {"ok": True, "reminders": locked_json_read(os.path.join(STATE, "reminders.json"), {})}
    if a.cmd == "settings":
        return {"ok": True, "settings": settings()}
    if a.cmd == "set-profile":
        return set_profile()
    if a.cmd == "thinking-status":
        return {"ok": True, "thinking": locked_json_read(os.path.join(STATE, "thinking.json"), {})}
    if a.cmd == "typing":
        return call("sendChatAction", {"chat_id": a.chat, "action": a.action})
    if a.cmd == "download":
        res = call("getFile", {"file_id": a.file_id})
        if not res.get("ok"):
            return res
        fp = res["result"]["file_path"]
        req = urllib.request.Request(_url(fp, file=True))
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=60) as r:
            data = r.read()
        with open(a.out, "wb") as f:
            f.write(data)
        return {"ok": True, "path": a.out, "bytes": len(data)}
    if a.cmd == "get-me":
        return call("getMe", {})
    if a.cmd == "delete-webhook":
        return call("deleteWebhook", {"drop_pending_updates": False})
    if a.cmd == "get-updates":
        return {"ok": False, "description": "FORBIDDEN while listener runs (single getUpdates consumer)"}
    return {"ok": False, "description": "unknown command"}

def _upload_album(a, media):
    if not chat_ok(a.chat):
        return {"ok": False, "description": "chat_id not allowed (owner-only bridge)"}
    consume_thinking(a.chat, a.reply_to)
    boundary = "----tg" + str(int(time.time() * 1000))
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{a.chat}\r\n").encode()
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"media\"\r\n\r\n"
             f"{json.dumps(media)}\r\n").encode()
    if a.reply_to:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"reply_parameters\"\r\n\r\n"
                 f"{json.dumps({'message_id': int(a.reply_to), 'allow_sending_without_reply': True})}\r\n").encode()
    for i, path in enumerate(a.paths[:10]):
        with open(path, "rb") as f:
            data = f.read()
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"f{i}\"; "
                 f"filename=\"{os.path.basename(path)}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
        body += data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(_url("sendMediaGroup"), data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.build_opener(_NoRedirect()).open(req, timeout=120) as r:
            res = read_json_response(r)
    except Exception as e:
        return {"ok": False, "description": str(e)}
    _after("sendMediaGroup", {"chat_id": a.chat}, res)
    return res

COMMANDS_FA = [
    ("menu", "📋 منوی اصلی"), ("help", "❓ راهنما"), ("status", "📡 وضعیت پل"),
    ("new", "🆕 گفت‌وگوی تازه"), ("image", "🎨 ساخت عکس"), ("video", "🎬 ساخت ویدیو"),
    ("code", "💻 کدنویسی"), ("search", "🔎 جستجو"), ("cancel", "⏹ توقف کار جاری"),
    ("retry", "🔄 تلاش دوباره"), ("files", "📁 فایل‌های اخیر"), ("history", "🕘 تاریخچه"),
    ("settings", "⚙️ تنظیمات"), ("topic", "🗂 موضوع تازه"), ("export", "📤 خروجی گفت‌وگو"),
    ("find", "🔍 جستجو در تاریخچه"), ("saved", "⭐ ذخیره‌شده‌ها"), ("prompts", "📝 قالب‌های آماده"),
    ("undo", "↩️ حذف آخرین پاسخ"), ("later", "⏰ یادآوری"), ("reminders", "⏰ یادآوری‌ها"),
    ("summary", "📝 خلاصه"), ("panel", "🎛 پنل وضعیت"), ("diag", "🩺 عیب‌یابی"),
    ("test", "🧪 خودآزمایی"),
]
def set_profile():
    out = {}
    out["commands"] = call("setMyCommands", {"commands": [
        {"command": c, "description": d} for c, d in COMMANDS_FA]})
    out["description"] = call("setMyDescription", {"description":
        "ربات خصوصی Muse. فقط به صاحبش پاسخ می‌دهد؛ پیام‌های دیگران نادیده گرفته می‌شوند."})
    out["short"] = call("setMyShortDescription", {"short_description":
        "Muse خصوصی — فقط صاحب ربات"})
    out["menu"] = call("setChatMenuButton", {"menu_button": {"type": "commands"}})
    return {"ok": all(v.get("ok") for v in out.values()), "results": out}

if __name__ == "__main__":
    sys.exit(main())
