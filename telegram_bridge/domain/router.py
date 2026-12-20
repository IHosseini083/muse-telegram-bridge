"""Update dispatcher, album collector, and queue-first inbox pipeline."""

from __future__ import annotations

import contextvars
import logging
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any

from telegram_bridge.config import (
    BridgeConfig,
    is_rich_enabled,
    is_streaming_enabled,
    is_voice_env_disabled,
    normalize_status_verbosity,
    task_key,
)
from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.callbacks import CallbackHandler
from telegram_bridge.domain.commands import CommandHandler, message_to_item
from telegram_bridge.domain.language import LanguageService
from telegram_bridge.domain.reminders import ReminderService, parse_when
from telegram_bridge.domain.security import OwnerFirewall, SecretGuard
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.domain.voice import download_voice_media, extract_voice_media
from telegram_bridge.logging_utils import (
    correlation_id,
    correlation_scope,
    current_correlation_id,
    get_logger,
    log_event,
)
from telegram_bridge.models import InboxItem, WorkerPrefs
from telegram_bridge.presentation.i18n import bidi_ltr, t
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import TelegramTransport
from telegram_bridge.tz import resolve_owner_timezone

_LOGGER = get_logger("telegram_bridge.router")


def _as_map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


class AlbumCollector:
    """Buffers media_group_id items briefly and emits a single combined album item."""

    def __init__(self, buffer_seconds: float = 1.2, store: StateStore | None = None) -> None:
        self._buffer_seconds = buffer_seconds
        self._store = store
        self._groups: dict[str, dict[str, Any]] = (
            store.load_pending_albums() if store is not None else {}
        )

    @property
    def has_pending(self) -> bool:
        return bool(self._groups)

    def clear(self) -> None:
        self._groups.clear()
        if self._store is not None:
            self._store.save_pending_albums(self._groups)

    def collect(self, items: Sequence[InboxItem], now: float) -> list[InboxItem]:
        """Buffer album items and release any groups whose buffer window elapsed."""
        passthrough: list[InboxItem] = []
        changed = False
        for item in items:
            gid = item.get("media_group_id")
            if isinstance(gid, str) and gid:
                entry = self._groups.setdefault(gid, {"items": [], "ts": now})
                entry["items"].append(dict(item))
                changed = True
            else:
                passthrough.append(item)

        ready: list[InboxItem] = []
        for gid in list(self._groups):
            if now - float(self._groups[gid]["ts"]) >= self._buffer_seconds:
                ready.append(self._combine(self._groups.pop(gid)["items"]))
                changed = True
        if changed and self._store is not None:
            self._store.save_pending_albums(self._groups)
        return passthrough + ready

    def flush_all(self) -> list[InboxItem]:
        """Immediately emit all buffered albums (used on graceful shutdown)."""
        ready: list[InboxItem] = []
        for gid in list(self._groups):
            ready.append(self._combine(self._groups.pop(gid)["items"]))
        if self._store is not None:
            self._store.save_pending_albums(self._groups)
        return ready

    @staticmethod
    def _combine(group: list[dict[str, Any]]) -> InboxItem:
        base: InboxItem = dict(group[0])  # type: ignore[assignment]
        base["photos"] = [str(g["photo_file_id"]) for g in group if g.get("photo_file_id")]
        base["documents"] = [g["document"] for g in group if g.get("document")]
        base["videos"] = [g["video"] for g in group if g.get("video")]
        base["text"] = next((str(g["text"]) for g in group if g.get("text")), "")
        return base


