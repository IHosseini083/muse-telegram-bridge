"""Zero-token local command router, stop flow, diagnostics, and live self-test."""

from __future__ import annotations

import html
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.reminders import ReminderService, parse_when
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.logging_utils import scrub_secrets
from telegram_bridge.presentation.html_render import (
    html_split,
    render_export_html,
    strip_html,
    visible_len,
)
from telegram_bridge.presentation.keyboards import (
    HELP_FA,
    MENU_BUTTONS,
    build_keyboard,
    build_settings_buttons,
)
from telegram_bridge.state.locking import ensure_private_dir, set_private_mode
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport


def normalize_persian(text: str | None) -> str:
    """Normalize Arabic/Persian letter variants (ي->ی, ك->ک) for history search."""
    return (text or "").replace("ي", "ی").replace("ك", "ک").lower()


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def message_to_item(message: Mapping[str, Any], typ: str | None = None) -> dict[str, Any]:
    """Convert a Telegram Message object into a normalized inbox work item."""
    chat = _as_map(message.get("chat"))
    item: dict[str, Any] = {
        "type": typ,
        "message_id": message.get("message_id"),
        "chat_id": chat.get("id"),
        "text": message.get("text") or message.get("caption") or "",
        "message_thread_id": message.get("message_thread_id"),
        "thinking": "bubble",
    }
    if chat.get("type") in ("group", "supergroup"):
        item["type"] = "group"
        item["group_title"] = chat.get("title")
    photos = message.get("photo")
    if isinstance(photos, list) and photos and isinstance(photos[-1], Mapping):
        item["photo_file_id"] = photos[-1].get("file_id")
    doc = message.get("document")
    if isinstance(doc, Mapping) and doc.get("file_id"):
        item["document"] = {
            "file_id": doc["file_id"],
            "file_name": doc.get("file_name"),
            "mime_type": doc.get("mime_type"),
        }
    vid = message.get("video")
    if isinstance(vid, Mapping) and vid.get("file_id"):
        item["video"] = {"file_id": vid["file_id"]}
    anim = message.get("animation")
    if isinstance(anim, Mapping) and anim.get("file_id"):
        item["animation_file_id"] = anim["file_id"]
    sticker = message.get("sticker")
    if isinstance(sticker, Mapping):
        item["sticker_emoji"] = sticker.get("emoji")
    for field in ("location", "venue", "contact", "poll"):
        if message.get(field):
            item[field] = message[field]
    reply_to = message.get("reply_to_message")
    if isinstance(reply_to, Mapping):
        item["reply_to_text"] = reply_to.get("text") or reply_to.get("caption") or ""
        item["reply_to_message_id"] = reply_to.get("message_id")
        rt_photos = reply_to.get("photo")
        if isinstance(rt_photos, list) and rt_photos and isinstance(rt_photos[-1], Mapping):
            item["reply_photo_file_id"] = rt_photos[-1].get("file_id")
        rt_doc = reply_to.get("document")
        if isinstance(rt_doc, Mapping) and rt_doc.get("file_id"):
            item["reply_document"] = {
                "file_id": rt_doc["file_id"],
                "file_name": rt_doc.get("file_name"),
            }
    quote = message.get("quote")
    if isinstance(quote, Mapping) and quote.get("text"):
        item["quoted_part"] = quote.get("text")
    if message.get("forward_origin"):
        item["forwarded_from"] = str(message["forward_origin"])[:200]
    if message.get("media_group_id"):
        item["media_group_id"] = message["media_group_id"]
    return item


