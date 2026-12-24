"""History, files, bookmarks, prompt templates, topics, and undo command handlers."""

from __future__ import annotations

import hashlib
import html
import logging
import math
import time
from collections import OrderedDict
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
from telegram_bridge.logging_utils import get_logger, log_event, scrub_secrets
from telegram_bridge.models import ButtonRows, InboxItem, InlineButton
from telegram_bridge.presentation.error_ui import format_user_error
from telegram_bridge.presentation.html_render import render_export_html
from telegram_bridge.presentation.i18n import bidi_ltr, format_digits, t
from telegram_bridge.state.locking import ensure_private_dir, set_private_mode
from telegram_bridge.tz import format_local_time, resolve_owner_timezone

_LOGGER = get_logger("telegram_bridge.commands.history")
_FIND_QUERY_CACHE_MAX = 64


def _positive_thread_id(raw: Any) -> int | None:
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    return None


def _short_button_text(text: str, limit: int = 20) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _format_file_size(size: Any) -> str:
    if not isinstance(size, (int, float)) or isinstance(size, bool) or size <= 0:
        return ""
    val = float(size)
    if val < 1024:
        return f"{int(val)} B"
    if val < 1024 * 1024:
        return f"{val / 1024:.1f} KB"
    return f"{val / (1024 * 1024):.1f} MB"


