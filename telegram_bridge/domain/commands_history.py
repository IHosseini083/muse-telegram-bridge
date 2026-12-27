"""History, files, bookmarks, prompt templates, topics, and undo command handlers."""

from __future__ import annotations

import hashlib
import html
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from telegram_bridge.domain.commands_registry import (
    CommandContext,
    CommandRegistry,
    _as_map,
    normalize_persian,
)
from telegram_bridge.domain.muse_continuity import extract_file_id
from telegram_bridge.domain.prompt_library import (
    filter_prompts,
    is_shortcut_reserved,
    list_prompt_folders,
    normalize_prompt_record,
    parse_prompt_header,
    resolve_prompt_index,
)
from telegram_bridge.domain.security import SecretGuard
from telegram_bridge.domain.semantic_search import SEMANTIC_SCOPES
from telegram_bridge.errors import classify_api_error
from telegram_bridge.logging_utils import get_logger, log_event, scrub_secrets
from telegram_bridge.models import ButtonRows, InboxItem, InlineButton
from telegram_bridge.presentation.error_explain import clean_error_detail, explain_error
from telegram_bridge.presentation.error_ui import format_user_error
from telegram_bridge.presentation.html_render import render_export_html
from telegram_bridge.presentation.i18n import bidi_ltr, format_digits, t
from telegram_bridge.state.locking import ensure_private_dir, set_private_mode
from telegram_bridge.tz import format_local_time, resolve_owner_timezone

_LOGGER = get_logger("telegram_bridge.commands.history")
_FIND_QUERY_CACHE_MAX = 64
_FILES_QUERY_CACHE_MAX = 64
_FILTER_ROLES: tuple[str, ...] = ("all", "user", "assistant")
_FILTER_DAYS: tuple[int, ...] = (0, 1, 7, 30)
_FILES_KINDS: tuple[str, ...] = ("all", "document", "photo", "video", "audio", "voice")
_FILES_KIND_ALIASES: dict[str, str] = {
    "all": "all",
    "doc": "document",
    "docs": "document",
    "document": "document",
    "photo": "photo",
    "img": "photo",
    "image": "photo",
    "pic": "photo",
    "video": "video",
    "vid": "video",
    "audio": "audio",
    "voice": "voice",
}
_PERSIAN_ARABIC_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
_FORUM_DISABLED_TOKENS: tuple[str, ...] = (
    "not a forum",
    "topics_disabled",
    "forum_not_enabled",
    "not enabled",
    "chat_not_forum",
    "topics are not enabled",
    "can't create forum topic",
)


def _ascii_digits(text: str) -> str:
    return text.translate(_PERSIAN_ARABIC_DIGITS)


def _parse_topic_int(raw: str) -> int | None:
    cleaned = _ascii_digits(raw.strip().lstrip("#"))
    if cleaned.isdigit():
        val = int(cleaned)
        if val > 0:
            return val
    return None


@dataclass(frozen=True, slots=True)
class FindQueryState:
    """Cached `/find` query plus active role, date, and topic filters."""

    query: str
    role: str = "all"
    days: int = 0
    since_ts: float | None = None
    thread_id: int | str | None = None
    origin_thread_id: int | str | None = None


@dataclass(frozen=True, slots=True)
class FilesQueryState:
    """Cached `/files` search query and kind filter."""

    query: str = ""
    kind: str = "all"


def parse_files_filters(raw_args: str) -> tuple[str, str]:
    """Extract optional `type:`/`kind:` filter token and remaining search query for `/files`."""
    kind = "all"
    kept: list[str] = []
    for tok in raw_args.split():
        low = tok.lower()
        if low.startswith(("type:", "kind:")):
            val = low.split(":", 1)[1].strip()
            mapped = _FILES_KIND_ALIASES.get(val)
            if mapped is not None:
                kind = mapped
                continue
        kept.append(tok)
    return kind, " ".join(kept)


def parse_days_token(raw: str, zone: ZoneInfo) -> tuple[int, float | None] | None:
    """Parse a serialized history/find days token (non-negative int or `YYYY-MM-DD`)."""
    cleaned = _ascii_digits(raw.strip())
    if cleaned.isdigit():
        return int(cleaned), None
    try:
        dt = datetime.strptime(cleaned, "%Y-%m-%d").replace(tzinfo=zone)
    except ValueError:
        return None
    return 0, dt.timestamp()


def _encode_days_token(days: int, since_ts: float | None, zone: ZoneInfo) -> str:
    if days == 0 and since_ts is not None:
        return format_local_time(since_ts, zone, "%Y-%m-%d")
    return str(days)


def parse_history_filters(
    raw_args: str,
    *,
    default_thread: int | str | None,
    zone: ZoneInfo,
    now_ts: float,
    topic_resolver: Callable[[str], int | None] | None = None,
) -> tuple[str, str, int, float | None, int | str | None]:
    """Extract `from:`/`role:`, `since:`, and `topic:` tokens from query text."""
    role = "all"
    days = 0
    since_ts: float | None = None
    thread_id: int | str | None = default_thread
    kept: list[str] = []
    for tok in raw_args.split():
        low = tok.lower()
        if low.startswith(("from:", "role:")):
            val = low.split(":", 1)[1]
            if val in ("me", "user", "owner"):
                role = "user"
            elif val in ("bot", "muse", "assistant"):
                role = "assistant"
            elif val == "all":
                role = "all"
            else:
                kept.append(tok)
        elif low.startswith("since:"):
            val = _ascii_digits(low.split(":", 1)[1])
            if val == "today":
                local_now = datetime.fromtimestamp(now_ts, zone)
                since_ts = datetime(
                    local_now.year, local_now.month, local_now.day, tzinfo=zone
                ).timestamp()
                days = 1
            elif val.endswith("d") and val[:-1].isdigit():
                n = int(val[:-1])
                if n > 0:
                    days = n
                    since_ts = now_ts - n * 86400.0
                else:
                    kept.append(tok)
            else:
                try:
                    dt = datetime.strptime(val, "%Y-%m-%d").replace(tzinfo=zone)
                    since_ts = dt.timestamp()
                    days = 0
                except ValueError:
                    kept.append(tok)
        elif low.startswith("topic:"):
            raw_val = tok.split(":", 1)[1]
            val = raw_val.lower()
            if val == "all":
                thread_id = None
            elif val == "here":
                thread_id = default_thread
            else:
                parsed_tid = _parse_topic_int(val)
                if parsed_tid is None and topic_resolver is not None:
                    parsed_tid = topic_resolver(raw_val)
                if parsed_tid is not None:
                    thread_id = parsed_tid
                else:
                    kept.append(tok)
        else:
            kept.append(tok)
    return " ".join(kept), role, days, since_ts, thread_id