class UpdateRouter:
    """Enforces owner firewall, secret guard, language detection, and queue-first dispatch."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        firewall: OwnerFirewall,
        secret_guard: SecretGuard,
        reminders: ReminderService,
        approvals: ApprovalService,
        thinking: ThinkingManager,
        commands: CommandHandler,
        callbacks: CallbackHandler,
        albums: AlbumCollector | None = None,
        language: LanguageService | None = None,
        *,
        metrics: MetricsStore | None = None,
        heartbeat: Any = None,
        updater: Any = None,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.firewall = firewall
        self.secret_guard = secret_guard
        self.reminders = reminders
        self.approvals = approvals
        self.thinking = thinking
        self.commands = commands
        self.callbacks = callbacks
        self.albums = albums or AlbumCollector(config.timing.album_buffer_s, store=store)
        self.language = language or LanguageService(store)
        self.metrics = metrics
        self.heartbeat = heartbeat
        self.updater = updater
        self._last_overflow_alert_ts = 0.0

    def _record_owner_interaction(self) -> None:
        if self.heartbeat is not None:
            self.heartbeat.record_owner_interaction()
        if self.updater is not None:
            self.updater.record_owner_interaction_confirmed()

    def settings_subset(self) -> WorkerPrefs:
        """Return compact user preference flags (including resolved language) for workers."""
        settings = self.store.get_settings()
        subset: WorkerPrefs = {
            "length": str(settings.get("length") or "normal"),
            "voice_lock": bool(settings.get("voice_lock", True)) or is_voice_env_disabled(),
            "status_verbosity": normalize_status_verbosity(
                settings.get("status_verbosity", "normal")
            ),
            "actions": bool(settings.get("actions", True)),
            "suggest": bool(settings.get("suggest", True)),
            "timer": bool(settings.get("timer", True)),
            "stream": is_streaming_enabled(settings),
            "rich": is_rich_enabled(settings),
            "language": self.language.resolve(),
            "language_mode": self.language.mode(),
        }
        return subset

    def dispatch(self, update: Mapping[str, Any]) -> list[InboxItem]:
        """Process one Telegram Update behind the HARD owner-only firewall."""
        sid, kind, drop_chat_id = self.firewall.extract_sender(update)
        uid = update.get("update_id")
        if not self.firewall.is_owner(sid):
            # HARD INVARIANT: non-owners get ZERO API calls, ZERO queued items, IDs-only log.
            reason = "not_owner" if sid is not None else "unsupported"
            self.store.log_dropped(
                update_id=uid,
                reason=reason,
                from_id=sid,
                chat_id=drop_chat_id,
            )
            if self.metrics is not None:
                self.metrics.inc_labeled("dropped_reasons", reason)
            log_event(
                _LOGGER,
                logging.INFO,
                "update_dropped",
                update_id=uid,
                reason=reason,
                from_id=sid,
                chat_id=drop_chat_id,
            )
            return []

        if self.metrics is not None:
            self.metrics.inc("updates_received")

        msg_obj = update.get(kind) if isinstance(kind, str) else None
        msg_id = msg_obj.get("message_id") if isinstance(msg_obj, Mapping) else None
        with correlation_scope(drop_chat_id, msg_id):
            log_event(_LOGGER, logging.INFO, "update_received", update_id=uid, kind=kind)
            out: list[InboxItem] = []
            if kind == "message":
                msg = update.get("message")
                out = self._handle_message(msg) if isinstance(msg, Mapping) else []
            elif kind == "edited_message":
                msg = update.get("edited_message")
                out = self._handle_edited_message(msg) if isinstance(msg, Mapping) else []
            elif kind == "callback_query":
                cb = update.get("callback_query")
                if isinstance(cb, Mapping):
                    self._record_owner_interaction()
                    out = self.callbacks.handle(cb)
            elif kind == "inline_query":
                iq = update.get("inline_query")
                if isinstance(iq, Mapping):
                    self._record_owner_interaction()
                    self._handle_inline_query(iq)
                return []
            elif kind == "chosen_inline_result":
                res = update.get("chosen_inline_result")
                if not isinstance(res, Mapping):
                    return []
                self._record_owner_interaction()
                self.language.observe_owner_text(str(res.get("query") or ""))
                out = [
                    {
                        "type": "inline",
                        "inline_message_id": res.get("inline_message_id"),
                        "inline_kind": res.get("result_id"),
                        "inline_task": res.get("query"),
                        "chat_id": self.config.owner_id,
                        "message_id": None,
                        "text": str(res.get("query") or ""),
                    }
                ]
            elif kind == "message_reaction":
                # Reactions do NOT reset the 12h heartbeat inactivity clock.
                reaction = update.get("message_reaction")
                if isinstance(reaction, Mapping):
                    self._handle_reaction(reaction)
                return []
            elif kind == "stopped_message_generation":
                self._record_owner_interaction()
                stopped = update.get("stopped_message_generation")
                if isinstance(stopped, Mapping):
                    chat = _as_map(stopped.get("chat"))
                    cid = chat.get("id", self.config.owner_id)
                    raw_draft_id = stopped.get("draft_id")
                    raw_msg_id = stopped.get("message_id")
                    matched_key = self.thinking.resolve_active_key(
                        cid,
                        draft_id=raw_draft_id if isinstance(raw_draft_id, int) else None,
                        message_id=raw_msg_id if isinstance(raw_msg_id, int) else None,
                    )
                    self.commands.stop_flow(cid, matched_key)
                return []
            if isinstance(uid, int):
                for item in out:
                    item.setdefault("update_id", uid)
            return out

    def _redact_secret_message(self, message: Mapping[str, Any]) -> list[InboxItem]:
        lang = self.language.resolve()
        chat = _as_map(message.get("chat"))
        chat_id = chat.get("id", self.config.owner_id)
        mid = message.get("message_id")
        res = self.transport.call("deleteMessage", {"chat_id": chat_id, "message_id": mid})
        if res.get("ok"):
            self.commands.send_local(chat_id, t("secret.deleted", lang))
        else:
            self.commands.send_local(chat_id, t("secret.manual_delete", lang))
        return [
            {
                "type": None,
                "message_id": mid,
                "chat_id": chat_id,
                "message_thread_id": message.get("message_thread_id"),
                "text": "[REDACTED-SECRET]",
                "thinking": "bubble",
            }
        ]

    def _handle_edited_message(self, message: Mapping[str, Any]) -> list[InboxItem]:
        chat = _as_map(message.get("chat"))
        if chat.get("type") != "private" and not self.firewall.is_group_invoked(message):
            return []
        self._record_owner_interaction()
        body = str(message.get("text") or message.get("caption") or "")
        if self.secret_guard.contains_secret(body):
            return self._redact_secret_message(message)
        self.language.observe_owner_text(body)
        return [message_to_item(message, "edit")]

    def _handle_message(self, message: Mapping[str, Any]) -> list[InboxItem]:
        chat = _as_map(message.get("chat"))
        chat_id = chat.get("id", self.config.owner_id)
        text = str(message.get("text") or "")
        caption = str(message.get("caption") or "")
        combined_text = text or caption

        # Record topic service messages without queueing.
        if (
            message.get("forum_topic_created")
            or message.get("forum_topic_edited")
            or message.get("forum_topic_closed")
        ):
            self.store.append_jsonl_locked(
                self.store.paths.topics,
                [
                    {
                        "ts": time.time(),
                        "thread": message.get("message_thread_id"),
                        "chat_id": chat_id,
                    }
                ],
            )
            return []

        if chat.get("type") in ("group", "supergroup"):
            if not self.firewall.is_group_invoked(message):
                return []
            self.store.allow_chat(chat_id)

        cmd_head = (
            text.strip().split(None, 1)[0].split("@")[0].lower()
            if text.strip().startswith("/")
            else ""
        )
        if cmd_head != "/awake":
            self._record_owner_interaction()

        # Record private topic thread mapping on inbound owner messages.
        if (
            str(chat_id) == str(self.config.owner_id)
            and isinstance(message.get("message_thread_id"), int)
            and isinstance(message.get("message_id"), int)
        ):
            self.store.record_thread(int(message["message_id"]), int(message["message_thread_id"]))

        # Secret guard covers BOTH text AND caption before any queueing, detection, or logging.
        if self.secret_guard.contains_secret(combined_text):
            return self._redact_secret_message(message)

        # Auto language detection (no-op in manual mode, or for commands/short/code text).
        lang = self.language.observe_owner_text(combined_text)

        # Voice / audio / video_note handling (lock check + end-to-end download when unlocked)
        voice_kind, voice_meta, voice_forwarded = extract_voice_media(message)
        if voice_kind is not None and voice_meta is not None:
            if self.store.get_settings().get("voice_lock", True) or is_voice_env_disabled():
                self.commands.send_local(
                    chat_id,
                    t("voice.locked", lang),
                    reply_to=message.get("message_id"),
                )
                return []
            item = message_to_item(message)
            downloaded = download_voice_media(
                self.config,
                self.store,
                self.transport,
                chat_id,
                message.get("message_id"),
                voice_meta,
                forwarded=voice_forwarded,
            )
            if voice_kind == "voice":
                item["voice"] = downloaded
            elif voice_kind == "audio":
                item["audio"] = downloaded
            elif voice_kind == "video_note":
                item["video_note"] = downloaded
            item["voice_media"] = dict(downloaded)  # type: ignore[typeddict-item]
            if downloaded.get("download_error"):
                reason = bidi_ltr(str(downloaded["download_error"])[:80])
                err_key = (
                    "voice.forwarded_unavailable" if voice_forwarded else "voice.download_failed"
                )
                self.commands.send_local(
                    chat_id,
                    t(err_key, lang, reason=reason),
                    reply_to=message.get("message_id"),
                )
                if not combined_text.strip():
                    return []
            return [item]

        # Slash commands
        if text.startswith("/"):
            return self.commands.handle(message, text)

        # Pending mode prompt continuation
        pending_mode = self._pop_active_mode(chat_id)
        if pending_mode is not None:
            prompt_id = pending_mode.get("prompt_id")
            if isinstance(prompt_id, int):
                self.transport.call(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": prompt_id,
                        "text": t("mode.received", lang),
                        "parse_mode": "HTML",
                        "reply_markup": build_keyboard([]),
                    },
                    no_log=True,
                )
            item = message_to_item(message)
            item["mode"] = pending_mode.get("mode")
            return [item]

        # Photo without caption (single photo, not part of an album) -> quick menu
        if (
            message.get("photo")
            and not caption
            and not message.get("media_group_id")
            and chat.get("type") == "private"
        ):
            mid = message.get("message_id")
            photos = message["photo"]
            if isinstance(mid, int) and isinstance(photos, list) and photos:
                file_id = photos[-1].get("file_id")
                menu_res = self.commands.send_local(
                    chat_id,
                    t("photo.menu.prompt", lang),
                    reply_to=mid,
                    buttons=[
                        [
                            {"text": t("photo.menu.desc", lang), "data": f"img:desc:{mid}"},
                            {"text": t("photo.menu.ocr", lang), "data": f"img:ocr:{mid}"},
                        ],
                        [
                            {"text": t("photo.menu.edit", lang), "data": f"img:edit:{mid}"},
                            {"text": t("photo.menu.like", lang), "data": f"img:like:{mid}"},
                        ],
                    ],
                )
                menu_res_obj = menu_res.get("result")
                menu_msg_id = (
                    menu_res_obj.get("message_id") if isinstance(menu_res_obj, dict) else None
                )
                self.store.update_dict(
                    self.store.paths.photo_menu,
                    lambda cur: {
                        **cur,
                        str(mid): {
                            "file_id": file_id,
                            "menu_msg_id": menu_msg_id,
                            "chat_id": chat_id,
                            "ts": time.time(),
                        },
                    },
                )
                return []

        # Text sent within 10 min after a captionless photo attaches to that photo.
        if text and chat.get("type") == "private" and not message.get("reply_to_message"):
            attached = self._pop_recent_photo(chat_id)
            if attached is not None:
                menu_msg_id = attached.get("menu_msg_id")
                if isinstance(menu_msg_id, int):
                    self.transport.call(
                        "editMessageReplyMarkup",
                        {
                            "chat_id": chat_id,
                            "message_id": menu_msg_id,
                            "reply_markup": build_keyboard([]),
                        },
                        no_log=True,
                    )
                item = message_to_item(message)
                item["photo_file_id"] = attached.get("file_id")
                item["photo_attached"] = True
                return [item]

        # Reply with just a time expression -> quick reminder
        reply_to = message.get("reply_to_message")
        if isinstance(reply_to, Mapping) and text:
            _, tz_name, tz_err = resolve_owner_timezone(
                self.store.get_settings(), self.config.timezone
            )
            if not (tz_err is not None and tz_name == "UNSET"):
                ts, rest = parse_when(text, tz=tz_name, allow_bare_hour=False)
                if ts is not None and not rest:
                    fallback_rem = t("reminder.default_text", lang)
                    rem_text = str(reply_to.get("text") or reply_to.get("caption") or fallback_rem)[
                        :200
                    ]
                    self.reminders.add(ts, rem_text, reply_to.get("message_id"), created_tz=tz_name)
                    self.commands.send_local(
                        chat_id,
                        t("reminder.registered", lang),
                        reply_to=message.get("message_id"),
                    )
                    return []

        return [message_to_item(message)]

    def _pop_active_mode(self, chat_id: int | str) -> dict[str, Any] | None:
        now = time.time()
        ttl = self.config.timing.mode_prompt_ttl_s
        chat_str = str(chat_id)
        popped: list[dict[str, Any] | None] = [None]

        def _extract(cur: dict[str, Any]) -> dict[str, Any]:
            rec = cur.get(chat_str)
            if not isinstance(rec, Mapping):
                return cur
            if now - float(rec.get("ts", 0)) < ttl:
                popped[0] = dict(rec)
            return {k: v for k, v in cur.items() if k != chat_str}

        self.store.update_dict(self.store.paths.modes, _extract)
        return popped[0]

    def _pop_recent_photo(self, chat_id: int | str) -> dict[str, Any] | None:
        now = time.time()
        ttl = self.config.timing.photo_menu_ttl_s
        popped: list[dict[str, Any] | None] = [None]

        def _extract(cur: dict[str, Any]) -> dict[str, Any]:
            best_key: str | None = None
            best_ts = 0.0
            for k, v in cur.items():
                if not isinstance(v, Mapping):
                    continue
                ts = float(v.get("ts", 0))
                if (
                    now - ts < ttl
                    and str(v.get("chat_id", self.config.owner_id)) == str(chat_id)
                    and ts >= best_ts
                ):
                    best_ts = ts
                    best_key = k
            if best_key is None:
                return cur
            popped[0] = dict(cur[best_key])
            return {k: v for k, v in cur.items() if k != best_key}

        self.store.update_dict(self.store.paths.photo_menu, _extract)
        return popped[0]

    def _handle_inline_query(self, query_obj: Mapping[str, Any]) -> None:
        query = str(query_obj.get("query") or "")
        lang = self.language.observe_owner_text(query)
        options = (
            ("ask", t("inline.ask", lang)),
            ("tr", t("inline.tr", lang)),
            ("rw", t("inline.rw", lang)),
            ("srch", t("inline.srch", lang)),
        )
        results = [
            {
                "type": "article",
                "id": rid,
                "title": title,
                "description": query[:80],
                "input_message_content": {"message_text": t("thinking.initial", lang)},
                "reply_markup": build_keyboard(
                    [[{"text": t("thinking.btn.stop", lang), "data": "noop"}]]
                ),
            }
            for rid, title in options
        ]
        self.transport.call(
            "answerInlineQuery",
            {
                "inline_query_id": query_obj.get("id"),
                "results": results,
                "cache_time": 0,
                "is_personal": True,
            },
        )

    def _handle_reaction(self, reaction: Mapping[str, Any]) -> None:
        chat = _as_map(reaction.get("chat"))
        chat_id = chat.get("id")
        new_list = reaction.get("new_reaction")
        emojis = [
            str(x.get("emoji"))
            for x in (new_list if isinstance(new_list, list) else [])
            if isinstance(x, Mapping) and x.get("type") == "emoji" and x.get("emoji")
        ]
        self.store.append_jsonl_locked(
            self.store.paths.history,
            [
                {
                    "ts": time.time(),
                    "role": "reaction",
                    "text": " ".join(emojis),
                    "chat_id": chat_id,
                    "message_id": reaction.get("message_id"),
                }
            ],
        )
        if "👎" in emojis and chat_id == self.config.owner_id:
            lang = self.language.resolve()
            mid = reaction.get("message_id")
            self.commands.send_local(
                chat_id,
                t("reaction.thumbs_down", lang),
                buttons=[
                    [
                        {"text": t("reaction.btn.regen", lang), "data": f"act:regen:{mid}"},
                        {"text": t("reaction.btn.long", lang), "data": f"act:long:{mid}"},
                    ]
                ],
            )

    def mark_concurrent(self, items: list[InboxItem]) -> list[InboxItem]:
        """Tag items when another task is still active in pending.json."""
        pending = self.store.read_pending()
        now = time.time()
        fresh = {k: v for k, v in pending.items() if now - v < self.config.timing.pending_fresh_s}
        if not fresh:
            return items
        active_key = list(fresh)[-1]
        active_mid = active_key.split(":")[-1]
        active_text = ""
        hist = self.store.read_jsonl(self.store.paths.history, limit=40)
        for row in reversed(hist):
            if row.get("role") == "user" and str(row.get("message_id")) == active_mid:
                active_text = str(row.get("text") or "")[:200]
                break
        for item in items:
            item["concurrent"] = True
            item["active_task_id"] = active_key
            if active_text:
                item["active_task_text"] = active_text
        return items

    def queue_items(self, items: list[InboxItem]) -> None:
        """Queue-first invariant: append to inbox.jsonl under inbox.lock BEFORE feedback calls."""
        if not items:
            return
        tagged = self.mark_concurrent(items)
        prefs = self.settings_subset()
        probe_action = self.heartbeat.pending_probe_action() if self.heartbeat is not None else None
        now = time.time()
        for item in tagged:
            item["prefs"] = prefs
            if probe_action is not None:
                item["probe_action"] = probe_action
            item.setdefault("queued_at", now)
            cid = item.get("chat_id")
            mid = item.get("message_id")
            uid = item.get("update_id")
            item.setdefault("correlation_id", correlation_id(cid, mid))
            if "idempotency_key" not in item:
                item["idempotency_key"] = f"upd:{uid}" if uid is not None else f"msg:{cid}:{mid}"

        # 1. QUEUE FIRST under inbox.lock so the hook wakes a worker in < 0.3 s.
        written, spilled = self.store.append_inbox_locked(tagged)
        if self.metrics is not None and written:
            self.metrics.inc("queued_items", written)
            if spilled:
                self.metrics.inc("inbox_overflow_spilled", spilled)
        log_event(_LOGGER, logging.INFO, "queued", count=len(tagged), spilled=spilled)
        if spilled > 0 and (now - self._last_overflow_alert_ts) >= 60.0:
            self._last_overflow_alert_ts = now
            self.commands.send_local(
                self.config.owner_id,
                t(
                    "inbox.overflow_alert",
                    str(prefs.get("language") or self.language.resolve()),
                    count=spilled,
                    total=self.store.overflow_count(),
                ),
            )

        # 2. Record per-task pending entries.
        pending_keys = [
            task_key(cid, mid)
            for item in tagged
            if (cid := item.get("chat_id")) is not None
            and (mid := item.get("message_id")) is not None
        ]
        if pending_keys:
            self.store.record_pending(pending_keys)

        # 3. Auto-log incoming owner user messages (never raw secrets, already redacted above).
        now = time.time()
        hist_rows = [
            {
                "ts": now,
                "role": "user",
                "text": str(item.get("text") or ""),
                "thread": item.get("message_thread_id"),
                "chat_id": item.get("chat_id"),
                "message_id": item.get("message_id"),
            }
            for item in tagged
            if item.get("type") in (None, "group", "edit") and item.get("text")
        ]
        if hist_rows:
            self.store.append_jsonl_locked(self.store.paths.history, hist_rows)

        # 4. Feedback off the wake path (sync in tests when sync_bg=True).
        ui_lang = str(prefs.get("language") or self.language.resolve())

        def _feedback() -> None:
            inherited_cid = current_correlation_id()
            for item in tagged:
                mid = item.get("message_id")
                cid = item.get("chat_id")
                if mid is not None and cid is not None:
                    if inherited_cid is not None:
                        self._send_feedback_item(item, ui_lang)
                    else:
                        with correlation_scope(cid, mid):
                            self._send_feedback_item(item, ui_lang)

        if self.config.sync_bg:
            _feedback()
        else:
            ctx = contextvars.copy_context()
            threading.Thread(target=ctx.run, args=(_feedback,), daemon=True).start()

    def _send_feedback_item(self, item: Mapping[str, Any], ui_lang: str) -> None:
        mid = item.get("message_id")
        cid = item.get("chat_id")
        if mid is None or cid is None:
            return
        self.transport.call(
            "setMessageReaction",
            {
                "chat_id": cid,
                "message_id": mid,
                "reaction": [{"type": "emoji", "emoji": "👀"}],
            },
        )
        raw_thread = item.get("message_thread_id")
        thread_id = int(raw_thread) if isinstance(raw_thread, int) else None
        self.thinking.start(
            cid,
            mid,
            self.commands.send_local,
            lang=ui_lang,
            thread_id=thread_id,
            concurrent=bool(item.get("concurrent")),
        )
        if self.approvals.get_pending_for(cid, mid) is None:
            self.transport.call("sendChatAction", {"chat_id": cid, "action": "typing"})
