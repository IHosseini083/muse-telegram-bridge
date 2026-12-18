"""History, files, bookmarks, prompt templates, topics, and undo command handlers."""

from __future__ import annotations

import html
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from telegram_bridge.domain.commands_registry import (
    CommandContext,
    CommandRegistry,
    normalize_persian,
)
from telegram_bridge.errors import classify_api_error
from telegram_bridge.models import InboxItem
from telegram_bridge.presentation.error_ui import format_user_error
from telegram_bridge.presentation.html_render import render_export_html
from telegram_bridge.presentation.i18n import t
from telegram_bridge.state.locking import ensure_private_dir, set_private_mode


class HistoryCommands:
    """Handles /new, /files, /history, /find, /export, /saved, /save, /prompts, /undo, /topic."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx

    def register(self, registry: CommandRegistry) -> None:
        registry.register(("/new",), group="history", handler=self._cmd_new)
        registry.register(("/files",), group="history", handler=self._cmd_files)
        registry.register(("/history",), group="history", handler=self._cmd_history)
        registry.register(("/find",), group="history", handler=self._cmd_find)
        registry.register(("/export",), group="history", handler=self._cmd_export)
        registry.register(("/saved", "/bookmark"), group="history", handler=self._cmd_saved)
        registry.register(("/save",), group="history", handler=self._cmd_save_prompt)
        registry.register(("/prompts",), group="history", handler=self._cmd_prompts)
        registry.register(("/undo",), group="history", handler=self._cmd_undo)
        registry.register(("/topic",), group="history", handler=self._cmd_topic)

    def _cmd_new(
        self, msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        self.ctx.store.append_jsonl_locked(
            self.ctx.store.paths.history,
            [
                {
                    "ts": time.time(),
                    "role": "marker",
                    "text": "[new conversation]",
                    "thread": msg.get("message_thread_id"),
                    "chat_id": chat_id,
                }
            ],
        )
        self.ctx.approvals.clear_grants()
        self.ctx.send_local(chat_id, t("cmd.new.done", lang))
        return []

    def _cmd_files(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        files = self.ctx.store.read_jsonl(self.ctx.store.paths.sent_files, limit=10)
        if not files:
            self.ctx.send_local(chat_id, t("files.empty", lang))
            return []
        default_name = t("files.default_name", lang)
        rows = [
            [{"text": f"📄 {str(f.get('name') or default_name)[:30]}", "data": f"file:{i}"}]
            for i, f in enumerate(reversed(files))
        ]
        self.ctx.send_local(chat_id, t("files.title", lang), buttons=rows)
        return []

    def _cmd_history(
        self, msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        thread_id = msg.get("message_thread_id")
        rows_raw = self.ctx.store.read_jsonl(self.ctx.store.paths.history, limit=40)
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
        ] or [t("history.empty", lang)]
        self.ctx.send_local(chat_id, t("history.title", lang, lines="\n".join(lines)))
        return []

    def _cmd_find(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, _lang: str
    ) -> list[InboxItem]:
        self.find_history(chat_id, args)
        return []

    def _cmd_export(
        self, msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        export_path = self.export_history(msg.get("message_thread_id"))
        caption = t("export.caption", lang)
        if self.ctx.send_media_fn is not None:
            res = self.ctx.send_media_fn(
                chat_id,
                "document",
                str(export_path),
                caption=caption,
                no_log=True,
            )
        else:
            res = self.ctx.transport.upload_file(
                "sendDocument",
                chat_id,
                "document",
                export_path,
                {"caption": caption, "parse_mode": "HTML"},
                no_log=True,
            )
        if not res.get("ok"):
            err_cls = str(res.get("error_class") or classify_api_error(res).value)
            body, btns = format_user_error(
                err_cls, lang, message_safe=True, retry_data="cmd:export"
            )
            self.ctx.send_local(chat_id, body, buttons=btns)
        return []

    def _cmd_saved(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        saved = self.ctx.store.read_list(self.ctx.store.paths.saved)
        if not saved:
            self.ctx.send_local(chat_id, t("saved.empty", lang))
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
        self.ctx.send_local(chat_id, t("saved.title", lang), buttons=rows)
        return []

    def _cmd_save_prompt(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        if "|" in args:
            name, body = (part.strip() for part in args.split("|", 1))
            if not name or not body:
                self.ctx.send_local(chat_id, t("prompts.usage", lang))
                return []
            self.ctx.store.update_list(
                self.ctx.store.paths.prompts,
                lambda cur: [*cur, {"name": name, "text": body}],
            )
            self.ctx.send_local(chat_id, t("prompts.saved", lang, name=html.escape(name)))
        else:
            self.ctx.send_local(chat_id, t("prompts.usage", lang))
        return []

    def _cmd_prompts(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        prompts = self.ctx.store.read_list(self.ctx.store.paths.prompts)
        if not prompts:
            self.ctx.send_local(chat_id, t("prompts.empty", lang))
            return []
        rows = [
            [
                {"text": f"📝 {str(p.get('name') or '')[:30]}", "data": f"pr:{i}"},
                {"text": "🗑", "data": f"prd:{i}"},
            ]
            for i, p in enumerate(prompts)
            if isinstance(p, Mapping)
        ]
        self.ctx.send_local(chat_id, t("prompts.title", lang), buttons=rows)
        return []

    def _cmd_undo(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        hist = self.ctx.store.read_jsonl(self.ctx.store.paths.history)
        last = next(
            (r for r in reversed(hist) if r.get("role") == "assistant" and r.get("message_id")),
            None,
        )
        if last is not None:
            self.ctx.send_local(
                chat_id,
                t("undo.confirm", lang),
                buttons=[
                    [
                        {"text": t("undo.btn.yes", lang), "data": f"undo:{last['message_id']}"},
                        {"text": t("undo.btn.no", lang), "data": "undo:0"},
                    ]
                ],
            )
        else:
            self.ctx.send_local(chat_id, t("undo.empty", lang))
        return []

    def _cmd_topic(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        name = args.strip() or t("topic.default_name", lang)
        res = self.ctx.transport.call("createForumTopic", {"chat_id": chat_id, "name": name})
        if res.get("ok"):
            self.ctx.send_local(chat_id, t("topic.created", lang, name=html.escape(name)))
        else:
            self.ctx.send_local(chat_id, t("topic.disabled", lang))
        return []

    def export_history(self, thread_id: int | str | None) -> Path:
        """Export current topic's conversation history to a private HTML file."""
        rows = [
            r
            for r in self.ctx.store.read_jsonl(self.ctx.store.paths.history)
            if r.get("role") in ("user", "assistant")
            and (thread_id is None or str(r.get("thread")) == str(thread_id))
        ]
        doc = render_export_html(rows, lang=self.ctx.language.resolve())
        ensure_private_dir(self.ctx.store.paths.exports_dir)
        out = self.ctx.store.paths.exports_dir / f"chat-{int(time.time())}.html"
        self.ctx.store.atomic_write_text(out, doc)
        set_private_mode(out, 0o600)
        return out

    def find_history(self, chat_id: int | str, query: str) -> None:
        """Search conversation history with Persian/Arabic normalization."""
        lang = self.ctx.language.resolve()
        if not query.strip():
            self.ctx.send_local(chat_id, t("find.usage", lang))
            return
        needle = normalize_persian(query)
        hits = [
            r
            for r in self.ctx.store.read_jsonl(self.ctx.store.paths.history)
            if needle in normalize_persian(str(r.get("text") or ""))
        ][-8:]
        if not hits:
            self.ctx.send_local(chat_id, t("find.empty", lang))
            return
        lines: list[str] = []
        rows: list[list[dict[str, Any]]] = []
        for row in hits:
            icon = "🧑" if row.get("role") == "user" else "🤖"
            lines.append(f"{icon} {html.escape(str(row.get('text') or '')[:100])}")
            mid = row.get("message_id")
            if isinstance(mid, int):
                rows.append([{"text": t("find.btn.jump", lang), "data": f"jump:{mid}"}])
        self.ctx.send_local(
            chat_id,
            t("find.title", lang, lines="\n".join(lines)),
            buttons=rows or None,
        )