def _days_cutoff(days: int, since_ts: float | None, zone: ZoneInfo, now_ts: float) -> float | None:
    if since_ts is not None:
        return since_ts
    if days == 1:
        local_now = datetime.fromtimestamp(now_ts, zone)
        return datetime(local_now.year, local_now.month, local_now.day, tzinfo=zone).timestamp()
    if days > 1:
        return now_ts - timedelta(days=days).total_seconds()
    return None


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
        self._find_queries: OrderedDict[str, FindQueryState] = OrderedDict()
        self._files_queries: OrderedDict[str, FilesQueryState] = OrderedDict()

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
        registry.register(("/topic", "/topics"), group="history", handler=self._cmd_topic)
        registry.register(("/private",), group="history", handler=self._cmd_private)
        registry.register(("/muse",), group="history", handler=self._cmd_muse)

    def _cache_files_state(self, state: FilesQueryState, *, qid: str | None = None) -> str:
        clean = state.query.strip()
        if qid is not None:
            eff_qid = qid
        else:
            key_src = f"{clean}\0{state.kind}"
            eff_qid = hashlib.sha256(key_src.encode("utf-8")).hexdigest()[:8]
        self._files_queries[eff_qid] = FilesQueryState(query=clean, kind=state.kind)
        self._files_queries.move_to_end(eff_qid)
        while len(self._files_queries) > _FILES_QUERY_CACHE_MAX:
            self._files_queries.popitem(last=False)
        return eff_qid

    def lookup_files_state(self, qid: str) -> FilesQueryState | None:
        """Look up a previously cached `/files` search/filter state."""
        val = self._files_queries.get(qid)
        if val is not None:
            self._files_queries.move_to_end(qid)
        return val

    def _cache_find_state(self, state: FindQueryState, *, qid: str | None = None) -> str:
        clean = state.query.strip()
        if qid is not None:
            eff_qid = qid
        else:
            key_src = (
                f"{clean}\0{state.role}\0{state.days}\0{state.since_ts}"
                f"\0{state.thread_id}\0{state.origin_thread_id}"
            )
            eff_qid = hashlib.sha256(key_src.encode("utf-8")).hexdigest()[:8]
        self._find_queries[eff_qid] = FindQueryState(
            query=clean,
            role=state.role,
            days=state.days,
            since_ts=state.since_ts,
            thread_id=state.thread_id,
            origin_thread_id=state.origin_thread_id,
        )
        self._find_queries.move_to_end(eff_qid)
        while len(self._find_queries) > _FIND_QUERY_CACHE_MAX:
            self._find_queries.popitem(last=False)
        return eff_qid

    def lookup_find_state(self, qid: str) -> FindQueryState | None:
        """Look up a previously cached `/find` query and filter state."""
        val = self._find_queries.get(qid)
        if val is not None:
            self._find_queries.move_to_end(qid)
        return val

    def lookup_find_query(self, qid: str) -> str | None:
        """Look up a previously paginated `/find` query token."""
        state = self.lookup_find_state(qid)
        return state.query if state is not None else None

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
                status="open",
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

    def _files_meta_maps(self) -> tuple[dict[str, dict[str, Any]], dict[int, str]]:
        prov_raw = self.ctx.muse_continuity.get_file_provenance_map()
        prov_map: dict[str, dict[str, Any]] = {k: dict(v) for k, v in prov_raw.items()}
        topic_names: dict[int, str] = {}
        for item in self.ctx.store.list_topics():
            t_name = str(item.get("name") or "").strip()
            if t_name:
                topic_names[int(item["thread"])] = t_name
        return prov_map, topic_names

    def render_files_page(
        self,
        lang: str,
        *,
        page: int = 0,
        page_size: int = 8,
        kind: str = "all",
        query: str = "",
        qid: str | None = None,
        now: float | None = None,
    ) -> tuple[str, ButtonRows | None]:
        """Render paginated `/files` library with search, type filter, and provenance."""
        current_ts = now if now is not None else time.time()
        files = self.ctx.store.read_jsonl(self.ctx.store.paths.sent_files, limit=200)
        if not files:
            return t("files.empty", lang), None
        eff_kind = kind if kind in _FILES_KINDS else "all"
        clean_q = query.strip()
        needle = normalize_persian(clean_q)
        prov_map, topic_names = self._files_meta_maps()
        rev = list(reversed(files))
        default_name = t("files.default_name", lang)

        matched: list[tuple[int, dict[str, Any], dict[str, Any]]] = []
        for rev_idx, rec in enumerate(rev):
            rec_kind = str(rec.get("kind") or "document")
            if eff_kind != "all" and rec_kind != eff_kind:
                continue
            fid = str(rec.get("file_id") or "")
            prov = prov_map.get(fid, {})
            if needle:
                raw_tid = prov.get("thread_id")
                t_name = (
                    topic_names.get(int(raw_tid), "")
                    if isinstance(raw_tid, int) and raw_tid > 0
                    else ""
                )
                haystack = " ".join(
                    str(x)
                    for x in (
                        rec.get("name") or "",
                        rec.get("caption") or "",
                        prov.get("source") or "",
                        prov.get("space") or "",
                        prov.get("workspace_path") or "",
                        t_name,
                    )
                    if x
                )
                if needle not in normalize_persian(haystack):
                    continue
            matched.append((rev_idx, rec, prov))

        is_filtered = eff_kind != "all" or bool(clean_q)
        eff_qid = self._cache_files_state(FilesQueryState(query=clean_q, kind=eff_kind), qid=qid)
        next_kind = _FILES_KINDS[(_FILES_KINDS.index(eff_kind) + 1) % len(_FILES_KINDS)]
        filter_row: list[InlineButton] = [
            {
                "text": f"📂 {t(f'files.kind.{eff_kind}', lang)}",
                "data": f"files:f:{eff_qid}:{next_kind}:0",
            }
        ]
        summary = ""
        if is_filtered:
            parts: list[str] = []
            if eff_kind != "all":
                parts.append(t(f"files.kind.{eff_kind}", lang))
            if clean_q:
                parts.append(f"“{html.escape(clean_q[:40])}”")
            summary = t("files.filter_summary", lang, parts=" · ".join(parts))

        if not matched:
            body = (
                f"{summary}\n{t('files.filter_empty', lang)}"
                if summary
                else t("files.filter_empty", lang)
            )
            return body, [filter_row]

        total_pages = max(1, math.ceil(len(matched) / page_size))
        cur_page = max(0, min(page, total_pages - 1))
        start = cur_page * page_size
        chunk = matched[start : start + page_size]

        settings = self.ctx.store.get_settings()
        zone, _tz_name, _ = resolve_owner_timezone(settings, self.ctx.config.timezone)
        lines: list[str] = [summary] if summary else []
        rows: ButtonRows = []
        for offset, (rev_idx, rec, prov) in enumerate(chunk):
            num = start + offset + 1
            raw_name = str(rec.get("name") or default_name)
            rec_kind = str(rec.get("kind") or "document")
            kind_key = (
                f"files.kind.{rec_kind}"
                if rec_kind
                in ("document", "photo", "video", "animation", "audio", "voice", "video_note")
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
            prov_src = str(prov.get("source") or "").strip().lower()
            if prov_src in ("worker", "auto_file", "export", "artifact", "cli"):
                meta_parts.append(t(f"files.source.{prov_src}", lang))
            raw_tid = prov.get("thread_id")
            if isinstance(raw_tid, int) and raw_tid > 0:
                t_disp = topic_names.get(raw_tid) or f"#{raw_tid}"
                meta_parts.append(bidi_ltr(html.escape(t_disp)))
            if prov.get("space"):
                meta_parts.append(html.escape(str(prov["space"])[:30]))
            ws_path = str(prov.get("workspace_path") or "").strip()
            if ws_path:
                meta_parts.append(f"<code>{bidi_ltr(html.escape(ws_path[:48]))}</code>")

            lines.append(
                t(
                    "files.row",
                    lang,
                    idx=format_digits(num, lang),
                    name=html.escape(raw_name[:120]),
                    meta=" · ".join(meta_parts),
                )
            )
            short_btn = _short_button_text(raw_name, 16)
            rows.append(
                [
                    {
                        "text": f"📄 {format_digits(num, lang)}. {short_btn}",
                        "data": f"file:{rev_idx}",
                    },
                    {"text": "ℹ️", "data": f"file:info:{rev_idx}"},
                ]
            )
        rows.append(filter_row)
        older_data = (
            f"files:f:{eff_qid}:{eff_kind}:{cur_page + 1}"
            if is_filtered
            else f"files:p:{cur_page + 1}"
        )
        newer_data = (
            f"files:f:{eff_qid}:{eff_kind}:{cur_page - 1}"
            if is_filtered
            else f"files:p:{cur_page - 1}"
        )
        pager = _pager_row(
            cur_page,
            total_pages,
            lang,
            older_data=older_data,
            newer_data=newer_data,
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

    def render_file_detail(
        self,
        rev_idx: int,
        lang: str,
        *,
        now: float | None = None,
    ) -> tuple[str, ButtonRows] | None:
        """Render full metadata/provenance card for one `/files` library item."""
        files = self.ctx.store.read_jsonl(self.ctx.store.paths.sent_files, limit=200)
        rev = list(reversed(files))
        if rev_idx < 0 or rev_idx >= len(rev):
            return None
        current_ts = now if now is not None else time.time()
        rec = rev[rev_idx]
        prov_map, topic_names = self._files_meta_maps()
        fid = str(rec.get("file_id") or "")
        prov = prov_map.get(fid, {})
        settings = self.ctx.store.get_settings()
        zone, _tz_name, _ = resolve_owner_timezone(settings, self.ctx.config.timezone)

        raw_name = str(rec.get("name") or t("files.default_name", lang))
        rec_kind = str(rec.get("kind") or "document")
        kind_key = (
            f"files.kind.{rec_kind}"
            if rec_kind
            in ("document", "photo", "video", "animation", "audio", "voice", "video_note")
            else "files.kind.document"
        )
        meta_parts = [t(kind_key, lang)]
        sz_str = _format_file_size(rec.get("size"))
        if sz_str:
            meta_parts.append(bidi_ltr(sz_str))
        rec_ts = rec.get("ts")
        if isinstance(rec_ts, (int, float)) and not isinstance(rec_ts, bool) and rec_ts > 0:
            meta_parts.append(bidi_ltr(format_local_time(float(rec_ts), zone, "%Y-%m-%d %H:%M")))
            age = format_relative_age(rec_ts, current_ts, lang)
            if age:
                meta_parts.append(age)

        lines: list[str] = [
            t("files.detail.title", lang, name=html.escape(raw_name[:120])),
            " · ".join(meta_parts),
        ]
        prov_src = str(prov.get("source") or "").strip().lower()
        if prov_src in ("worker", "auto_file", "export", "artifact", "cli"):
            lines.append(t("files.detail.source", lang, source=t(f"files.source.{prov_src}", lang)))
        raw_tid = prov.get("thread_id")
        if isinstance(raw_tid, int) and raw_tid > 0:
            t_disp = topic_names.get(raw_tid) or f"#{raw_tid}"
            lines.append(t("files.detail.topic", lang, topic=bidi_ltr(html.escape(t_disp))))
        if prov.get("space"):
            lines.append(t("files.detail.space", lang, space=html.escape(str(prov["space"]))))
        if prov.get("workspace_path"):
            lines.append(
                t(
                    "files.detail.path",
                    lang,
                    path=f"<code>{bidi_ltr(html.escape(str(prov['workspace_path'])))}</code>",
                )
            )
        caption = str(rec.get("caption") or "").strip()
        if caption:
            lines.append(t("files.detail.caption", lang, caption=html.escape(caption[:200])))

        action_row: list[InlineButton] = [
            {"text": t("files.btn.resend", lang), "data": f"file:{rev_idx}"}
        ]
        app_url = str(prov.get("app_url") or "").strip()
        if app_url:
            action_row.append({"text": t("files.btn.open", lang), "url": app_url})
        rows: ButtonRows = [
            action_row,
            [{"text": t("files.btn.back", lang), "data": "files:p:0"}],
        ]
        return "\n".join(lines), rows

    def _cmd_files(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        kind, query = parse_files_filters(args)
        text, buttons = self.render_files_page(lang, page=0, kind=kind, query=query)
        self.ctx.send_local(chat_id, text, buttons=buttons)
        return []

    def _cmd_muse(
        self, msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        """Handle `/muse [spaces|goals|artifacts|thread [ref]|sync]`."""
        parts = args.strip().split(None, 1)
        sub = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""
        mc = self.ctx.muse_continuity
        if sub in ("spaces", "goals", "artifacts"):
            body, rows = mc.render_tab(sub, lang, page=0)
            self.ctx.send_local(chat_id, body, buttons=rows)
            return []
        if sub == "sync":
            self.ctx.send_local(chat_id, t("muse.sync.queued", lang))
            return [
                {
                    "type": "muse_sync",
                    "chat_id": self.ctx.config.owner_id,
                    "message_id": None,
                    "text": "Sync Muse spaces, goals, and artifacts using tg.py muse-sync",
                    "muse_action": {"action": "sync"},
                    "thinking": "bubble",
                }
            ]
        if sub == "thread":
            tid = (
                self._resolve_topic_ref(chat_id, rest)
                if rest
                else _positive_thread_id(msg.get("message_thread_id"))
            )
            t_name = self.ctx.topic_projects.topic_name(chat_id, tid) if tid else ""
            body, rows = mc.render_thread_continuity(tid, lang, topic_name=t_name)
            self.ctx.send_local(chat_id, body, buttons=rows)
            return []
        body, rows = mc.render_home(lang)
        self.ctx.send_local(chat_id, body, buttons=rows)
        return []

    def _days_chip_label(self, days: int, since_ts: float | None, zone: ZoneInfo, lang: str) -> str:
        if days in _FILTER_DAYS:
            return t(f"filter.days.{days}", lang)
        if days > 0:
            return f"{format_digits(days, lang)}d"
        if since_ts is not None:
            return bidi_ltr(format_local_time(since_ts, zone, "%Y-%m-%d"))
        return t("filter.days.0", lang)

    def _filter_summary_line(
        self,
        *,
        role: str,
        days: int,
        since_ts: float | None,
        thread_id: int | str | None,
        zone: ZoneInfo,
        lang: str,
        include_scope: bool = False,
    ) -> str:
        parts: list[str] = []
        if role != "all":
            parts.append(t(f"filter.role.{role}", lang))
        if days > 0 or since_ts is not None:
            parts.append(self._days_chip_label(days, since_ts, zone, lang))
        if include_scope and thread_id is not None:
            parts.append(f"{t('filter.scope.here', lang)} ({bidi_ltr(f'#{thread_id}')})")
        if not parts:
            return ""
        return t("filter.summary", lang, parts=" · ".join(parts))

    def _matches_filters(
        self,
        rec: Mapping[str, Any],
        *,
        role: str,
        cutoff: float | None,
        thread_id: int | str | None,
    ) -> bool:
        if role != "all" and rec.get("role") != role:
            return False
        if thread_id is not None and str(rec.get("thread")) != str(thread_id):
            return False
        if cutoff is not None:
            rts = rec.get("ts")
            if not isinstance(rts, (int, float)) or isinstance(rts, bool) or float(rts) < cutoff:
                return False
        return True

    def _find_matching_hits(
        self, state: FindQueryState, zone: ZoneInfo, current_ts: float
    ) -> list[dict[str, Any]]:
        needle = normalize_persian(state.query.strip())
        cutoff = _days_cutoff(state.days, state.since_ts, zone, current_ts)
        return [
            r
            for r in self.ctx.store.read_jsonl(self.ctx.store.paths.history)
            if needle in normalize_persian(str(r.get("text") or ""))
            and self._matches_filters(
                r,
                role=state.role if state.role in _FILTER_ROLES else "all",
                cutoff=cutoff,
                thread_id=state.thread_id,
            )
        ]

    def render_history_page(
        self,
        thread_id: int | str | None,
        lang: str,
        *,
        page: int = 0,
        page_size: int = 8,
        role: str = "all",
        days: int = 0,
        since_ts: float | None = None,
        origin_thread_id: int | str | None = None,
        now: float | None = None,
    ) -> tuple[str, ButtonRows | None]:
        """Render a paginated `/history` view with relative timestamps and filters."""
        current_ts = now if now is not None else time.time()
        eff_role = role if role in _FILTER_ROLES else "all"
        zone, _tz_name, _ = resolve_owner_timezone(
            self.ctx.store.get_settings(), self.ctx.config.timezone
        )
        cutoff = _days_cutoff(days, since_ts, zone, current_ts)
        is_filtered = eff_role != "all" or days > 0 or since_ts is not None
        rows_raw = self.ctx.store.read_jsonl(
            self.ctx.store.paths.history,
            limit=None if is_filtered else 200,
        )
        hist = [
            r
            for r in rows_raw
            if r.get("role") in ("user", "assistant")
            and self._matches_filters(r, role=eff_role, cutoff=cutoff, thread_id=thread_id)
        ]
        tid_str = "" if thread_id is None else str(thread_id)
        days_tok = _encode_days_token(days, since_ts, zone)
        next_role = _FILTER_ROLES[(_FILTER_ROLES.index(eff_role) + 1) % len(_FILTER_ROLES)]
        next_days = (
            _FILTER_DAYS[(_FILTER_DAYS.index(days) + 1) % len(_FILTER_DAYS)]
            if days in _FILTER_DAYS
            else 0
        )
        filter_row: list[InlineButton] = [
            {
                "text": f"👤 {t(f'filter.role.{eff_role}', lang)}",
                "data": f"hist:f:{tid_str}:{next_role}:{days_tok}",
            },
            {
                "text": f"📅 {self._days_chip_label(days, since_ts, zone, lang)}",
                "data": f"hist:f:{tid_str}:{eff_role}:{next_days}",
            },
        ]
        if thread_id is not None:
            filter_row.append(
                {
                    "text": f"🗂 {t('filter.scope.here', lang)}",
                    "data": f"hist:f::{eff_role}:{days_tok}",
                }
            )
        elif origin_thread_id is not None:
            filter_row.append(
                {
                    "text": f"🗂 {t('filter.scope.all', lang)}",
                    "data": f"hist:f:{origin_thread_id}:{eff_role}:{days_tok}",
                }
            )
        summary = self._filter_summary_line(
            role=eff_role,
            days=days,
            since_ts=since_ts,
            thread_id=thread_id,
            zone=zone,
            lang=lang,
            include_scope=thread_id is not None,
        )
        if not hist:
            if is_filtered or thread_id is not None or origin_thread_id is not None:
                body = (
                    f"{summary}\n{t('history.empty', lang)}"
                    if summary
                    else t("history.empty", lang)
                )
                return body, [filter_row]
            return t("history.empty", lang), None
        total_pages = max(1, math.ceil(len(hist) / page_size))
        cur_page = max(0, min(page, total_pages - 1))
        end_idx = len(hist) - cur_page * page_size
        start_idx = max(0, end_idx - page_size)
        chunk = hist[start_idx:end_idx]

        lines: list[str] = [summary] if summary else []
        for rec in chunk:
            icon = "🧑" if rec.get("role") == "user" else "🤖"
            age = format_relative_age(rec.get("ts"), current_ts, lang)
            age_part = f" <i>({age})</i>" if age else ""
            lines.append(f"{icon}{age_part} {html.escape(str(rec.get('text') or '')[:120])}")

        if not is_filtered:
            p_suffix = f":{thread_id}" if thread_id is not None else ""
        else:
            p_suffix = f":{tid_str}:{eff_role}:{days_tok}"
        pager = _pager_row(
            cur_page,
            total_pages,
            lang,
            older_data=f"hist:p:{cur_page + 1}{p_suffix}",
            newer_data=f"hist:p:{cur_page - 1}{p_suffix}",
        )
        btn_rows: ButtonRows = [filter_row]
        if pager:
            btn_rows.append(pager)
        text = t(
            "history.title_paged",
            lang,
            page=_page_label(cur_page, total_pages, lang),
            lines="\n".join(lines),
        )
        return text, btn_rows

    def _cmd_history(
        self, msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        now_ts = time.time()
        zone, _tz_name, _ = resolve_owner_timezone(
            self.ctx.store.get_settings(), self.ctx.config.timezone
        )
        origin_tid = _positive_thread_id(msg.get("message_thread_id"))
        _rest, role, days, since_ts, thread_id = parse_history_filters(
            args,
            default_thread=origin_tid,
            zone=zone,
            now_ts=now_ts,
            topic_resolver=lambda name: self._resolve_topic_ref(chat_id, name),
        )
        text, buttons = self.render_history_page(
            thread_id,
            lang,
            page=0,
            role=role,
            days=days,
            since_ts=since_ts,
            origin_thread_id=origin_tid,
            now=now_ts,
        )
        self.ctx.send_local(chat_id, text, buttons=buttons)
        return []

    def _cmd_find(
        self, msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        now_ts = time.time()
        zone, _tz_name, _ = resolve_owner_timezone(
            self.ctx.store.get_settings(), self.ctx.config.timezone
        )
        origin_tid = _positive_thread_id(msg.get("message_thread_id"))
        mode = "auto"
        scope = "all"
        raw_tokens: list[str] = []
        raw_str = args.strip()
        if raw_str.startswith("~"):
            mode = "semantic"
            raw_str = raw_str[1:].strip()
        for tok in raw_str.split():
            low = tok.lower()
            if low in ("mode:semantic", "mode:sem"):
                mode = "semantic"
            elif low == "mode:exact":
                mode = "exact"
            elif low.startswith("in:") and low[3:] in SEMANTIC_SCOPES:
                scope = low[3:]
                mode = "semantic"
            else:
                raw_tokens.append(tok)
        query, role, days, since_ts, thread_id = parse_history_filters(
            " ".join(raw_tokens),
            default_thread=None,
            zone=zone,
            now_ts=now_ts,
            topic_resolver=lambda name: self._resolve_topic_ref(chat_id, name),
        )
        if mode == "semantic":
            text, buttons = self.render_semantic_find_page(
                query,
                lang,
                scope=scope,
                page=0,
                role=role,
                days=days,
                since_ts=since_ts,
                thread_id=thread_id,
                origin_thread_id=origin_tid,
                now=now_ts,
            )
        else:
            text, buttons = self.render_find_page(
                query,
                lang,
                page=0,
                role=role,
                days=days,
                since_ts=since_ts,
                thread_id=thread_id,
                origin_thread_id=origin_tid,
                now=now_ts,
                allow_semantic_fallback=(mode == "auto"),
            )
        self.ctx.send_local(chat_id, text, buttons=buttons)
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
        else:
            exp_fid = extract_file_id(res)
            if exp_fid:
                self.ctx.muse_continuity.record_file_provenance(
                    exp_fid,
                    source="export",
                    workspace_path=export_path.name,
                    thread_id=_positive_thread_id(msg.get("message_thread_id")),
                    name=export_path.name,
                )
        return []

    def render_saved_view(self, lang: str) -> tuple[str, ButtonRows | None]:
        """Render `/saved` list with promote-to-Muse and confirmation-gated delete buttons."""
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
                    {"text": "📝", "data": f"muse:sv:{token}"},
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

    def _build_prompt_entry(
        self,
        name: str,
        body: str,
        folder: str,
        tags: list[str],
        shortcut: str,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {"name": name, "text": body}
        if folder:
            entry["folder"] = folder
        if tags:
            entry["tags"] = tags
        if shortcut:
            entry["shortcut"] = shortcut
        if folder or tags or shortcut:
            entry["updated_at"] = time.time()
        return entry

    def _cmd_save_prompt(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        if SecretGuard().contains_secret(args):
            self.ctx.send_local(chat_id, t("secret.manual_delete", lang))
            return []
        stripped = args.strip()
        if stripped.lower().startswith("edit ") and "|" in stripped:
            left_raw, new_body = (p.strip() for p in stripped[5:].split("|", 1))
            if not left_raw or not new_body:
                self.ctx.send_local(chat_id, t("prompts.usage", lang))
                return []
            prompts = self.ctx.store.read_list(self.ctx.store.paths.prompts)
            name_tok, folder, tags, shortcut = parse_prompt_header(left_raw)
            if shortcut and is_shortcut_reserved(shortcut):
                self.ctx.send_local(
                    chat_id, t("prompts.shortcut_reserved", lang, name=bidi_ltr(f"/{shortcut}"))
                )
                return []
            idx = resolve_prompt_index(prompts, name_tok or left_raw)
            if idx is None or not isinstance(prompts[idx], Mapping):
                self.ctx.send_local(chat_id, t("prompts.missing", lang))
                return []
            existing = normalize_prompt_record(prompts[idx])
            updated_name = str(existing.get("name") or name_tok)
            updated_entry = self._build_prompt_entry(
                updated_name,
                new_body,
                folder or str(existing.get("folder") or ""),
                tags or list(existing.get("tags") or []),
                shortcut or str(existing.get("shortcut") or ""),
            )
            self.ctx.store.update_list(
                self.ctx.store.paths.prompts,
                lambda cur: [updated_entry if i == idx else item for i, item in enumerate(cur)],
            )
            self.ctx.send_local(chat_id, t("prompts.updated", lang, name=html.escape(updated_name)))
            return []

        if "|" in args:
            left_raw, body = (part.strip() for part in args.split("|", 1))
            name, folder, tags, shortcut = parse_prompt_header(left_raw)
            if not name or not body:
                self.ctx.send_local(chat_id, t("prompts.usage", lang))
                return []
            if shortcut and is_shortcut_reserved(shortcut):
                self.ctx.send_local(
                    chat_id, t("prompts.shortcut_reserved", lang, name=bidi_ltr(f"/{shortcut}"))
                )
                return []
            entry = self._build_prompt_entry(name, body, folder, tags, shortcut)
            self.ctx.store.update_list(
                self.ctx.store.paths.prompts,
                lambda cur: [*cur, entry],
            )
            self.ctx.send_local(chat_id, t("prompts.saved", lang, name=html.escape(name)))
        else:
            self.ctx.send_local(chat_id, t("prompts.usage", lang))
        return []

    def apply_prompt_edit(self, chat_id: int | str, idx: int, new_raw: str, lang: str) -> bool:
        """Apply an interactive `prompt_edit` reply to an existing prompt template."""
        if SecretGuard().contains_secret(new_raw):
            self.ctx.send_local(chat_id, t("secret.manual_delete", lang))
            return False
        prompts = self.ctx.store.read_list(self.ctx.store.paths.prompts)
        if idx < 0 or idx >= len(prompts) or not isinstance(prompts[idx], Mapping):
            self.ctx.send_local(chat_id, t("prompts.missing", lang))
            return False
        existing = normalize_prompt_record(prompts[idx])
        text_in = new_raw.strip()
        if not text_in:
            self.ctx.send_local(chat_id, t("prompts.usage", lang))
            return False
        if "|" in text_in:
            left_raw, new_body = (p.strip() for p in text_in.split("|", 1))
            if not new_body:
                self.ctx.send_local(chat_id, t("prompts.usage", lang))
                return False
            p_name, folder, tags, shortcut = parse_prompt_header(left_raw)
            if shortcut and is_shortcut_reserved(shortcut):
                self.ctx.send_local(
                    chat_id, t("prompts.shortcut_reserved", lang, name=bidi_ltr(f"/{shortcut}"))
                )
                return False
            updated_name = p_name or str(existing.get("name") or "")
            updated_entry = self._build_prompt_entry(
                updated_name,
                new_body,
                folder or str(existing.get("folder") or ""),
                tags or list(existing.get("tags") or []),
                shortcut or str(existing.get("shortcut") or ""),
            )
        else:
            updated_name = str(existing.get("name") or "")
            updated_entry = self._build_prompt_entry(
                updated_name,
                text_in,
                str(existing.get("folder") or ""),
                list(existing.get("tags") or []),
                str(existing.get("shortcut") or ""),
            )
        self.ctx.store.update_list(
            self.ctx.store.paths.prompts,
            lambda cur: [updated_entry if i == idx else item for i, item in enumerate(cur)],
        )
        self.ctx.send_local(chat_id, t("prompts.updated", lang, name=html.escape(updated_name)))
        return True

    def render_prompts_view(
        self,
        lang: str,
        *,
        folder: str = "",
        tag: str = "",
        query: str = "",
    ) -> tuple[str, ButtonRows | None]:
        """Render `/prompts` library with folder/tag/search filters, edit, and delete confirm."""
        prompts = self.ctx.store.read_list(self.ctx.store.paths.prompts)
        if not prompts:
            return t("prompts.empty", lang), None
        folders = list_prompt_folders(prompts)
        matched = filter_prompts(prompts, folder=folder, tag=tag, query=query)
        is_filtered = bool(folder.strip() or tag.strip() or query.strip())

        filter_chips: list[InlineButton] = []
        if folders:
            all_lbl = f"📁 {t('prompts.folder_all', lang)}"
            if not folder.strip():
                all_lbl = f"✓ {all_lbl}"
            filter_chips.append({"text": all_lbl, "data": "prf:all"})
            for f_name in folders[:4]:
                chip_data = f"prf:f:{f_name}"
                if len(chip_data.encode("utf-8")) > self.ctx.config.limits.callback_data_limit:
                    continue
                lbl = _short_button_text(f_name, 12)
                if f_name.lower() == folder.strip().lower():
                    lbl = f"✓ {lbl}"
                filter_chips.append({"text": lbl, "data": chip_data})

        summary_parts: list[str] = []
        if folder.strip():
            summary_parts.append(f"[{html.escape(folder.strip())}]")
        if tag.strip():
            summary_parts.append(bidi_ltr(f"#{html.escape(tag.strip().lstrip('#'))}"))
        if query.strip():
            summary_parts.append(f"“{html.escape(query.strip()[:30])}”")
        summary_line = (
            t("prompts.filter_summary", lang, parts=" · ".join(summary_parts))
            if summary_parts
            else ""
        )

        if not matched:
            body = (
                f"{summary_line}\n{t('prompts.filter_empty', lang)}"
                if summary_line
                else t("prompts.filter_empty", lang)
            )
            return body, ([filter_chips] if filter_chips else None)

        lines: list[str] = [summary_line] if summary_line else []
        rows: ButtonRows = []
        for orig_idx, rec in matched:
            name_raw = str(rec.get("name") or "")
            meta_badges: list[str] = []
            if rec.get("folder"):
                meta_badges.append(f"[{html.escape(str(rec['folder']))}]")
            for tg in rec.get("tags") or []:
                meta_badges.append(bidi_ltr(f"#{html.escape(tg)}"))
            if rec.get("shortcut"):
                meta_badges.append(f"<code>{bidi_ltr('/' + str(rec['shortcut']))}</code>")
            if meta_badges:
                lines.append(f"• {html.escape(name_raw)} — {' '.join(meta_badges)}")
            rows.append(
                [
                    {
                        "text": f"📝 {_short_button_text(name_raw, 20)}",
                        "data": f"pr:{orig_idx}",
                    },
                    {"text": "🗑", "data": f"prd:ask:{orig_idx}"},
                    {"text": "✏️", "data": f"pre:{orig_idx}"},
                ]
            )
        if filter_chips:
            rows.append(filter_chips)
        header = t("prompts.title", lang)
        if lines or is_filtered:
            return header + "\n" + "\n".join(lines), rows
        return header, rows

    def _cmd_prompts(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        folder = ""
        tag = ""
        kept: list[str] = []
        for tok in args.split():
            low = tok.lower()
            if low.startswith("folder:"):
                val = tok.split(":", 1)[1].strip()
                if val:
                    folder = val
                    continue
            elif tok.startswith("#") and len(tok) > 1:
                tag = tok[1:].strip()
                continue
            kept.append(tok)
        body, rows = self.render_prompts_view(lang, folder=folder, tag=tag, query=" ".join(kept))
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

    def send_topic_api_error(
        self,
        chat_id: int | str,
        res: Mapping[str, Any],
        lang: str,
        *,
        is_create: bool = False,
    ) -> None:
        """Report a Telegram forum-topic API failure honestly in the owner's language."""
        self._send_topic_api_error(chat_id, res, lang, is_create=is_create)

    def _send_topic_api_error(
        self,
        chat_id: int | str,
        res: Mapping[str, Any],
        lang: str,
        *,
        is_create: bool = False,
    ) -> None:
        code = res.get("error_code")
        desc = scrub_secrets(str(res.get("description") or "")).strip()
        params = res.get("parameters")
        retry_after_raw = params.get("retry_after") if isinstance(params, Mapping) else None
        if code == 429 and retry_after_raw is not None:
            try:
                wait_s = max(1, math.ceil(float(retry_after_raw)))
                self.ctx.send_local(chat_id, t("cmd.new.topic_rate_limited", lang, seconds=wait_s))
                return
            except (TypeError, ValueError):
                pass
        low_desc = desc.lower()
        if any(tok in low_desc for tok in _FORUM_DISABLED_TOKENS):
            self.ctx.send_local(chat_id, t("topic.disabled", lang))
        elif is_create and any(
            tok in low_desc
            for tok in ("not enough rights", "permission", "administrator", "forbidden")
        ):
            self.ctx.send_local(chat_id, t("topic.no_permission", lang))
        else:
            raw_err = desc or "unknown error"
            explanation = explain_error(raw_err, lang, service="telegram")
            reason_safe = bidi_ltr(
                html.escape((clean_error_detail(raw_err) or "unknown error")[:140])
            )
            msg_key = "topic.failed_reason" if is_create else "topic.action_failed"
            self.ctx.send_local(
                chat_id,
                t(msg_key, lang, explanation=explanation, reason=reason_safe),
            )

    def _resolve_topic_ref(self, chat_id: int | str, ref: str) -> int | None:
        parsed_tid = _parse_topic_int(ref)
        if parsed_tid is not None:
            return parsed_tid
        needle = normalize_persian(ref.strip())
        if not needle:
            return None
        for item in self.ctx.store.list_topics(chat_id=chat_id):
            name = str(item.get("name") or "").strip()
            if name and normalize_persian(name) == needle:
                return int(item["thread"])
        return None

    def render_topics_view(
        self,
        chat_id: int | str,
        lang: str,
        *,
        page: int = 0,
        page_size: int = 10,
    ) -> tuple[str, ButtonRows]:
        """Render recorded topics for a chat with open/closed badges, paging, and action buttons."""
        topics = self.ctx.store.list_topics(chat_id=chat_id)
        projects = self.ctx.topic_projects.list_projects(chat_id)
        refresh_row: list[InlineButton] = [
            {"text": t("topic.btn.refresh", lang), "data": "topic:list"}
        ]
        if not topics:
            return t("topic.list.empty", lang), [refresh_row]
        total_pages = max(1, math.ceil(len(topics) / page_size))
        cur_page = max(0, min(page, total_pages - 1))
        start_idx = cur_page * page_size
        chunk = topics[start_idx : start_idx + page_size]

        lines: list[str] = []
        rows: ButtonRows = []
        for item in chunk:
            tid = int(item["thread"])
            raw_name = str(item.get("name") or "").strip()
            label = bidi_ltr(html.escape(raw_name)) if raw_name else bidi_ltr(f"#{tid}")
            short_lbl = _short_button_text(raw_name, 14) if raw_name else f"#{tid}"
            is_open = item.get("status") != "closed"
            badge = t("topic.status.open" if is_open else "topic.status.closed", lang)
            line = f"{badge} — {label} (<code>{bidi_ltr(str(tid))}</code>)"
            proj = projects.get(tid)
            if proj is not None:
                preview_raw = str(
                    proj.get("context") or proj.get("summary") or proj.get("closed_summary") or ""
                ).strip()
                if preview_raw:
                    line += f"\n   📌 <i>{html.escape(_short_button_text(preview_raw, 60))}</i>"
            lines.append(line)
            btn_key = "topic.btn.close" if is_open else "topic.btn.reopen"
            act = "close" if is_open else "reopen"
            rows.append(
                [
                    {
                        "text": t("topic.btn.card", lang, label=short_lbl),
                        "data": f"topic:card:{tid}",
                    },
                    {
                        "text": t(btn_key, lang, label=short_lbl),
                        "data": f"topic:{act}:{tid}:{cur_page}",
                    },
                ]
            )
        pager = _pager_row(
            cur_page,
            total_pages,
            lang,
            older_data=f"topic:p:{cur_page + 1}",
            newer_data=f"topic:p:{cur_page - 1}",
        )
        if pager:
            rows.append(pager)
        rows.append(refresh_row)
        body = t(
            "topic.list.title",
            lang,
            count=format_digits(len(topics), lang),
            lines="\n".join(lines),
        )
        return body, rows

    def close_or_reopen_topic(
        self,
        chat_id: int | str,
        thread_id: int,
        *,
        close: bool,
        lang: str,
        notify: bool = True,
    ) -> bool:
        """Call closeForumTopic/reopenForumTopic and persist updated topic status."""
        existing_name = ""
        for item in self.ctx.store.list_topics(chat_id=chat_id):
            if int(item["thread"]) == thread_id:
                existing_name = str(item.get("name") or "")
                break
        label = bidi_ltr(html.escape(existing_name)) if existing_name else bidi_ltr(f"#{thread_id}")
        method = "closeForumTopic" if close else "reopenForumTopic"
        res = self.ctx.transport.call(method, {"chat_id": chat_id, "message_thread_id": thread_id})
        target_status = "closed" if close else "open"
        if not res.get("ok"):
            desc_low = str(res.get("description") or "").lower()
            if "topic_not_modified" in desc_low:
                self.ctx.store.record_topic(
                    thread_id,
                    chat_id,
                    name=existing_name,
                    source="manual",
                    status=target_status,
                )
                if notify:
                    already_key = "topic.already_closed" if close else "topic.already_open"
                    self.ctx.send_local(chat_id, t(already_key, lang, label=label))
                return True
            self._send_topic_api_error(chat_id, res, lang, is_create=False)
            return False
        self.ctx.store.record_topic(
            thread_id,
            chat_id,
            name=existing_name,
            source="manual",
            status=target_status,
        )
        if notify:
            self.ctx.send_local(
                chat_id,
                t("topic.closed" if close else "topic.reopened", lang, label=label),
            )
        return True

    def _split_optional_topic_id(self, msg: Mapping[str, Any], rest: str) -> tuple[int | None, str]:
        stripped = rest.strip()
        if stripped:
            toks = stripped.split(None, 1)
            maybe_tid = _parse_topic_int(toks[0]) if toks[0].startswith("#") else None
            if maybe_tid is not None:
                return maybe_tid, (toks[1].strip() if len(toks) > 1 else "")
        return _positive_thread_id(msg.get("message_thread_id")), stripped

    def _cmd_topic(
        self, msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        raw_text = str(msg.get("text") or "").strip()
        first_tok = raw_text.split()[0].split("@")[0].lower() if raw_text else ""
        stripped = args.strip()
        parts = stripped.split(None, 1)
        sub = parts[0].lower() if parts else ""
        rest = parts[1].strip() if len(parts) > 1 else ""

        if first_tok == "/topics" and sub != "search":
            body, rows = self.render_topics_view(chat_id, lang)
            self.ctx.send_local(chat_id, body, buttons=rows)
            return []
        if stripped.lower() == "list":
            body, rows = self.render_topics_view(chat_id, lang)
            self.ctx.send_local(chat_id, body, buttons=rows)
            return []

        if sub == "search":
            body, search_rows = self.ctx.topic_projects.search_across_topics(chat_id, rest, lang)
            self.ctx.send_local(chat_id, body, buttons=search_rows)
            return []

        if sub in ("info", "card"):
            tid = (
                self._resolve_topic_ref(chat_id, rest)
                if rest
                else _positive_thread_id(msg.get("message_thread_id"))
            )
            if tid is None:
                self.ctx.send_local(chat_id, t("topic.need_thread", lang))
                return []
            body, rows = self.ctx.topic_projects.render_project_card(chat_id, tid, lang)
            self.ctx.send_local(chat_id, body, buttons=rows)
            return []

        if sub in ("context", "ctx"):
            tid, body_txt = self._split_optional_topic_id(msg, rest)
            if tid is None:
                self.ctx.send_local(chat_id, t("topic.need_thread", lang))
                return []
            if not body_txt:
                body, rows = self.ctx.topic_projects.render_project_card(chat_id, tid, lang)
                self.ctx.send_local(chat_id, body, buttons=rows)
                return []
            clear = body_txt.lower() in ("clear", "-", "none")
            res = self.ctx.topic_projects.set_context(
                chat_id, tid, None if clear else body_txt, lang=lang, pin=True
            )
            if not res.get("ok"):
                if res.get("secret_blocked"):
                    self.ctx.send_local(chat_id, t("secret.manual_delete", lang))
                else:
                    self._send_topic_api_error(chat_id, res, lang, is_create=False)
                return []
            msg_key = "topic.context_cleared" if clear else "topic.context_saved"
            note = t(msg_key, lang)
            if not clear and res.get("pin_ok") is False:
                note = f"{note}\n{t('topic.pin_failed', lang)}"
            self.ctx.send_local(chat_id, note, thread_id=tid)
            return []

        if sub in ("summary", "sum"):
            tid, body_txt = self._split_optional_topic_id(msg, rest)
            if tid is None:
                self.ctx.send_local(chat_id, t("topic.need_thread", lang))
                return []
            if not body_txt:
                local_sum = self.ctx.topic_projects.build_local_summary(chat_id, tid, lang)
                self.ctx.send_local(
                    chat_id,
                    t("topic.local_summary.title", lang, summary=html.escape(local_sum)),
                    buttons=[
                        [
                            {"text": t("topic.btn.pinsum", lang), "data": f"topic:pinsum:{tid}"},
                            {"text": t("topic.btn.wsumm", lang), "data": f"topic:wsumm:{tid}"},
                        ]
                    ],
                    thread_id=tid,
                )
                return []
            clear = body_txt.lower() in ("clear", "-", "none")
            res = self.ctx.topic_projects.set_summary(
                chat_id, tid, None if clear else body_txt, lang=lang, pin=True
            )
            if not res.get("ok"):
                if res.get("secret_blocked"):
                    self.ctx.send_local(chat_id, t("secret.manual_delete", lang))
                else:
                    self._send_topic_api_error(chat_id, res, lang, is_create=False)
                return []
            msg_key = "topic.summary_cleared" if clear else "topic.summary_saved"
            note = t(msg_key, lang)
            if not clear and res.get("pin_ok") is False:
                note = f"{note}\n{t('topic.pin_failed', lang)}"
            self.ctx.send_local(chat_id, note, thread_id=tid)
            return []

        if sub in ("close-summary", "handoff"):
            tid = _positive_thread_id(msg.get("message_thread_id"))
            custom_sum = ""
            if "|" in rest:
                ref_part, custom_sum = (p.strip() for p in rest.split("|", 1))
                if ref_part:
                    resolved = self._resolve_topic_ref(chat_id, ref_part)
                    if resolved is not None:
                        tid = resolved
            elif rest:
                resolved = self._resolve_topic_ref(chat_id, rest)
                if resolved is not None:
                    tid = resolved
                else:
                    custom_sum = rest
            if tid is None:
                self.ctx.send_local(chat_id, t("topic.need_thread", lang))
                return []
            res = self.ctx.topic_projects.close_with_summary(
                chat_id, tid, lang=lang, custom_summary=custom_sum, post_handoff=True
            )
            if not res.get("ok"):
                if res.get("secret_blocked"):
                    self.ctx.send_local(chat_id, t("secret.manual_delete", lang))
                else:
                    self._send_topic_api_error(chat_id, res, lang, is_create=False)
            return []

        if sub == "private":
            tid, note_txt = self._split_optional_topic_id(msg, rest)
            if tid is None:
                self.ctx.send_local(chat_id, t("topic.need_thread", lang))
                return []
            _ok, out_items = self.ctx.topic_projects.continue_in_private(
                source_chat_id=chat_id,
                source_chat_type="private",
                source_thread_id=tid,
                note=note_txt,
                lang=lang,
            )
            return out_items

        if parts and sub in ("close", "archive", "reopen"):
            is_close = sub in ("close", "archive")
            tid = None
            if rest:
                tid = self._resolve_topic_ref(chat_id, rest)
            else:
                tid = _positive_thread_id(msg.get("message_thread_id"))
            if tid is None:
                self.ctx.send_local(chat_id, t("topic.need_thread", lang))
                return []
            self.close_or_reopen_topic(chat_id, tid, close=is_close, lang=lang)
            return []

        max_len = max(1, self.ctx.config.limits.topic_name_max)
        name = (stripped or t("topic.default_name", lang))[:max_len]
        res = self.ctx.transport.call("createForumTopic", {"chat_id": chat_id, "name": name})
        if res.get("ok"):
            result = res.get("result")
            tid = (
                _positive_thread_id(result.get("message_thread_id"))
                if isinstance(result, Mapping)
                else None
            )
            if tid is not None:
                self.ctx.store.record_topic(tid, chat_id, name=name, source="manual", status="open")
            self.ctx.send_local(chat_id, t("topic.created", lang, name=html.escape(name)))
            return []
        self._send_topic_api_error(chat_id, res, lang, is_create=True)
        return []

    def _cmd_private(
        self, msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        """Continue the current group message or private topic inside the owner's main chat."""
        chat = _as_map(msg.get("chat"))
        ctype = str(chat.get("type") or "")
        note_txt = args.strip()
        if ctype in ("group", "supergroup"):
            reply_msg = _as_map(msg.get("reply_to_message"))
            excerpt = str(reply_msg.get("text") or reply_msg.get("caption") or "").strip()
            src_mid = reply_msg.get("message_id")
            if not isinstance(src_mid, int) or isinstance(src_mid, bool):
                raw_mid = msg.get("message_id")
                src_mid = (
                    raw_mid if isinstance(raw_mid, int) and not isinstance(raw_mid, bool) else None
                )
            ok, out_items = self.ctx.topic_projects.continue_in_private(
                source_chat_id=chat_id,
                source_chat_type=ctype,
                source_title=str(chat.get("title") or ""),
                source_message_id=src_mid,
                excerpt=excerpt,
                note=note_txt,
                lang=lang,
            )
            if ok:
                # Minimal neutral ack only; never leak private context/history into a group.
                self.ctx.send_local(chat_id, t("topic.private.group_ack", lang))
            return out_items
        if ctype == "private":
            tid = _positive_thread_id(msg.get("message_thread_id"))
            if tid is None:
                self.ctx.send_local(chat_id, t("topic.private.already_main", lang))
                return []
            reply_msg = _as_map(msg.get("reply_to_message"))
            excerpt = str(reply_msg.get("text") or reply_msg.get("caption") or "").strip()
            _ok, out_items = self.ctx.topic_projects.continue_in_private(
                source_chat_id=chat_id,
                source_chat_type="private",
                source_thread_id=tid,
                excerpt=excerpt,
                note=note_txt,
                lang=lang,
            )
            return out_items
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
        role: str = "all",
        days: int = 0,
        since_ts: float | None = None,
        thread_id: int | str | None = None,
        origin_thread_id: int | str | None = None,
        now: float | None = None,
        allow_semantic_fallback: bool = False,
    ) -> tuple[str, ButtonRows | None]:
        """Search history with Persian/Arabic normalization, filters, full view, and paging."""
        current_ts = now if now is not None else time.time()
        clean = query.strip()
        if not clean:
            return t("find.usage", lang), None
        eff_role = role if role in _FILTER_ROLES else "all"
        state = FindQueryState(
            query=clean,
            role=eff_role,
            days=days,
            since_ts=since_ts,
            thread_id=thread_id,
            origin_thread_id=origin_thread_id,
        )
        eff_qid = self._cache_find_state(state, qid=qid)
        zone, _tz_name, _ = resolve_owner_timezone(
            self.ctx.store.get_settings(), self.ctx.config.timezone
        )
        hits = self._find_matching_hits(state, zone, current_ts)

        scope_val = "0" if thread_id is None else str(thread_id)
        next_role = _FILTER_ROLES[(_FILTER_ROLES.index(eff_role) + 1) % len(_FILTER_ROLES)]
        next_days = (
            _FILTER_DAYS[(_FILTER_DAYS.index(days) + 1) % len(_FILTER_DAYS)]
            if days in _FILTER_DAYS
            else 0
        )
        filter_row: list[InlineButton] = [
            {
                "text": f"👤 {t(f'filter.role.{eff_role}', lang)}",
                "data": f"find:f:{eff_qid}:{next_role}:{days}:{scope_val}",
            },
            {
                "text": f"📅 {self._days_chip_label(days, since_ts, zone, lang)}",
                "data": f"find:f:{eff_qid}:{eff_role}:{next_days}:{scope_val}",
            },
        ]
        if thread_id is not None:
            filter_row.append(
                {
                    "text": f"🗂 {t('filter.scope.here', lang)}",
                    "data": f"find:f:{eff_qid}:{eff_role}:{days}:0",
                }
            )
        elif origin_thread_id is not None:
            filter_row.append(
                {
                    "text": f"🗂 {t('filter.scope.all', lang)}",
                    "data": f"find:f:{eff_qid}:{eff_role}:{days}:{origin_thread_id}",
                }
            )
        is_filtered = eff_role != "all" or days > 0 or since_ts is not None or thread_id is not None
        summary = self._filter_summary_line(
            role=eff_role,
            days=days,
            since_ts=since_ts,
            thread_id=thread_id,
            zone=zone,
            lang=lang,
            include_scope=True,
        )
        if not hits:
            if allow_semantic_fallback and self.ctx.semantic_index is not None:
                sem_res = self.render_semantic_find_page(
                    clean,
                    lang,
                    scope="all",
                    page=0,
                    qid=eff_qid,
                    role=eff_role,
                    days=days,
                    since_ts=since_ts,
                    thread_id=thread_id,
                    origin_thread_id=origin_thread_id,
                    now=current_ts,
                    is_fallback=True,
                    return_none_if_empty=True,
                )
                if sem_res is not None:
                    return sem_res
            if is_filtered:
                body = f"{summary}\n{t('find.empty', lang)}" if summary else t("find.empty", lang)
                return body, [filter_row]
            return t("find.empty", lang), None
        total_pages = max(1, math.ceil(len(hits) / page_size))
        cur_page = max(0, min(page, total_pages - 1))
        end_idx = len(hits) - cur_page * page_size
        start_idx = max(0, end_idx - page_size)
        chunk = hits[start_idx:end_idx]

        topic_names: dict[int, str] = {}
        if thread_id is None:
            for item in self.ctx.store.list_topics():
                raw_name = str(item.get("name") or "").strip()
                if raw_name:
                    topic_names[int(item["thread"])] = raw_name

        lines: list[str] = [summary] if summary else []
        rows: ButtonRows = []
        for offset, row in enumerate(chunk):
            global_idx = start_idx + offset
            idx = offset + 1
            icon = "🧑" if row.get("role") == "user" else "🤖"
            age = format_relative_age(row.get("ts"), current_ts, lang)
            age_part = f" <i>({age})</i>" if age else ""
            topic_part = ""
            if thread_id is None:
                row_tid = _positive_thread_id(row.get("thread"))
                if row_tid is not None:
                    t_disp = topic_names.get(row_tid) or f"#{row_tid}"
                    topic_part = " " + t(
                        "find.topic_badge",
                        lang,
                        topic=bidi_ltr(html.escape(t_disp)),
                    )
            raw_text = str(row.get("text") or "")
            num_s = format_digits(idx, lang)
            lines.append(f"{num_s}. {icon}{topic_part}{age_part} {html.escape(raw_text[:100])}")
            hit_btns: list[InlineButton] = []
            mid = row.get("message_id")
            if isinstance(mid, int) and not isinstance(mid, bool):
                hit_btns.append(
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
            hit_btns.append(
                {
                    "text": t("find.btn.full", lang, idx=num_s),
                    "data": f"find:v:{eff_qid}:{global_idx}",
                }
            )
            rows.append(hit_btns)
        # Keep filter chips above pager so the final row stays the pagination controls.
        filter_row_with_sem: list[InlineButton] = [
            *filter_row,
            {"text": t("find.semantic.btn", lang), "data": f"find:sem:{eff_qid}:all:0"},
        ]
        rows.append(filter_row_with_sem)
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

    def render_semantic_find_page(
        self,
        query: str,
        lang: str,
        *,
        scope: str = "all",
        page: int = 0,
        page_size: int = 6,
        qid: str | None = None,
        role: str = "all",
        days: int = 0,
        since_ts: float | None = None,
        thread_id: int | str | None = None,
        origin_thread_id: int | str | None = None,
        now: float | None = None,
        is_fallback: bool = False,
        return_none_if_empty: bool = False,
    ) -> tuple[str, ButtonRows | None]:
        """Render ranked local semantic search hits across history, saved items, and files."""
        current_ts = now if now is not None else time.time()
        clean = query.strip()
        if not clean:
            return t("find.usage", lang), None
        eff_scope = scope if scope in SEMANTIC_SCOPES else "all"
        eff_role = role if role in _FILTER_ROLES else "all"
        state = FindQueryState(
            query=clean,
            role=eff_role,
            days=days,
            since_ts=since_ts,
            thread_id=thread_id,
            origin_thread_id=origin_thread_id,
        )
        eff_qid = self._cache_find_state(state, qid=qid)
        sem_idx = self.ctx.semantic_index
        zone, _tz_name, _ = resolve_owner_timezone(
            self.ctx.store.get_settings(), self.ctx.config.timezone
        )
        cutoff = _days_cutoff(days, since_ts, zone, current_ts)
        hits = (
            sem_idx.search(
                clean,
                scope=eff_scope,
                limit=40,
                thread_id=thread_id,
                role=eff_role,
                cutoff=cutoff,
            )
            if sem_idx is not None
            else []
        )
        next_scope = SEMANTIC_SCOPES[(SEMANTIC_SCOPES.index(eff_scope) + 1) % len(SEMANTIC_SCOPES)]
        scope_row: list[InlineButton] = [
            {
                "text": f"🧠 {t(f'find.scope.{eff_scope}', lang)}",
                "data": f"find:sem:{eff_qid}:{next_scope}:0",
            }
        ]
        if not hits:
            if return_none_if_empty:
                return None  # type: ignore[return-value]
            return t("find.semantic.empty", lang), [scope_row]

        total_pages = max(1, math.ceil(len(hits) / page_size))
        cur_page = max(0, min(page, total_pages - 1))
        chunk = hits[cur_page * page_size : (cur_page + 1) * page_size]
        icons = {"history": "💬", "saved": "⭐", "files": "📁"}
        lines: list[str] = [t("find.semantic.fallback", lang)] if is_fallback else []
        rows: ButtonRows = []
        for offset, hit in enumerate(chunk, start=1):
            num_s = format_digits(offset, lang)
            pct = bidi_ltr(f"{round(hit.score * 100)}%")
            age = format_relative_age(hit.ts, current_ts, lang)
            age_part = f" <i>({age})</i>" if age else ""
            snippet = html.escape(hit.text[:96])
            lines.append(f"{num_s}. {icons.get(hit.source, '•')} {pct}{age_part} {snippet}")
            label = f"{num_s}. {_short_button_text(hit.text, 16)}"
            if hit.source == "history" and isinstance(hit.meta.get("message_id"), int):
                rows.append([{"text": f"↗️ {label}", "data": f"jump:{hit.meta['message_id']}"}])
            elif hit.source == "saved":
                rows.append([{"text": f"⭐ {label}", "data": f"sv:{hit.ref_id}"}])
            elif hit.source == "files":
                rows.append([{"text": f"📁 {label}", "data": f"file:info:{hit.ref_id}"}])
        rows.append(scope_row)
        pager = _pager_row(
            cur_page,
            total_pages,
            lang,
            older_data=f"find:sem:{eff_qid}:{eff_scope}:{cur_page + 1}",
            newer_data=f"find:sem:{eff_qid}:{eff_scope}:{cur_page - 1}",
        )
        if pager:
            rows.append(pager)
        text = t(
            "find.semantic.title",
            lang,
            page=_page_label(cur_page, total_pages, lang),
            lines="\n".join(lines),
        )
        return text, rows

    def _truncate_html_safe(self, raw_text: str, max_escaped_len: int) -> str:
        escaped = html.escape(raw_text)
        if len(escaped) <= max_escaped_len:
            return escaped
        lo, hi = 0, len(raw_text)
        budget = max(1, max_escaped_len - 1)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if len(html.escape(raw_text[:mid].rstrip())) <= budget:
                lo = mid
            else:
                hi = mid - 1
        return html.escape(raw_text[:lo].rstrip()) + "…"

    def render_find_hit_detail(
        self,
        qid: str,
        hit_index: int,
        lang: str,
        *,
        page_size: int = 8,
        now: float | None = None,
    ) -> tuple[str, ButtonRows] | None:
        """Render the full HTML-escaped text of one cached `/find` hit with a back button."""
        state = self.lookup_find_state(qid)
        if state is None:
            return None
        current_ts = now if now is not None else time.time()
        zone, _tz_name, _ = resolve_owner_timezone(
            self.ctx.store.get_settings(), self.ctx.config.timezone
        )
        hits = self._find_matching_hits(state, zone, current_ts)
        if hit_index < 0 or hit_index >= len(hits):
            return None
        row = hits[hit_index]
        page = max(0, (len(hits) - 1 - hit_index) // page_size)
        role_key = "filter.role.user" if row.get("role") == "user" else "filter.role.assistant"
        raw_ts = row.get("ts")
        when = (
            bidi_ltr(format_local_time(float(raw_ts), zone, "%Y-%m-%d %H:%M"))
            if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and raw_ts > 0
            else "—"
        )
        age = format_relative_age(raw_ts, current_ts, lang) or "—"
        raw_tid = row.get("thread")
        topic_tag = ""
        if raw_tid is not None:
            topic_name = ""
            for item in self.ctx.store.list_topics():
                if str(item["thread"]) == str(raw_tid) and str(item.get("name") or "").strip():
                    topic_name = str(item["name"]).strip()
                    break
            topic_disp = topic_name if topic_name else f"#{raw_tid}"
            topic_tag = t("find.hit.topic_tag", lang, topic=bidi_ltr(html.escape(topic_disp)))
        max_chars = max(200, int(self.ctx.config.limits.text_limit) - 300)
        safe_text = self._truncate_html_safe(str(row.get("text") or ""), max_chars)
        body = t(
            "find.hit.title",
            lang,
            role=t(role_key, lang),
            when=when,
            age=age,
            topic=topic_tag,
            text=safe_text,
        )
        nav_row: list[InlineButton] = []
        mid = row.get("message_id")
        if isinstance(mid, int) and not isinstance(mid, bool):
            nav_row.append({"text": t("find.btn.jump", lang), "data": f"jump:{mid}"})
        nav_row.append({"text": t("find.hit.back", lang), "data": f"find:p:{qid}:{page}"})
        return body, [nav_row]

    def find_history(self, chat_id: int | str, query: str) -> None:
        """Search conversation history with Persian/Arabic normalization."""
        lang = self.ctx.language.resolve()
        text, buttons = self.render_find_page(query, lang, page=0)
        self.ctx.send_local(chat_id, text, buttons=buttons)
