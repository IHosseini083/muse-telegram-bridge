"""Topic-as-project domain service: pinned context/summary, cross-topic search, handoffs."""

from __future__ import annotations

import html
import logging
import time
from collections.abc import Mapping
from typing import Any

from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.security import SecretGuard
from telegram_bridge.errors import ErrorClass
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.models import ButtonRows, InboxItem, InlineButton, TopicProjectRecord
from telegram_bridge.presentation.i18n import bidi_ltr, format_digits, t
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

_LOGGER = get_logger("telegram_bridge.topic_projects")

MAX_TOPIC_CONTEXT_LEN = 600
MAX_TOPIC_SUMMARY_LEN = 1000
MAX_HANDOFF_EXCERPT_LEN = 400


def topic_project_key(chat_id: int | str, thread_id: int) -> str:
    """Return the canonical per-chat, per-topic key."""
    return f"{chat_id}:{int(thread_id)}"


def _normalize_persian(text: str | None) -> str:
    return (text or "").replace("ي", "ی").replace("ك", "ک").lower()


def _short_label(text: str, limit: int = 16) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _format_rel_age(ts: Any, now: float, lang: str) -> str:
    if not isinstance(ts, (int, float)) or isinstance(ts, bool) or float(ts) <= 0.0:
        return ""
    delta = max(0.0, now - float(ts))
    if delta < 60.0:
        return t("rel.just_now", lang)
    if delta < 3600.0:
        return t("rel.min_ago", lang, n=format_digits(int(delta // 60), lang))
    if delta < 86400.0:
        return t("rel.hr_ago", lang, n=format_digits(int(delta // 3600), lang))
    return t("rel.day_ago", lang, n=format_digits(int(delta // 86400), lang))


def _secret_blocked_response(surface: str) -> ApiResponse:
    log_event(_LOGGER, logging.WARNING, "secret_blocked", surface=surface)
    return {
        "ok": False,
        "secret_blocked": True,
        "error_class": ErrorClass.FORBIDDEN.value,
        "description": "outbound content blocked by secret policy",
    }


def _clean_text(raw: str | None, limit: int) -> str:
    if raw is None:
        return ""
    cleaned = raw.strip()
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip()
    return cleaned


def _entry_dict(cur: Mapping[str, Any], key: str) -> dict[str, Any]:
    val = cur.get(key)
    return dict(val) if isinstance(val, Mapping) else {}


class TopicProjectService:
    """Manages per-topic pinned context/summaries, cross-topic search, and private handoffs."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        *,
        secret_guard: SecretGuard | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.secret_guard = secret_guard or SecretGuard()

    def _read_all_raw(self) -> dict[str, Any]:
        raw = self.store.read_dict(self.store.paths.topic_projects)
        return dict(raw) if isinstance(raw, Mapping) else {}

    def get_project(self, chat_id: int | str, thread_id: int) -> TopicProjectRecord:
        """Read a single topic project record tolerantly."""
        key = topic_project_key(chat_id, thread_id)
        entry = self._read_all_raw().get(key)
        if not isinstance(entry, Mapping):
            return {"chat_id": chat_id, "thread_id": int(thread_id)}
        out: TopicProjectRecord = {
            "chat_id": entry.get("chat_id", chat_id),
            "thread_id": int(thread_id),
        }
        ctx_val = entry.get("context")
        if isinstance(ctx_val, str) and ctx_val.strip():
            out["context"] = ctx_val.strip()
        sum_val = entry.get("summary")
        if isinstance(sum_val, str) and sum_val.strip():
            out["summary"] = sum_val.strip()
        csum_val = entry.get("closed_summary")
        if isinstance(csum_val, str) and csum_val.strip():
            out["closed_summary"] = csum_val.strip()
        pmid = entry.get("pinned_message_id")
        if isinstance(pmid, int) and not isinstance(pmid, bool) and pmid > 0:
            out["pinned_message_id"] = pmid
        if isinstance(entry.get("pin_ok"), bool):
            out["pin_ok"] = bool(entry["pin_ok"])
        hmid = entry.get("handoff_message_id")
        if isinstance(hmid, int) and not isinstance(hmid, bool) and hmid > 0:
            out["handoff_message_id"] = hmid
        closed_at = entry.get("closed_at")
        if isinstance(closed_at, (int, float)) and not isinstance(closed_at, bool):
            out["closed_at"] = float(closed_at)
        updated_at = entry.get("updated_at")
        if isinstance(updated_at, (int, float)) and not isinstance(updated_at, bool):
            out["updated_at"] = float(updated_at)
        return out

    def list_projects(self, chat_id: int | str) -> dict[int, TopicProjectRecord]:
        """Return `{thread_id: TopicProjectRecord}` for one chat."""
        prefix = f"{chat_id}:"
        out: dict[int, TopicProjectRecord] = {}
        for key, entry in self._read_all_raw().items():
            if not key.startswith(prefix) or not isinstance(entry, Mapping):
                continue
            raw_tid = key[len(prefix) :]
            if not raw_tid.isdigit():
                continue
            tid = int(raw_tid)
            if tid <= 0:
                continue
            out[tid] = self.get_project(chat_id, tid)
        return out

    def _topic_meta(self, chat_id: int | str, thread_id: int) -> dict[str, Any]:
        for item in self.store.list_topics(chat_id=chat_id):
            if int(item["thread"]) == int(thread_id):
                return item
        return {"thread": int(thread_id), "chat_id": chat_id, "name": "", "status": "open"}

    def topic_name(self, chat_id: int | str, thread_id: int) -> str:
        """Return latest recorded name for a topic, or empty string."""
        return str(self._topic_meta(chat_id, thread_id).get("name") or "").strip()

    def topic_history_stats(self, thread_id: int, *, limit_highlights: int = 4) -> dict[str, Any]:
        """Compute message count, latest timestamp, and recent highlights for a topic thread."""
        target = str(int(thread_id))
        matches: list[dict[str, Any]] = []
        last_ts = 0.0
        for row in self.store.read_jsonl(self.store.paths.history):
            if row.get("role") not in ("user", "assistant"):
                continue
            if str(row.get("thread")) != target:
                continue
            matches.append(row)
            rts = row.get("ts")
            if isinstance(rts, (int, float)) and not isinstance(rts, bool) and float(rts) > last_ts:
                last_ts = float(rts)
        return {
            "count": len(matches),
            "last_ts": last_ts,
            "highlights": matches[-max(1, limit_highlights) :],
        }

    def build_local_summary(
        self,
        chat_id: int | str,
        thread_id: int,
        lang: str,
        *,
        now: float | None = None,
    ) -> str:
        """Build a deterministic zero-token summary from topic context and recent history."""
        _ = now
        proj = self.get_project(chat_id, thread_id)
        stats = self.topic_history_stats(thread_id, limit_highlights=3)
        parts: list[str] = []
        ctx = str(proj.get("context") or "").strip()
        if ctx:
            parts.append(ctx[:240])
        highlights = stats["highlights"]
        if highlights:
            for row in highlights:
                role_icon = "🧑" if row.get("role") == "user" else "🤖"
                snippet = " ".join(str(row.get("text") or "").split())[:140]
                if snippet and not self.secret_guard.contains_secret(snippet):
                    parts.append(f"{role_icon} {snippet}")
        if not parts:
            return t("topic.local_summary.empty", lang)
        joined = "\n".join(parts)
        return _clean_text(joined, MAX_TOPIC_SUMMARY_LEN)

    def worker_context_payload(self, chat_id: int | str, thread_id: int) -> dict[str, Any] | None:
        """Return safe worker-facing project context payload if context/summary exists."""
        if thread_id <= 0:
            return None
        proj = self.get_project(chat_id, thread_id)
        ctx = str(proj.get("context") or "").strip()
        summ = str(proj.get("summary") or proj.get("closed_summary") or "").strip()
        if not ctx and not summ:
            return None
        if (ctx and self.secret_guard.contains_secret(ctx)) or (
            summ and self.secret_guard.contains_secret(summ)
        ):
            return None
        payload: dict[str, Any] = {
            "thread_id": int(thread_id),
            "name": self.topic_name(chat_id, thread_id),
        }
        if ctx:
            payload["context"] = ctx
        if summ:
            payload["summary"] = summ
        return payload

    def render_project_card(
        self,
        chat_id: int | str,
        thread_id: int,
        lang: str,
        *,
        now: float | None = None,
    ) -> tuple[str, ButtonRows]:
        """Render the HTML project card and action buttons for a topic."""
        current_ts = now if now is not None else time.time()
        meta = self._topic_meta(chat_id, thread_id)
        proj = self.get_project(chat_id, thread_id)
        stats = self.topic_history_stats(thread_id, limit_highlights=1)

        raw_name = str(meta.get("name") or "").strip()
        label = bidi_ltr(html.escape(raw_name)) if raw_name else bidi_ltr(f"#{thread_id}")
        is_open = meta.get("status") != "closed"
        badge = t("topic.status.open" if is_open else "topic.status.closed", lang)

        lines: list[str] = [
            t(
                "topic.card.title",
                lang,
                label=label,
                tid=bidi_ltr(str(thread_id)),
                status=badge,
            )
        ]

        ctx = str(proj.get("context") or "").strip()
        if ctx:
            lines.append(t("topic.card.context", lang, text=html.escape(ctx)))
        else:
            lines.append(t("topic.card.context_empty", lang))

        summ = str(proj.get("summary") or proj.get("closed_summary") or "").strip()
        if summ:
            lines.append(t("topic.card.summary", lang, text=html.escape(summ)))
        else:
            lines.append(t("topic.card.summary_empty", lang))

        age = _format_rel_age(stats["last_ts"], current_ts, lang) or "—"
        lines.append(
            t(
                "topic.card.stats",
                lang,
                count=format_digits(stats["count"], lang),
                age=age,
            )
        )

        if proj.get("pinned_message_id") and proj.get("pin_ok") is False:
            lines.append(t("topic.pin_failed", lang))

        tid = int(thread_id)
        row1: list[InlineButton] = [
            {"text": t("topic.btn.pin", lang), "data": f"topic:pin:{tid}"},
            {"text": t("topic.btn.wsumm", lang), "data": f"topic:wsumm:{tid}"},
        ]
        if is_open:
            row2: list[InlineButton] = [
                {"text": t("topic.btn.close_summary", lang), "data": f"topic:csum:{tid}:0"},
                {"text": t("topic.btn.continue_private", lang), "data": f"topic:priv:{tid}"},
            ]
        else:
            row2 = [
                {
                    "text": t("topic.btn.reopen", lang, label=f"#{tid}"),
                    "data": f"topic:reopen:{tid}:0",
                },
                {"text": t("topic.btn.continue_private", lang), "data": f"topic:priv:{tid}"},
            ]
        row3: list[InlineButton] = [
            {"text": t("topic.btn.all_topics", lang), "data": "topic:list"},
        ]
        return "\n".join(lines), [row1, row2, row3]

    def _send_topic_message(
        self,
        chat_id: int | str,
        thread_id: int | None,
        text: str,
        buttons: ButtonRows,
    ) -> ApiResponse:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_notification": True,
            "reply_markup": build_keyboard(buttons, limits=self.config.limits),
        }
        if (
            isinstance(thread_id, int)
            and not isinstance(thread_id, bool)
            and thread_id > 0
            and str(chat_id) == str(self.config.owner_id)
        ):
            payload["message_thread_id"] = thread_id
        res = self.transport.call("sendMessage", payload, no_log=True)
        if (
            not res.get("ok")
            and "message_thread_id" in payload
            and "message thread not found" in str(res.get("description") or "").lower()
        ):
            payload.pop("message_thread_id", None)
            res = self.transport.call("sendMessage", payload, no_log=True)
            res["thread_fallback"] = True
        return res

    def sync_pinned_card(
        self,
        chat_id: int | str,
        thread_id: int,
        lang: str,
        *,
        pin: bool = True,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Create or edit the topic's pinned project card honestly."""
        current_ts = now if now is not None else time.time()
        key = topic_project_key(chat_id, thread_id)
        proj = self.get_project(chat_id, thread_id)
        body, buttons = self.render_project_card(chat_id, thread_id, lang, now=current_ts)

        existing_mid = proj.get("pinned_message_id")
        if isinstance(existing_mid, int) and existing_mid > 0:
            edit_res = self.transport.call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": existing_mid,
                    "text": body,
                    "parse_mode": "HTML",
                    "reply_markup": build_keyboard(buttons, limits=self.config.limits),
                },
                no_log=True,
            )
            edit_desc = str(edit_res.get("description") or "").lower()
            if edit_res.get("ok") or "not modified" in edit_desc:
                pin_ok = bool(proj.get("pin_ok", False))
                if pin and not pin_ok:
                    pin_res = self.transport.call(
                        "pinChatMessage",
                        {
                            "chat_id": chat_id,
                            "message_id": existing_mid,
                            "disable_notification": True,
                        },
                        no_log=True,
                    )
                    pin_ok = bool(pin_res.get("ok"))
                    if not pin_ok:
                        self.transport.call(
                            "editMessageText",
                            {
                                "chat_id": chat_id,
                                "message_id": existing_mid,
                                "text": f"{body}\n{t('topic.pin_failed', lang)}",
                                "parse_mode": "HTML",
                                "reply_markup": build_keyboard(buttons, limits=self.config.limits),
                            },
                            no_log=True,
                        )
                updated_meta = {
                    "pinned_message_id": existing_mid,
                    "pin_ok": pin_ok,
                    "updated_at": current_ts,
                }
                self.store.update_dict(
                    self.store.paths.topic_projects,
                    lambda cur: {
                        **cur,
                        key: {
                            **_entry_dict(cur, key),
                            "chat_id": chat_id,
                            "thread_id": int(thread_id),
                            **updated_meta,
                        },
                    },
                )
                return {"ok": True, **updated_meta}

        send_res = self._send_topic_message(chat_id, thread_id, body, buttons)
        result = send_res.get("result")
        mid = result.get("message_id") if isinstance(result, Mapping) else None
        if not send_res.get("ok") or not isinstance(mid, int):
            return {"ok": False, "pin_ok": False, "description": send_res.get("description", "")}

        pin_ok = False
        if pin:
            pin_res = self.transport.call(
                "pinChatMessage",
                {"chat_id": chat_id, "message_id": mid, "disable_notification": True},
                no_log=True,
            )
            pin_ok = bool(pin_res.get("ok"))
            if not pin_ok:
                self.transport.call(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": mid,
                        "text": f"{body}\n{t('topic.pin_failed', lang)}",
                        "parse_mode": "HTML",
                        "reply_markup": build_keyboard(buttons, limits=self.config.limits),
                    },
                    no_log=True,
                )

        saved_meta = {
            "pinned_message_id": mid,
            "pin_ok": pin_ok,
            "updated_at": current_ts,
        }
        self.store.update_dict(
            self.store.paths.topic_projects,
            lambda cur: {
                **cur,
                key: {
                    **_entry_dict(cur, key),
                    "chat_id": chat_id,
                    "thread_id": int(thread_id),
                    **saved_meta,
                },
            },
        )
        return {"ok": True, **saved_meta}

    def _update_field(
        self,
        chat_id: int | str,
        thread_id: int,
        field: str,
        text: str | None,
        *,
        limit: int,
        lang: str,
        pin: bool = True,
        now: float | None = None,
    ) -> ApiResponse:
        if thread_id <= 0:
            return {"ok": False, "description": "invalid thread_id"}
        cleaned = _clean_text(text, limit)
        if cleaned and self.secret_guard.contains_secret(cleaned):
            return _secret_blocked_response(f"topic_{field}")
        current_ts = now if now is not None else time.time()
        key = topic_project_key(chat_id, thread_id)
        prev = self.get_project(chat_id, thread_id)
        old_pmid = prev.get("pinned_message_id")

        def _mutate(cur: dict[str, Any]) -> dict[str, Any]:
            rec = dict(cur[key]) if isinstance(cur.get(key), Mapping) else {}
            rec["chat_id"] = chat_id
            rec["thread_id"] = int(thread_id)
            rec["updated_at"] = current_ts
            if cleaned:
                rec[field] = cleaned
            else:
                rec.pop(field, None)
            out = dict(cur)
            out[key] = rec
            return out

        updated_all = self.store.update_dict(self.store.paths.topic_projects, _mutate)
        updated_rec = updated_all.get(key, {})
        has_any = bool(
            str(updated_rec.get("context") or "").strip()
            or str(updated_rec.get("summary") or "").strip()
            or str(updated_rec.get("closed_summary") or "").strip()
        )
        log_event(
            _LOGGER,
            logging.INFO,
            "topic_context_updated",
            chat_id=chat_id,
            thread_id=int(thread_id),
            field=field,
            cleared=not bool(cleaned),
        )

        if not has_any and isinstance(old_pmid, int) and old_pmid > 0:
            self.transport.call(
                "unpinChatMessage",
                {"chat_id": chat_id, "message_id": old_pmid},
                no_log=True,
            )
            self.store.update_dict(
                self.store.paths.topic_projects,
                lambda cur: {
                    **cur,
                    key: {
                        k: v
                        for k, v in _entry_dict(cur, key).items()
                        if k not in ("pinned_message_id", "pin_ok")
                    },
                },
            )
            return {"ok": True, "thread_id": int(thread_id), "cleared": True, "unpinned": True}

        if pin or (isinstance(old_pmid, int) and old_pmid > 0):
            sync_res = self.sync_pinned_card(chat_id, thread_id, lang, pin=pin, now=current_ts)
            return {
                "ok": True,
                "thread_id": int(thread_id),
                "cleared": not bool(cleaned),
                "pin_ok": bool(sync_res.get("pin_ok", False)),
                "pinned_message_id": sync_res.get("pinned_message_id"),
            }
        return {"ok": True, "thread_id": int(thread_id), "cleared": not bool(cleaned)}

    def set_context(
        self,
        chat_id: int | str,
        thread_id: int,
        text: str | None,
        *,
        lang: str,
        pin: bool = True,
        now: float | None = None,
    ) -> ApiResponse:
        """Set or clear a topic's pinned project context."""
        return self._update_field(
            chat_id,
            thread_id,
            "context",
            text,
            limit=MAX_TOPIC_CONTEXT_LEN,
            lang=lang,
            pin=pin,
            now=now,
        )

    def set_summary(
        self,
        chat_id: int | str,
        thread_id: int,
        text: str | None,
        *,
        lang: str,
        pin: bool = True,
        now: float | None = None,
    ) -> ApiResponse:
        """Set or clear a topic's pinned summary."""
        return self._update_field(
            chat_id,
            thread_id,
            "summary",
            text,
            limit=MAX_TOPIC_SUMMARY_LEN,
            lang=lang,
            pin=pin,
            now=now,
        )

    def search_across_topics(
        self,
        chat_id: int | str,
        query: str,
        lang: str,
        *,
        now: float | None = None,
        limit: int = 8,
    ) -> tuple[str, ButtonRows | None]:
        """Search topic names, pinned context/summaries, and history grouped by topic."""
        _ = now
        needle = _normalize_persian(query.strip())
        if not needle:
            return t("topic.search.usage", lang), None

        topics_map: dict[int, dict[str, Any]] = {
            int(item["thread"]): item for item in self.store.list_topics(chat_id=chat_id)
        }
        projects_map = self.list_projects(chat_id)
        grouped: dict[int, dict[str, Any]] = {}

        def _ensure(tid: int) -> dict[str, Any]:
            rec = grouped.get(tid)
            if rec is None:
                meta = topics_map.get(tid, {"thread": tid, "name": "", "status": "open"})
                rec = {
                    "thread": tid,
                    "name": str(meta.get("name") or "").strip(),
                    "status": str(meta.get("status") or "open"),
                    "hits": 0,
                    "meta_hit": False,
                    "last_ts": 0.0,
                    "snippet": "",
                }
                grouped[tid] = rec
            return rec

        for tid in set(topics_map) | set(projects_map):
            meta = topics_map.get(tid, {})
            proj = projects_map.get(tid, {})
            name_txt = str(meta.get("name") or "")
            ctx_txt = str(proj.get("context") or "")
            sum_txt = str(proj.get("summary") or proj.get("closed_summary") or "")
            for candidate in (name_txt, ctx_txt, sum_txt):
                if candidate and needle in _normalize_persian(candidate):
                    entry = _ensure(tid)
                    entry["meta_hit"] = True
                    entry["hits"] += 1
                    if not entry["snippet"]:
                        entry["snippet"] = " ".join(candidate.split())[:100]
                    entry["last_ts"] = max(
                        float(entry["last_ts"]),
                        float(proj.get("updated_at") or meta.get("updated_at") or 0.0),
                    )
                    break

        for row in self.store.read_jsonl(self.store.paths.history):
            if row.get("role") not in ("user", "assistant"):
                continue
            raw_tid = row.get("thread")
            if not isinstance(raw_tid, int) or isinstance(raw_tid, bool) or raw_tid <= 0:
                continue
            text = str(row.get("text") or "")
            if not text or needle not in _normalize_persian(text):
                continue
            entry = _ensure(raw_tid)
            entry["hits"] += 1
            rts = row.get("ts")
            ts_val = (
                float(rts) if isinstance(rts, (int, float)) and not isinstance(rts, bool) else 0.0
            )
            if ts_val >= float(entry["last_ts"]):
                entry["last_ts"] = ts_val
                entry["snippet"] = " ".join(text.split())[:100]

        if not grouped:
            return t("topic.search.empty", lang, query=html.escape(query.strip()[:60])), None

        ranked = sorted(
            grouped.values(),
            key=lambda item: (-int(item["hits"]), -float(item["last_ts"]), -int(item["thread"])),
        )[: max(1, limit)]

        lines: list[str] = []
        rows: ButtonRows = []
        for item in ranked:
            tid = int(item["thread"])
            raw_name = str(item["name"] or "").strip()
            label = bidi_ltr(html.escape(raw_name)) if raw_name else bidi_ltr(f"#{tid}")
            short_lbl = _short_label(raw_name, 14) if raw_name else f"#{tid}"
            is_open = item["status"] != "closed"
            badge = t("topic.status.open" if is_open else "topic.status.closed", lang)
            hits_s = t("topic.search.hits", lang, count=format_digits(item["hits"], lang))
            snippet_esc = html.escape(str(item["snippet"] or ""))
            line = f"{badge} {label} ({hits_s})"
            if snippet_esc:
                line += f"\n   <i>{snippet_esc}</i>"
            lines.append(line)
            btn_row: list[InlineButton] = [
                {"text": t("topic.btn.card", lang, label=short_lbl), "data": f"topic:card:{tid}"}
            ]
            if not is_open:
                btn_row.append(
                    {
                        "text": t("topic.btn.reopen", lang, label=short_lbl),
                        "data": f"topic:reopen:{tid}:0",
                    }
                )
            rows.append(btn_row)

        body = t(
            "topic.search.title",
            lang,
            query=html.escape(query.strip()[:60]),
            count=format_digits(len(ranked), lang),
            lines="\n".join(lines),
        )
        return body, rows

    def close_with_summary(
        self,
        chat_id: int | str,
        thread_id: int,
        *,
        lang: str,
        custom_summary: str = "",
        post_handoff: bool = True,
        now: float | None = None,
    ) -> ApiResponse:
        """Close a topic via Telegram API, persist closing summary, and post private handoff."""
        if thread_id <= 0:
            return {"ok": False, "description": "invalid thread_id"}
        custom_clean = _clean_text(custom_summary, MAX_TOPIC_SUMMARY_LEN)
        if custom_clean and self.secret_guard.contains_secret(custom_clean):
            return _secret_blocked_response("topic_close_summary")

        current_ts = now if now is not None else time.time()
        meta = self._topic_meta(chat_id, thread_id)
        existing_name = str(meta.get("name") or "").strip()
        proj = self.get_project(chat_id, thread_id)

        final_summary = (
            custom_clean
            or str(proj.get("summary") or "").strip()
            or self.build_local_summary(chat_id, thread_id, lang, now=current_ts)
        )
        if not final_summary:
            final_summary = t("topic.handoff.summary_fallback", lang)

        res = self.transport.call(
            "closeForumTopic",
            {"chat_id": chat_id, "message_thread_id": int(thread_id)},
        )
        desc_low = str(res.get("description") or "").lower()
        if not res.get("ok") and "topic_not_modified" not in desc_low:
            return res

        self.store.record_topic(
            int(thread_id),
            chat_id,
            name=existing_name,
            source="handoff",
            status="closed",
        )
        key = topic_project_key(chat_id, thread_id)

        def _save_close(cur: dict[str, Any]) -> dict[str, Any]:
            rec = dict(cur[key]) if isinstance(cur.get(key), Mapping) else {}
            rec["chat_id"] = chat_id
            rec["thread_id"] = int(thread_id)
            rec["closed_summary"] = final_summary
            rec["closed_at"] = current_ts
            rec["updated_at"] = current_ts
            if not str(rec.get("summary") or "").strip() and custom_clean:
                rec["summary"] = custom_clean
            out = dict(cur)
            out[key] = rec
            return out

        self.store.update_dict(self.store.paths.topic_projects, _save_close)

        if proj.get("pinned_message_id"):
            self.sync_pinned_card(chat_id, thread_id, lang, pin=False, now=current_ts)

        handoff_mid: int | None = None
        if post_handoff:
            label = (
                bidi_ltr(html.escape(existing_name)) if existing_name else bidi_ltr(f"#{thread_id}")
            )
            short_lbl = _short_label(existing_name, 14) if existing_name else f"#{thread_id}"
            body = t(
                "topic.handoff.title",
                lang,
                label=label,
                tid=bidi_ltr(str(thread_id)),
                summary=html.escape(final_summary),
            )
            buttons: ButtonRows = [
                [
                    {
                        "text": t("topic.btn.reopen", lang, label=short_lbl),
                        "data": f"topic:reopen:{int(thread_id)}:0",
                    },
                    {
                        "text": t("topic.btn.continue_private", lang),
                        "data": f"topic:priv:{int(thread_id)}",
                    },
                ],
                [{"text": t("action.save", lang), "data": "save:0"}],
            ]
            # Always post handoff card to owner's MAIN private chat (thread_id=None).
            send_res = self._send_topic_message(self.config.owner_id, None, body, buttons)
            result = send_res.get("result")
            if isinstance(result, Mapping) and isinstance(result.get("message_id"), int):
                handoff_mid = int(result["message_id"])
                self.store.update_dict(
                    self.store.paths.topic_projects,
                    lambda cur: {
                        **cur,
                        key: {
                            **_entry_dict(cur, key),
                            "handoff_message_id": handoff_mid,
                        },
                    },
                )

        log_event(
            _LOGGER,
            logging.INFO,
            "topic_closed_handoff",
            chat_id=chat_id,
            thread_id=int(thread_id),
            handoff_posted=handoff_mid is not None,
        )
        return {
            "ok": True,
            "thread_id": int(thread_id),
            "status": "closed",
            "summary": final_summary,
            "handoff_message_id": handoff_mid,
        }

    def continue_in_private(
        self,
        *,
        source_chat_id: int | str,
        source_chat_type: str,
        source_title: str = "",
        source_thread_id: int | None = None,
        source_message_id: int | None = None,
        excerpt: str = "",
        note: str = "",
        lang: str,
        now: float | None = None,
    ) -> tuple[bool, list[InboxItem]]:
        """Hand off a group message or private topic into the owner's main private chat."""
        _ = now
        if source_chat_type not in ("private", "group", "supergroup"):
            return False, []
        clean_excerpt = _clean_text(excerpt, MAX_HANDOFF_EXCERPT_LEN)
        clean_note = _clean_text(note, MAX_HANDOFF_EXCERPT_LEN)
        if (clean_excerpt and self.secret_guard.contains_secret(clean_excerpt)) or (
            clean_note and self.secret_guard.contains_secret(clean_note)
        ):
            log_event(
                _LOGGER,
                logging.WARNING,
                "secret_blocked",
                surface="continue_in_private",
            )
            self._send_topic_message(
                self.config.owner_id,
                None,
                t("secret.manual_delete", lang),
                [],
            )
            return False, []

        is_group = source_chat_type in ("group", "supergroup")
        handoff_source: dict[str, Any]
        buttons: ButtonRows = []
        if is_group:
            src_label = source_title.strip() or str(source_chat_id)
            handoff_source = {
                "kind": "group",
                "source_chat_id": source_chat_id,
                "source_title": src_label,
                "source_message_id": source_message_id,
            }
            if clean_excerpt:
                handoff_source["excerpt"] = clean_excerpt
            card_body = t(
                "topic.private.from_group",
                lang,
                source=bidi_ltr(html.escape(src_label)),
                excerpt=html.escape(clean_excerpt or clean_note or "—"),
            )
        else:
            tid = int(source_thread_id) if isinstance(source_thread_id, int) else 0
            t_name = self.topic_name(self.config.owner_id, tid) if tid > 0 else ""
            proj = self.get_project(self.config.owner_id, tid) if tid > 0 else {}
            ctx = str(proj.get("context") or "").strip()
            summ = str(proj.get("summary") or proj.get("closed_summary") or "").strip()
            src_label = t_name or (f"#{tid}" if tid > 0 else "main")
            handoff_source = {
                "kind": "topic",
                "source_chat_id": self.config.owner_id,
                "source_thread_id": tid or None,
                "source_topic_name": t_name,
            }
            if ctx and not self.secret_guard.contains_secret(ctx):
                handoff_source["context"] = ctx
            if summ and not self.secret_guard.contains_secret(summ):
                handoff_source["summary"] = summ
            if clean_excerpt:
                handoff_source["excerpt"] = clean_excerpt
            display_excerpt = clean_excerpt or summ or ctx or clean_note or "—"
            card_body = t(
                "topic.private.from_topic",
                lang,
                source=bidi_ltr(html.escape(src_label)),
                excerpt=html.escape(display_excerpt[:MAX_HANDOFF_EXCERPT_LEN]),
            )
            if tid > 0:
                buttons.append(
                    [
                        {
                            "text": t("topic.btn.card", lang, label=_short_label(src_label, 14)),
                            "data": f"topic:card:{tid}",
                        }
                    ]
                )

        # Exclusively send private handoff card to OWNER main private chat (never to group).
        self._send_topic_message(self.config.owner_id, None, card_body, buttons)
        log_event(
            _LOGGER,
            logging.INFO,
            "continue_in_private",
            kind=handoff_source["kind"],
            source_chat_id=source_chat_id,
            source_thread_id=source_thread_id,
            source_message_id=source_message_id,
        )
        item: InboxItem = {
            "type": "continue_private",
            "chat_id": self.config.owner_id,
            "message_id": None,
            "message_thread_id": None,
            "text": clean_note or t("topic.private.default_prompt", lang),
            "handoff_source": handoff_source,
            "thinking": "bubble",
        }
        return True, [item]
