"""History, files, bookmarks, prompt templates, topics, and undo command handlers."""

from __future__ import annotations

import html
import logging
import math
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from telegram_bridge.domain.commands_registry import (
    CommandContext,
    CommandRegistry,
    _as_map,
    normalize_persian,
)
from telegram_bridge.errors import classify_api_error
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.models import InboxItem
from telegram_bridge.presentation.error_ui import format_user_error
from telegram_bridge.presentation.html_render import render_export_html
from telegram_bridge.presentation.i18n import t
from telegram_bridge.state.locking import ensure_private_dir, set_private_mode
from telegram_bridge.tz import format_local_time, resolve_owner_timezone

_LOGGER = get_logger("telegram_bridge.commands.history")


def _positive_thread_id(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return None


def _short_button_text(text: str, limit: int = 20) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


class HistoryCommands:
    """Handles /new, /files, /history, /find, /export, /saved, /save, /prompts, /undo, /topic."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx
        self._topic_retry_until_mono: float = 0.0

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

    def _maybe_create_auto_topic(
        self,
        msg: Mapping[str, Any],
        chat_id: int | str,
        lang: str,
    ) -> tuple[int | None, str | None, str | None]:
        """Create a dated private-chat topic for `/new` when `auto_topic` is enabled.

        Returns `(new_thread_id, topic_name, failure_note)`. Never runs for groups,
        callbacks, non-owners, or existing threads; honors `retry_after` in full
        without blocking or retry loops.
        """
        settings = self.ctx.store.get_settings()
        if not settings.get("auto_topic", False):
            return None, None, None
        if msg.get("_from_callback"):
            return None, None, None
        if not isinstance(msg.get("from"), Mapping):
            return None, None, None
        chat = _as_map(msg.get("chat"))
        if chat.get("type") != "private":
            return None, None, None
        if isinstance(chat_id, bool) or str(chat_id) != str(self.ctx.config.owner_id):
            return None, None, None
        if _positive_thread_id(msg.get("message_thread_id")) is not None:
            return None, None, None

        mono_now = time.monotonic()
        if self._topic_retry_until_mono > mono_now:
            wait_s = max(1, math.ceil(self._topic_retry_until_mono - mono_now))
            return None, None, t("cmd.new.topic_rate_limited", lang, seconds=wait_s)

        now = time.time()
        zone, tz_name, tz_err = resolve_owner_timezone(settings, self.ctx.config.timezone)
        stamp = format_local_time(now, zone, "%Y-%m-%d %H:%M")
        if tz_err is not None and tz_name == "UNSET":
            stamp = f"{stamp} UTC"
        max_len = max(1, self.ctx.config.limits.topic_name_max)
        topic_name = t("topic.auto_name", lang, stamp=stamp).strip()[:max_len] or stamp[:max_len]

        res = self.ctx.transport.call(
            "createForumTopic",
            {"chat_id": chat_id, "name": topic_name},
        )
        result = res.get("result")
        new_tid = (
            _positive_thread_id(result.get("message_thread_id"))
            if isinstance(result, Mapping)
            else None
        )
        if res.get("ok") and new_tid is not None:
            self.ctx.store.record_topic(
                new_tid,
                chat_id,
                name=topic_name,
                source="auto_new",
                created_at=now,
            )
            return new_tid, topic_name, None

        code = res.get("error_code")
        desc = str(res.get("description") or "")
        params = res.get("parameters")
        retry_after_raw = params.get("retry_after") if isinstance(params, Mapping) else None
        retry_after: float | None = None
        if retry_after_raw is not None:
            try:
                parsed = float(retry_after_raw)
                if parsed > 0:
                    retry_after = parsed
            except (TypeError, ValueError):
                retry_after = None

        err_cls = str(res.get("error_class") or classify_api_error(res).value)
        log_event(
            _LOGGER,
            logging.WARNING,
            "api_error",
            method="createForumTopic",
            error_class=err_cls,
            error_code=code,
            retry_after=retry_after,
            description=desc[:200],
        )
        if code == 429 and retry_after is not None:
            self._topic_retry_until_mono = mono_now + retry_after
            wait_s = max(1, math.ceil(retry_after))
            return None, None, t("cmd.new.topic_rate_limited", lang, seconds=wait_s)
        low_desc = desc.lower()
        if any(tok in low_desc for tok in ("topic", "forum", "not enabled")):
            return None, None, t("topic.disabled", lang)
        return None, None, t("cmd.new.topic_failed", lang)

    def _cmd_new(
        self, msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        existing_tid = _positive_thread_id(msg.get("message_thread_id"))
        new_tid: int | None = None
        topic_name: str | None = None
        failure_note: str | None = None
        if existing_tid is None:
            new_tid, topic_name, failure_note = self._maybe_create_auto_topic(msg, chat_id, lang)

        target_tid = new_tid if new_tid is not None else existing_tid
        self.ctx.store.append_jsonl_locked(
            self.ctx.store.paths.history,
            [
                {
                    "ts": time.time(),
                    "role": "marker",
                    "text": "[new conversation]",
                    "thread": target_tid,
                    "chat_id": chat_id,
                }
            ],
        )
        self.ctx.approvals.clear_grants()
        if new_tid is not None and topic_name:
            body = t("cmd.new.done_topic", lang, name=html.escape(topic_name))
        elif failure_note:
            body = f"{t('cmd.new.done', lang)}\n{failure_note}"
        else:
            body = t("cmd.new.done", lang)

        send_res = self.ctx.send_local(chat_id, body, thread_id=target_tid)
        if new_tid is not None and not send_res.get("thread_fallback"):
            sent_obj = send_res.get("result")
            sent_mid = sent_obj.get("message_id") if isinstance(sent_obj, Mapping) else None
            if isinstance(sent_mid, int) and not isinstance(sent_mid, bool):
                self.ctx.store.record_thread(sent_mid, new_tid)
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
        lines: list[str] = []
        rows = []
        for offset, entry in enumerate(recent):
            if not isinstance(entry, Mapping):
                continue
            token = str(entry.get("id") or (base_idx + offset))
            full_text = str(entry.get("text") or "")
            short = _short_button_text(full_text, 20)
            lines.append(f"{offset + 1}. {html.escape(full_text[:80])}")
            rows.append(
                [
                    {"text": f"⭐ {offset + 1}. {short}", "data": f"sv:{token}"},
                    {"text": "🗑", "data": f"svd:{token}"},
                ]
            )
        body = t("saved.title", lang) + ("\n" + "\n".join(lines) if lines else "")
        self.ctx.send_local(chat_id, body, buttons=rows)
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
                {
                    "text": f"📝 {_short_button_text(str(p.get('name') or ''), 20)}",
                    "data": f"pr:{i}",
                },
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
        max_len = max(1, self.ctx.config.limits.topic_name_max)
        name = (args.strip() or t("topic.default_name", lang))[:max_len]
        res = self.ctx.transport.call("createForumTopic", {"chat_id": chat_id, "name": name})
        if res.get("ok"):
            result = res.get("result")
            tid = (
                _positive_thread_id(result.get("message_thread_id"))
                if isinstance(result, Mapping)
                else None
            )
            if tid is not None:
                self.ctx.store.record_topic(tid, chat_id, name=name, source="manual")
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