def format_relative_age(ts: Any, now: float, lang: str) -> str:
    """Format a unix timestamp as a compact localized relative age (`now`, `5m ago`, `2d ago`)."""
    if not isinstance(ts, (int, float)) or isinstance(ts, bool) or float(ts) <= 0.0:
        return ""
    delta = max(0.0, float(now) - float(ts))
    if delta < 60.0:
        return t("rel.just_now", lang)
    if delta < 3600.0:
        return t("rel.min_ago", lang, n=format_digits(int(delta // 60), lang))
    if delta < 86400.0:
        return t("rel.hr_ago", lang, n=format_digits(int(delta // 3600), lang))
    return t("rel.day_ago", lang, n=format_digits(int(delta // 86400), lang))


def _page_label(page: int, total_pages: int, lang: str) -> str:
    return t(
        "pager.page",
        lang,
        page=format_digits(page + 1, lang),
        total=format_digits(total_pages, lang),
    )


def _pager_row(
    page: int,
    total_pages: int,
    lang: str,
    older_data: str,
    newer_data: str,
) -> list[InlineButton]:
    row: list[InlineButton] = []
    if page + 1 < total_pages:
        row.append({"text": t("pager.older", lang), "data": older_data})
    if page > 0:
        row.append({"text": t("pager.newer", lang), "data": newer_data})
    return row


class HistoryCommands:
    """Handles /new, /files, /history, /find, /export, /saved, /save, /prompts, /undo, /topic."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx
        self._topic_retry_until_mono: float = 0.0
        self._find_queries: OrderedDict[str, str] = OrderedDict()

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

    def _cache_find_query(self, query: str) -> str:
        clean = query.strip()
        qid = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:8]
        self._find_queries[qid] = clean
        self._find_queries.move_to_end(qid)
        while len(self._find_queries) > _FIND_QUERY_CACHE_MAX:
            self._find_queries.popitem(last=False)
        return qid

    def lookup_find_query(self, qid: str) -> str | None:
        """Look up a previously paginated `/find` query token."""
        val = self._find_queries.get(qid)
        if val is not None:
            self._find_queries.move_to_end(qid)
        return val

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
        revoked_n = self.ctx.approvals.revoke_grant()
        if revoked_n > 0:
            grant_note = t("cmd.new.grants_revoked_n", lang, count=format_digits(revoked_n, lang))
        else:
            grant_note = t("cmd.new.grants_reset", lang)
        if new_tid is not None and topic_name:
            body = f"{t('cmd.new.done_topic', lang, name=html.escape(topic_name))}\n{grant_note}"
        elif failure_note:
            body = f"{t('cmd.new.done', lang)}\n{grant_note}\n{failure_note}"
        else:
            body = f"{t('cmd.new.done', lang)}\n{grant_note}"

        send_res = self.ctx.send_local(chat_id, body, thread_id=target_tid)
        if new_tid is not None and not send_res.get("thread_fallback"):
            sent_obj = send_res.get("result")
            sent_mid = sent_obj.get("message_id") if isinstance(sent_obj, Mapping) else None
            if isinstance(sent_mid, int) and not isinstance(sent_mid, bool):
                self.ctx.store.record_thread(sent_mid, new_tid)
        return []

    def render_files_page(
        self,
        lang: str,
        *,
        page: int = 0,
        page_size: int = 8,
        now: float | None = None,
    ) -> tuple[str, ButtonRows | None]:
        """Render paginated `/files` view with full filename, type/size/date, and short buttons."""
        current_ts = now if now is not None else time.time()
        files = self.ctx.store.read_jsonl(self.ctx.store.paths.sent_files, limit=100)
        if not files:
            return t("files.empty", lang), None
        rev = list(reversed(files))
        total_pages = max(1, math.ceil(len(rev) / page_size))
        cur_page = max(0, min(page, total_pages - 1))
        start = cur_page * page_size
        chunk = rev[start : start + page_size]

        settings = self.ctx.store.get_settings()
        zone, _tz_name, _ = resolve_owner_timezone(settings, self.ctx.config.timezone)
        default_name = t("files.default_name", lang)
        lines: list[str] = []
        rows: ButtonRows = []
        pair: list[InlineButton] = []
        for offset, rec in enumerate(chunk):
            global_idx = start + offset
            num = global_idx + 1
            raw_name = str(rec.get("name") or default_name)
            kind = str(rec.get("kind") or "document")
            kind_key = (
                f"files.kind.{kind}"
                if kind in ("document", "photo", "video", "animation")
                else "files.kind.document"
            )
            meta_parts = [t(kind_key, lang)]
            sz_str = _format_file_size(rec.get("size"))
            if sz_str:
                meta_parts.append(bidi_ltr(sz_str))
            rec_ts = rec.get("ts")
            if isinstance(rec_ts, (int, float)) and not isinstance(rec_ts, bool) and rec_ts > 0:
                meta_parts.append(bidi_ltr(format_local_time(float(rec_ts), zone, "%Y-%m-%d")))
                age = format_relative_age(rec_ts, current_ts, lang)
                if age:
                    meta_parts.append(age)
            lines.append(
                t(
                    "files.row",
                    lang,
                    idx=format_digits(num, lang),
                    name=html.escape(raw_name[:120]),
                    meta=" · ".join(meta_parts),
                )
            )
            pair.append(
                {
                    "text": f"📄 {format_digits(num, lang)}. {_short_button_text(raw_name, 16)}",
                    "data": f"file:{global_idx}",
                }
            )
            if len(pair) == 2:
                rows.append(pair)
                pair = []
        if pair:
            rows.append(pair)
        pager = _pager_row(
            cur_page,
            total_pages,
            lang,
            older_data=f"files:p:{cur_page + 1}",
            newer_data=f"files:p:{cur_page - 1}",
        )
        if pager:
            rows.append(pager)
        text = t(
            "files.title_paged",
            lang,
            page=_page_label(cur_page, total_pages, lang),
            lines="\n".join(lines),
        )
        return text, rows or None

    def _cmd_files(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        text, buttons = self.render_files_page(lang, page=0)
        self.ctx.send_local(chat_id, text, buttons=buttons)
        return []

    def render_history_page(
        self,
        thread_id: int | str | None,
        lang: str,
        *,
        page: int = 0,
        page_size: int = 8,
        now: float | None = None,
    ) -> tuple[str, ButtonRows | None]:
        """Render a paginated `/history` view with relative timestamps (newest page first)."""
        current_ts = now if now is not None else time.time()
        rows_raw = self.ctx.store.read_jsonl(self.ctx.store.paths.history, limit=200)
        hist = [
            r
            for r in rows_raw
            if r.get("role") in ("user", "assistant")
            and (thread_id is None or str(r.get("thread")) == str(thread_id))
        ]
        if not hist:
            return t("history.empty", lang), None
        total_pages = max(1, math.ceil(len(hist) / page_size))
        cur_page = max(0, min(page, total_pages - 1))
        end_idx = len(hist) - cur_page * page_size
        start_idx = max(0, end_idx - page_size)
        chunk = hist[start_idx:end_idx]

        lines: list[str] = []
        for rec in chunk:
            icon = "🧑" if rec.get("role") == "user" else "🤖"
            age = format_relative_age(rec.get("ts"), current_ts, lang)
            age_part = f" <i>({age})</i>" if age else ""
            lines.append(f"{icon}{age_part} {html.escape(str(rec.get('text') or '')[:120])}")

        tid_suffix = f":{thread_id}" if thread_id is not None else ""
        pager = _pager_row(
            cur_page,
            total_pages,
            lang,
            older_data=f"hist:p:{cur_page + 1}{tid_suffix}",
            newer_data=f"hist:p:{cur_page - 1}{tid_suffix}",
        )
        buttons: ButtonRows | None = [pager] if pager else None
        text = t(
            "history.title_paged",
            lang,
            page=_page_label(cur_page, total_pages, lang),
            lines="\n".join(lines),
        )
        return text, buttons

    def _cmd_history(
        self, msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        text, buttons = self.render_history_page(msg.get("message_thread_id"), lang, page=0)
        self.ctx.send_local(chat_id, text, buttons=buttons)
        return []

    def _cmd_find(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, _lang: str
    ) -> list[InboxItem]:
        self.find_history(chat_id, args)
        return []

    def export_history_with_meta(
        self, thread_id: int | str | None, lang: str | None = None
    ) -> tuple[Path, int, str]:
        """Export history to a private HTML file returning `(path, count, date_range)`."""
        ui_lang = lang or self.ctx.language.resolve()
        rows = [
            r
            for r in self.ctx.store.read_jsonl(self.ctx.store.paths.history)
            if r.get("role") in ("user", "assistant")
            and (thread_id is None or str(r.get("thread")) == str(thread_id))
        ]
        settings = self.ctx.store.get_settings()
        zone, _tz_name, _ = resolve_owner_timezone(settings, self.ctx.config.timezone)
        timestamps = [
            float(r["ts"])
            for r in rows
            if isinstance(r.get("ts"), (int, float))
            and not isinstance(r.get("ts"), bool)
            and float(r["ts"]) > 0
        ]
        if timestamps:
            d_min = format_local_time(min(timestamps), zone, "%Y-%m-%d")
            d_max = format_local_time(max(timestamps), zone, "%Y-%m-%d")
            date_disp = d_min if d_min == d_max else f"{d_min} – {d_max}"
            date_slug = d_min if d_min == d_max else f"{d_min}_to_{d_max}"
        else:
            date_disp = t("export.date_empty", ui_lang)
            date_slug = format_local_time(time.time(), zone, "%Y-%m-%d")

        count = len(rows)
        doc = render_export_html(rows, lang=ui_lang)
        ensure_private_dir(self.ctx.store.paths.exports_dir)
        out = self.ctx.store.paths.exports_dir / f"chat-{date_slug}-{count}msgs.html"
        self.ctx.store.atomic_write_text(out, doc)
        set_private_mode(out, 0o600)
        return out, count, date_disp

    def _cmd_export(
        self, msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        export_path, count, date_range = self.export_history_with_meta(
            msg.get("message_thread_id"), lang=lang
        )
        caption = t(
            "export.caption_detail",
            lang,
            count=format_digits(count, lang),
            date_range=bidi_ltr(html.escape(date_range)),
        )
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

    def render_saved_view(self, lang: str) -> tuple[str, ButtonRows | None]:
        """Render `/saved` list with confirmation-gated delete buttons."""
        saved = self.ctx.store.read_list(self.ctx.store.paths.saved)
        if not saved:
            return t("saved.empty", lang), None
        recent = saved[-10:]
        base_idx = len(saved) - len(recent)
        lines: list[str] = []
        rows: ButtonRows = []
        for offset, entry in enumerate(recent):
            if not isinstance(entry, Mapping):
                continue
            token = str(entry.get("id") or (base_idx + offset))
            full_text = str(entry.get("text") or "")
            short = _short_button_text(full_text, 20)
            num_s = format_digits(offset + 1, lang)
            lines.append(f"{num_s}. {html.escape(full_text[:80])}")
            rows.append(
                [
                    {"text": f"⭐ {num_s}. {short}", "data": f"sv:{token}"},
                    {"text": "🗑", "data": f"svd:ask:{token}"},
                ]
            )
        body = t("saved.title", lang) + ("\n" + "\n".join(lines) if lines else "")
        return body, rows

    def _cmd_saved(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        body, rows = self.render_saved_view(lang)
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

    def render_prompts_view(self, lang: str) -> tuple[str, ButtonRows | None]:
        """Render `/prompts` list with confirmation-gated delete buttons."""
        prompts = self.ctx.store.read_list(self.ctx.store.paths.prompts)
        if not prompts:
            return t("prompts.empty", lang), None
        rows: ButtonRows = [
            [
                {
                    "text": f"📝 {_short_button_text(str(p.get('name') or ''), 20)}",
                    "data": f"pr:{i}",
                },
                {"text": "🗑", "data": f"prd:ask:{i}"},
            ]
            for i, p in enumerate(prompts)
            if isinstance(p, Mapping)
        ]
        return t("prompts.title", lang), rows

    def _cmd_prompts(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        body, rows = self.render_prompts_view(lang)
        self.ctx.send_local(chat_id, body, buttons=rows)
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
            raw_preview = " ".join(str(last.get("text") or "").split())[:120]
            preview = html.escape(raw_preview or "—")
            self.ctx.send_local(
                chat_id,
                t("undo.confirm", lang, preview=preview),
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
            return []

        code = res.get("error_code")
        desc = scrub_secrets(str(res.get("description") or "")).strip()
        params = res.get("parameters")
        retry_after_raw = params.get("retry_after") if isinstance(params, Mapping) else None
        if code == 429 and retry_after_raw is not None:
            try:
                wait_s = max(1, math.ceil(float(retry_after_raw)))
                self.ctx.send_local(chat_id, t("cmd.new.topic_rate_limited", lang, seconds=wait_s))
                return []
            except (TypeError, ValueError):
                pass
        low_desc = desc.lower()
        if any(tok in low_desc for tok in ("topic", "forum", "not enabled", "not a forum")):
            self.ctx.send_local(chat_id, t("topic.disabled", lang))
        elif any(
            tok in low_desc
            for tok in ("not enough rights", "permission", "administrator", "forbidden")
        ):
            self.ctx.send_local(chat_id, t("topic.no_permission", lang))
        else:
            reason_safe = bidi_ltr(html.escape((desc or "unknown error")[:140]))
            self.ctx.send_local(chat_id, t("topic.failed_reason", lang, reason=reason_safe))
        return []

    def export_history(self, thread_id: int | str | None) -> Path:
        """Export current topic's conversation history to a private HTML file."""
        out, _count, _range = self.export_history_with_meta(thread_id)
        return out

    def render_find_page(
        self,
        query: str,
        lang: str,
        *,
        page: int = 0,
        page_size: int = 8,
        qid: str | None = None,
        now: float | None = None,
    ) -> tuple[str, ButtonRows | None]:
        """Search history with Persian/Arabic normalization, numbered jumps, and pagination."""
        current_ts = now if now is not None else time.time()
        clean = query.strip()
        if not clean:
            return t("find.usage", lang), None
        eff_qid = qid or self._cache_find_query(clean)
        needle = normalize_persian(clean)
        hits = [
            r
            for r in self.ctx.store.read_jsonl(self.ctx.store.paths.history)
            if needle in normalize_persian(str(r.get("text") or ""))
        ]
        if not hits:
            return t("find.empty", lang), None
        total_pages = max(1, math.ceil(len(hits) / page_size))
        cur_page = max(0, min(page, total_pages - 1))
        end_idx = len(hits) - cur_page * page_size
        start_idx = max(0, end_idx - page_size)
        chunk = hits[start_idx:end_idx]

        lines: list[str] = []
        rows: ButtonRows = []
        pair: list[InlineButton] = []
        for idx, row in enumerate(chunk, start=1):
            icon = "🧑" if row.get("role") == "user" else "🤖"
            age = format_relative_age(row.get("ts"), current_ts, lang)
            age_part = f" <i>({age})</i>" if age else ""
            raw_text = str(row.get("text") or "")
            num_s = format_digits(idx, lang)
            lines.append(f"{num_s}. {icon}{age_part} {html.escape(raw_text[:100])}")
            mid = row.get("message_id")
            if isinstance(mid, int):
                pair.append(
                    {
                        "text": t(
                            "find.btn.jump_num",
                            lang,
                            idx=num_s,
                            label=_short_button_text(raw_text, 14),
                        ),
                        "data": f"jump:{mid}",
                    }
                )
                if len(pair) == 2:
                    rows.append(pair)
                    pair = []
        if pair:
            rows.append(pair)
        pager = _pager_row(
            cur_page,
            total_pages,
            lang,
            older_data=f"find:p:{eff_qid}:{cur_page + 1}",
            newer_data=f"find:p:{eff_qid}:{cur_page - 1}",
        )
        if pager:
            rows.append(pager)
        text = t(
            "find.title_paged",
            lang,
            page=_page_label(cur_page, total_pages, lang),
            lines="\n".join(lines),
        )
        return text, rows or None

    def find_history(self, chat_id: int | str, query: str) -> None:
        """Search conversation history with Persian/Arabic normalization."""
        lang = self.ctx.language.resolve()
        text, buttons = self.render_find_page(query, lang, page=0)
        self.ctx.send_local(chat_id, text, buttons=buttons)