class CommandHandler:
    """Executes all zero-token local commands without waking a Muse worker."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        reminders: ReminderService,
        approvals: ApprovalService,
        thinking: ThinkingManager,
        *,
        start_ts: float | None = None,
        last_error_getter: Callable[[], str] | None = None,
        send_media_fn: Callable[..., ApiResponse] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.reminders = reminders
        self.approvals = approvals
        self.thinking = thinking
        self.start_ts = start_ts if start_ts is not None else time.time()
        self._get_last_error = last_error_getter or (lambda: "")
        self._send_media_fn = send_media_fn

    def send_local(
        self,
        chat_id: int | str,
        text: str,
        *,
        buttons: Sequence[Sequence[Mapping[str, Any]]] | None = None,
        reply_to: int | str | None = None,
        silent: bool = False,
        disable_notification: bool | None = None,
    ) -> ApiResponse:
        """Send an internal listener HTML message with plain-text fallback."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if buttons is not None:
            payload["reply_markup"] = build_keyboard(buttons, limits=self.config.limits)
        if reply_to is not None:
            payload["reply_parameters"] = {
                "message_id": int(reply_to),
                "allow_sending_without_reply": True,
            }
        if disable_notification is not None:
            payload["disable_notification"] = disable_notification
        elif silent:
            payload["disable_notification"] = True

        res = self.transport.call("sendMessage", payload, no_log=True)
        if not res.get("ok") and "can't parse entities" in str(res.get("description") or ""):
            payload.pop("parse_mode", None)
            payload["text"] = strip_html(text)
            res = self.transport.call("sendMessage", payload, no_log=True)
            res["fallback_plain"] = True
        return res

    def mode_prompt(self, chat_id: int | str, mode: str, label: str) -> list[dict[str, Any]]:
        """Display a cancellable mode prompt (never ForceReply) with 10-minute expiry."""
        res = self.send_local(
            chat_id,
            f"{label} — توضیحت را بفرست:",
            buttons=[[{"text": "❌ لغو", "data": "mode:cancel"}]],
        )
        result = res.get("result")
        prompt_id = result.get("message_id") if isinstance(result, dict) else None
        self.store.update_dict(
            self.store.paths.modes,
            lambda cur: {
                **cur,
                str(chat_id): {"mode": mode, "prompt_id": prompt_id, "ts": time.time()},
            },
        )
        return []

    def expire_mode_prompts(self, now: float | None = None) -> int:
        """Auto-close unanswered mode prompts after mode_prompt_ttl_s (clean finish)."""
        current_ts = now if now is not None else time.time()
        ttl = self.config.timing.mode_prompt_ttl_s
        expired: list[tuple[str, dict[str, Any]]] = []

        def _extract(cur: dict[str, Any]) -> dict[str, Any]:
            live: dict[str, Any] = {}
            for k, v in cur.items():
                if isinstance(v, dict) and current_ts - float(v.get("ts", 0)) < ttl:
                    live[k] = v
                elif isinstance(v, dict):
                    expired.append((k, v))
            return live

        self.store.update_dict(self.store.paths.modes, _extract)
        for chat_str, rec in expired:
            prompt_id = rec.get("prompt_id")
            if isinstance(prompt_id, int):
                chat_target: int | str = (
                    int(chat_str) if chat_str.lstrip("-").isdigit() else chat_str
                )
                self.transport.call(
                    "editMessageText",
                    {
                        "chat_id": chat_target,
                        "message_id": prompt_id,
                        "text": "⏰ زمان ارسال توضیح تمام شد.",
                        "parse_mode": "HTML",
                        "reply_markup": build_keyboard([]),
                    },
                    no_log=True,
                )
        return len(expired)

    def stop_flow(self, chat_id: int | str, key: str | None) -> None:
        """Cooperative stop/cancel with clean thinking-bubble removal and honest status."""
        pending = self.store.read_pending()
        target_key = key
        if target_key is None:
            prefix = f"{chat_id}:"
            keys = [k for k in pending if k.startswith(prefix)]
            target_key = keys[-1] if keys else None

        if not target_key:
            self.send_local(chat_id, "✅ کار فعالی برای توقف نیست.")
            return

        src = target_key.split(":")[-1]
        was_active = target_key in pending
        self.store.record_cancel(target_key)
        bubble_id, _ = self.thinking.consume(chat_id, src)
        self.thinking.cleanup_bubble(chat_id, bubble_id)
        self.store.clear_pending(chat_id, src)

        if was_active:
            self.send_local(
                chat_id,
                "⏹ متوقف شد — کار ناتمام ماند.",
                buttons=[
                    [
                        {"text": "▶️ ادامه بده", "data": f"act:cont:{src}"},
                        {"text": "🔄 از اول", "data": f"act:regen:{src}"},
                    ]
                ],
            )
        else:
            self.send_local(chat_id, "✅ آن کار قبلاً تمام شده بود.")

    def handle(self, message: Mapping[str, Any], text: str) -> list[dict[str, Any]]:
        """Dispatch a slash command; return queued work items (empty for zero-token commands)."""
        chat = _as_map(message.get("chat"))
        chat_id = chat.get("id", self.config.owner_id)
        parts = text.split(None, 1)
        cmd = parts[0].split("@")[0].lower()
        args = parts[1] if len(parts) > 1 else ""

        if cmd in ("/start", "/menu"):
            self.send_local(
                chat_id,
                "سلام! من <b>Buddy</b> هستم 🤝\nپیامت را بفرست یا از منو انتخاب کن:",
                buttons=MENU_BUTTONS,
            )
            return []
        if cmd == "/help":
            self.send_local(chat_id, HELP_FA)
            return []
        if cmd in ("/status", "/panel"):
            self.send_local(
                chat_id,
                self.status_text(),
                buttons=[
                    [
                        {"text": "🔄 تازه‌سازی", "data": "cmd:status"},
                        {"text": "🩺 عیب‌یابی", "data": "cmd:diag"},
                    ]
                ],
            )
            return []
        if cmd == "/diag":
            self.send_local(
                chat_id,
                self.diag_text(),
                buttons=[[{"text": "🔄 تازه‌سازی", "data": "cmd:diag"}]],
            )
            return []
        if cmd == "/test":
            if self.config.sync_bg:
                self.run_self_test(chat_id)
            else:
                threading.Thread(target=self.run_self_test, args=(chat_id,), daemon=True).start()
            return []
        if cmd == "/new":
            self.store.append_jsonl_locked(
                self.store.paths.history,
                [
                    {
                        "ts": time.time(),
                        "role": "marker",
                        "text": "[new conversation]",
                        "thread": message.get("message_thread_id"),
                        "chat_id": chat_id,
                    }
                ],
            )
            self.approvals.clear_grants()
            self.send_local(chat_id, "🆕 گفت‌وگوی تازه شروع شد.")
            return []
        if cmd in ("/image", "/video", "/code", "/search"):
            mode = cmd[1:]
            labels = {
                "image": "🎨 ساخت عکس",
                "video": "🎬 ساخت ویدیو",
                "code": "💻 کدنویسی",
                "search": "🔎 جستجو",
            }
            if args.strip():
                item = message_to_item(message)
                item["text"] = args.strip()
                item["mode"] = mode
                return [item]
            return self.mode_prompt(chat_id, mode, labels[mode])
        if cmd in ("/summary", "/recap"):
            item = message_to_item(message)
            item["mode"] = cmd[1:]
            item["text"] = args.strip() or cmd
            return [item]
        if cmd == "/cancel":
            self.stop_flow(chat_id, None)
            return []
        if cmd == "/retry":
            hist = self.store.read_jsonl(self.store.paths.history)
            last_user = next((r for r in reversed(hist) if r.get("role") == "user"), None)
            if last_user is not None:
                return [
                    {
                        "type": "action",
                        "action": "regen",
                        "chat_id": chat_id,
                        "message_id": last_user.get("message_id"),
                        "text": str(last_user.get("text") or ""),
                    }
                ]
            self.send_local(chat_id, "چیزی برای تلاش دوباره نیست.")
            return []
        if cmd == "/files":
            files = self.store.read_jsonl(self.store.paths.sent_files, limit=10)
            if not files:
                self.send_local(chat_id, "📁 هنوز فایلی ارسال نشده.")
                return []
            rows = [
                [{"text": f"📄 {(str(f.get('name') or 'فایل'))[:30]}", "data": f"file:{i}"}]
                for i, f in enumerate(reversed(files))
            ]
            self.send_local(chat_id, "📁 فایل‌های اخیر:", buttons=rows)
            return []
        if cmd == "/history":
            thread_id = message.get("message_thread_id")
            rows_raw = self.store.read_jsonl(self.store.paths.history, limit=40)
            hist = [
                r
                for r in rows_raw
                if r.get("role") in ("user", "assistant")
                and (thread_id is None or str(r.get("thread")) == str(thread_id))
            ][-8:]
            lines = [
                (
                    f"{'🧑' if r['role'] == 'user' else '🤖'} "
                    f"{html.escape(str(r.get('text') or '')[:120])}"
                )
                for r in hist
            ] or ["تاریخچه‌ای نیست."]
            self.send_local(chat_id, "<b>🕘 تاریخچه اخیر</b>\n" + "\n".join(lines))
            return []
        if cmd == "/settings":
            self.send_local(
                chat_id,
                "⚙️ <b>تنظیمات</b>",
                buttons=build_settings_buttons(self.store.get_settings()),
            )
            return []
        if cmd == "/topic":
            name = args.strip() or "موضوع تازه"
            res = self.transport.call("createForumTopic", {"chat_id": chat_id, "name": name})
            if res.get("ok"):
                self.send_local(chat_id, f"🗂 موضوع «{html.escape(name)}» ساخته شد.")
            else:
                self.send_local(
                    chat_id,
                    "🗂 موضوع‌ها برای این ربات فعال نیستند (از BotFather باید فعال شوند).",
                )
            return []
        if cmd == "/export":
            export_path = self.export_history(message.get("message_thread_id"))
            if self._send_media_fn is not None:
                self._send_media_fn(
                    chat_id,
                    "document",
                    str(export_path),
                    caption="📤 <b>خروجی گفت‌وگو</b>",
                    no_log=True,
                )
            else:
                self.transport.upload_file(
                    "sendDocument",
                    chat_id,
                    "document",
                    export_path,
                    {"caption": "📤 <b>خروجی گفت‌وگو</b>", "parse_mode": "HTML"},
                    no_log=True,
                )
            return []
        if cmd == "/find":
            self.find_history(chat_id, args)
            return []
        if cmd in ("/saved", "/bookmark"):
            saved = self.store.read_list(self.store.paths.saved)
            if not saved:
                self.send_local(chat_id, "⭐ چیزی ذخیره نشده.")
                return []
            recent = saved[-10:]
            base_idx = len(saved) - len(recent)
            rows = []
            for offset, entry in enumerate(recent):
                if not isinstance(entry, Mapping):
                    continue
                token = str(entry.get("id") or (base_idx + offset))
                rows.append(
                    [
                        {"text": f"⭐ {str(entry.get('text') or '')[:35]}", "data": f"sv:{token}"},
                        {"text": "🗑", "data": f"svd:{token}"},
                    ]
                )
            self.send_local(chat_id, "⭐ ذخیره‌شده‌ها:", buttons=rows)
            return []
        if cmd == "/save":
            if "|" in args:
                name, body = (part.strip() for part in args.split("|", 1))
                if not name or not body:
                    self.send_local(chat_id, "قالب: <code>/save نام | متن</code>")
                    return []
                self.store.update_list(
                    self.store.paths.prompts,
                    lambda cur: [*cur, {"name": name, "text": body}],
                )
                self.send_local(chat_id, f"📝 قالب «{html.escape(name)}» ذخیره شد.")
            else:
                self.send_local(chat_id, "قالب: <code>/save نام | متن</code>")
            return []
        if cmd == "/prompts":
            prompts = self.store.read_list(self.store.paths.prompts)
            if not prompts:
                self.send_local(chat_id, "📝 قالبی ذخیره نشده. با /save بساز.")
                return []
            rows = [
                [
                    {"text": f"📝 {str(p.get('name') or '')[:30]}", "data": f"pr:{i}"},
                    {"text": "🗑", "data": f"prd:{i}"},
                ]
                for i, p in enumerate(prompts)
                if isinstance(p, Mapping)
            ]
            self.send_local(chat_id, "📝 قالب‌های آماده:", buttons=rows)
            return []
        if cmd == "/undo":
            hist = self.store.read_jsonl(self.store.paths.history)
            last = next(
                (r for r in reversed(hist) if r.get("role") == "assistant" and r.get("message_id")),
                None,
            )
            if last is not None:
                self.send_local(
                    chat_id,
                    "↩️ آخرین پاسخ حذف شود؟",
                    buttons=[
                        [
                            {"text": "✅ بله", "data": f"undo:{last['message_id']}"},
                            {"text": "❌ نه", "data": "undo:0"},
                        ]
                    ],
                )
            else:
                self.send_local(chat_id, "پاسخی برای حذف نیست.")
            return []
        if cmd in ("/later", "/remind"):
            tz = str(self.store.get_settings().get("timezone") or self.config.timezone)
            ts, rest = parse_when(args, tz=tz)
            if ts is not None and rest:
                self.reminders.add(ts, rest, message.get("message_id"))
                when = _format_clock(ts, tz, "%H:%M")
                self.send_local(chat_id, f"⏰ یادآوری برای ساعت {when} ثبت شد.")
            else:
                self.send_local(
                    chat_id,
                    "قالب: <code>/later 10m متن</code> یا <code>/later فردا ساعت ۹ متن</code>",
                )
            return []
        if cmd == "/reminders":
            pending = self.reminders.list_pending()
            if not pending:
                self.send_local(chat_id, "⏰ یادآوری فعالی نیست.")
                return []
            tz = str(self.store.get_settings().get("timezone") or self.config.timezone)
            rows = []
            for rec in pending:
                when = _format_clock(float(rec["ts"]), tz, "%m/%d %H:%M")
                rows.append(
                    [
                        {"text": f"⏰ {when} {str(rec.get('text') or '')[:30]}", "data": "noop"},
                        {"text": "❌", "data": f"rem:del:{rec['id']}"},
                    ]
                )
            self.send_local(chat_id, "⏰ یادآوری‌ها:", buttons=rows)
            return []

        self.send_local(chat_id, "دستور ناشناخته است. /help را بزن.")
        return []

    def status_text(self) -> str:
        """Render concise bridge status summary."""
        pending = self.store.read_pending()
        return (
            "📡 <b>وضعیت پل</b>\n"
            f"ربات: @{html.escape(self.config.bot_username)}\n"
            f"کارهای فعال: {len(pending)}\n"
            "شنونده: فعال ✅"
        )

    def diag_text(self) -> str:
        """Render detailed operational diagnostics (no content or secrets)."""
        now = time.time()
        loop_age = self.store.file_age(self.store.paths.loop_heartbeat, now)
        hb_age = self.store.file_age(self.store.paths.listener_heartbeat, now)
        dropped = self.store.read_jsonl(self.store.paths.dropped)
        recent_dropped = sum(1 for d in dropped if now - float(d.get("ts", 0)) < 86400)
        inbox_n = len(self.store.read_jsonl(self.store.paths.inbox))
        pending = self.store.read_pending()
        last_err = scrub_secrets(self._get_last_error() or "—")
        return (
            "🩺 <b>عیب‌یابی</b>\n"
            f"آپتایم شنونده: {int(now - self.start_ts) // 60} دقیقه · PID {os.getpid()}\n"
            f"ضربان حلقه: {int(loop_age) if loop_age is not None else -1} ثانیه پیش · "
            f"ضربان شنونده: {int(hb_age) if hb_age is not None else -1} ثانیه پیش\n"
            f"صف ورودی: {inbox_n} · کارهای فعال: {len(pending)}\n"
            f"غریبه‌های ردشده (۲۴ ساعت): {recent_dropped}\n"
            f"آخرین خطا: {html.escape(last_err)}"
        )

    def export_history(self, thread_id: int | str | None) -> Path:
        """Export current topic's conversation history to a private HTML file."""
        rows = [
            r
            for r in self.store.read_jsonl(self.store.paths.history)
            if r.get("role") in ("user", "assistant")
            and (thread_id is None or str(r.get("thread")) == str(thread_id))
        ]
        doc = render_export_html(rows)
        ensure_private_dir(self.store.paths.exports_dir)
        out = self.store.paths.exports_dir / f"chat-{int(time.time())}.html"
        self.store.atomic_write_text(out, doc)
        set_private_mode(out, 0o600)
        return out

    def find_history(self, chat_id: int | str, query: str) -> None:
        """Search conversation history with Persian/Arabic normalization."""
        if not query.strip():
            self.send_local(chat_id, "قالب: <code>/find متن</code>")
            return
        needle = normalize_persian(query)
        hits = [
            r
            for r in self.store.read_jsonl(self.store.paths.history)
            if needle in normalize_persian(str(r.get("text") or ""))
        ][-8:]
        if not hits:
            self.send_local(chat_id, "🔍 چیزی پیدا نشد.")
            return
        lines: list[str] = []
        rows: list[list[dict[str, Any]]] = []
        for row in hits:
            icon = "🧑" if row.get("role") == "user" else "🤖"
            lines.append(f"{icon} {html.escape(str(row.get('text') or '')[:100])}")
            mid = row.get("message_id")
            if isinstance(mid, int):
                rows.append([{"text": "↗️ پرش به پیام", "data": f"jump:{mid}"}])
        self.send_local(chat_id, "<b>🔍 نتایج</b>\n" + "\n".join(lines), buttons=rows or None)

    def run_self_test(self, chat_id: int | str) -> list[tuple[str, bool]]:
        """Execute live self-test strictly on owner chat and delete all temporary messages."""
        results: list[tuple[str, bool]] = []
        tmp_ids: list[int] = []

        def _check(name: str, fn: Callable[[], Any]) -> None:
            try:
                results.append((name, bool(fn())))
            except Exception:
                results.append((name, False))

        status = self.send_local(chat_id, "🧪 در حال خودآزمایی…")
        status_res = status.get("result")
        sid = status_res.get("message_id") if isinstance(status_res, dict) else None

        _check("getMe", lambda: self.transport.call("getMe", {}).get("ok"))

        def _test_send() -> bool:
            res = self.send_local(chat_id, "🧪 تست ارسال")
            inner = res.get("result")
            if isinstance(inner, dict) and isinstance(inner.get("message_id"), int):
                tmp_ids.append(int(inner["message_id"]))
            return bool(res.get("ok"))

        _check("send", _test_send)
        _check(
            "edit",
            lambda: (
                bool(tmp_ids)
                and self.transport.call(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": tmp_ids[0],
                        "text": "🧪 تست ویرایش",
                        "parse_mode": "HTML",
                    },
                    no_log=True,
                ).get("ok")
            ),
        )
        _check(
            "reaction",
            lambda: (
                bool(tmp_ids)
                and self.transport.call(
                    "setMessageReaction",
                    {
                        "chat_id": chat_id,
                        "message_id": tmp_ids[0],
                        "reaction": [{"type": "emoji", "emoji": "👌"}],
                    },
                ).get("ok")
            ),
        )
        _check(
            "typing",
            lambda: self.transport.call(
                "sendChatAction", {"chat_id": chat_id, "action": "typing"}
            ).get("ok"),
        )

        def _test_html_fallback() -> bool:
            res = self.send_local(chat_id, "<b>خراب")
            inner = res.get("result")
            if isinstance(inner, dict) and isinstance(inner.get("message_id"), int):
                tmp_ids.append(int(inner["message_id"]))
            return bool(res.get("ok"))

        _check("html fallback", _test_html_fallback)
        _check(
            "html_split",
            lambda: all(
                visible_len(chunk) <= self.config.limits.text_limit
                for chunk in html_split(
                    "<b>" + "واژه " * 2000 + "</b>", limit=self.config.limits.text_limit
                )
            ),
        )
        _check(
            "heartbeat",
            lambda: (
                (age := self.store.file_age(self.store.paths.loop_heartbeat)) is not None
                and age < self.config.timing.loop_hb_stale_s
            ),
        )

        for mid in tmp_ids:
            self.transport.call("deleteMessage", {"chat_id": chat_id, "message_id": mid})

        passed = sum(1 for _, ok in results if ok)
        lines = "\n".join(f"{'✅' if ok else '❌'} {name}" for name, ok in results)
        if isinstance(sid, int):
            self.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": sid,
                    "text": (
                        f"🧪 <b>{passed} / {len(results)} قبول</b>\n"
                        f"<blockquote expandable>{lines}</blockquote>"
                    ),
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard(
                        [[{"text": "🔄 اجرای دوباره", "data": "cmd:test"}]]
                    ),
                },
                no_log=True,
            )
        return results


def _format_clock(ts: float, tz_name: str, fmt: str) -> str:
    try:
        zone = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
    return datetime.fromtimestamp(ts, zone).strftime(fmt)
