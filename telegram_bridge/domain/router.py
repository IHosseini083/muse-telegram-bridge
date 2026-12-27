"""Update dispatcher, album collector, and queue-first inbox pipeline."""

from __future__ import annotations

import contextvars
import html
import logging
import queue
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from telegram_bridge.config import (
    DEFAULT_ACTIONS,
    DEFAULT_SUGGEST,
    BridgeConfig,
    is_backup_enabled,
    is_rich_enabled,
    is_streaming_enabled,
    is_voice_env_disabled,
    normalize_status_verbosity,
    task_key,
)
from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.callbacks import CallbackHandler
from telegram_bridge.domain.commands import CommandHandler, message_to_item
from telegram_bridge.domain.commands_backup import parse_backup_schedule_intent
from telegram_bridge.domain.language import LanguageService
from telegram_bridge.domain.reminders import ReminderService, format_reminder_when, parse_when
from telegram_bridge.domain.security import OwnerFirewall, SecretGuard
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.domain.voice import (
    download_voice_media,
    extract_voice_media,
    format_forward_origin,
    is_forwarded_message,
    precheck_voice_media,
    resolve_voice_reply_mode,
    should_reply_with_voice,
)
from telegram_bridge.logging_utils import (
    RepeatedEventAggregator,
    correlation_id,
    correlation_scope,
    current_correlation_id,
    get_logger,
    log_event,
)
from telegram_bridge.models import InboxItem, VoiceMeta, WorkerPrefs
from telegram_bridge.presentation.error_explain import clean_error_detail, explain_error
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
    """Buffers media_group_id items with sliding window, dedupe, cap, and two-phase commit."""

    def __init__(
        self,
        buffer_seconds: float = 1.2,
        store: StateStore | None = None,
        *,
        max_items: int = 10,
        max_wait_s: float = 10.0,
    ) -> None:
        self._buffer_seconds = buffer_seconds
        self._max_items = max(1, int(max_items))
        self._max_wait_s = max(float(buffer_seconds), float(max_wait_s))
        self._store = store
        self._lock = threading.Lock()
        self._seal_seq = 0
        self._groups: dict[str, dict[str, Any]] = (
            store.load_pending_albums() if store is not None else {}
        )

    @property
    def has_pending(self) -> bool:
        with self._lock:
            return bool(self._groups)

    def clear(self) -> None:
        with self._lock:
            self._groups.clear()
            if self._store is not None:
                self._store.save_pending_albums(self._groups)

    @staticmethod
    def _item_dedupe_key(item: Mapping[str, Any]) -> tuple[str, Any] | None:
        mid = item.get("message_id")
        if mid is not None:
            return ("msg", (str(item.get("chat_id")), str(mid)))
        uid = item.get("update_id")
        if isinstance(uid, int) and not isinstance(uid, bool):
            return ("upd", uid)
        return None

    def collect_pending(
        self, items: Sequence[InboxItem], now: float
    ) -> tuple[list[InboxItem], list[str]]:
        """Buffer album items and return `(items_to_queue, ready_group_keys)` without deleting.

        Call `commit_groups(ready_group_keys)` ONLY after `queue_items()` succeeds.
        """
        passthrough: list[InboxItem] = []
        changed = False
        with self._lock:
            for item in items:
                gid = item.get("media_group_id")
                if isinstance(gid, str) and gid:
                    entry = self._groups.get(gid)
                    if entry is None:
                        entry = {"items": [], "first_ts": now, "ts": now}
                        self._groups[gid] = entry
                    group_items: list[dict[str, Any]] = entry["items"]
                    new_key = self._item_dedupe_key(item)
                    if new_key is not None and any(
                        self._item_dedupe_key(existing) == new_key for existing in group_items
                    ):
                        continue
                    group_items.append(dict(item))
                    entry.setdefault("first_ts", entry.get("ts", now))
                    entry["ts"] = now
                    changed = True
                    if len(group_items) >= self._max_items:
                        self._seal_seq += 1
                        sealed_key = f"{gid}#sealed#{self._seal_seq}"
                        self._groups[sealed_key] = {
                            "items": group_items,
                            "first_ts": entry["first_ts"],
                            "ts": now,
                            "ready": True,
                        }
                        self._groups.pop(gid, None)
                else:
                    passthrough.append(item)

            if changed and self._store is not None:
                self._store.save_pending_albums(self._groups)

            ready: list[InboxItem] = []
            ready_keys: list[str] = []
            for key, entry in list(self._groups.items()):
                last_ts = float(entry.get("ts", now))
                first_ts = float(entry.get("first_ts", last_ts))
                if (
                    bool(entry.get("ready"))
                    or (now - last_ts) >= self._buffer_seconds
                    or (now - first_ts) >= self._max_wait_s
                ):
                    group_list = entry.get("items")
                    if isinstance(group_list, list) and group_list:
                        ready.append(self._combine(group_list))
                    ready_keys.append(key)
        return passthrough + ready, ready_keys

    def commit_groups(self, group_keys: Sequence[str]) -> None:
        """Remove flushed album groups after successful queueing."""
        if not group_keys:
            return
        with self._lock:
            changed = False
            for key in group_keys:
                if key in self._groups:
                    self._groups.pop(key, None)
                    changed = True
            if changed and self._store is not None:
                self._store.save_pending_albums(self._groups)

    def collect(self, items: Sequence[InboxItem], now: float) -> list[InboxItem]:
        """Buffer album items and release ready groups (single-step convenience wrapper)."""
        out, ready_keys = self.collect_pending(items, now)
        self.commit_groups(ready_keys)
        return out

    def flush_all(
        self, *, queue_fn: Callable[[list[InboxItem]], None] | None = None
    ) -> list[InboxItem]:
        """Emit all buffered albums; when `queue_fn` is given, clear state only on success."""
        with self._lock:
            keys = list(self._groups.keys())
            ready = [
                self._combine(self._groups[k]["items"])
                for k in keys
                if isinstance(self._groups[k].get("items"), list) and self._groups[k]["items"]
            ]
        if queue_fn is not None:
            if ready:
                queue_fn(ready)
            self.commit_groups(keys)
            return ready
        self.commit_groups(keys)
        return ready

    @staticmethod
    def _combine(group: list[dict[str, Any]]) -> InboxItem:
        base: InboxItem = dict(group[0])  # type: ignore[assignment]
        base["photos"] = [str(g["photo_file_id"]) for g in group if g.get("photo_file_id")]
        base["documents"] = [g["document"] for g in group if g.get("document")]
        base["videos"] = [g["video"] for g in group if g.get("video")]
        base["text"] = next((str(g["text"]) for g in group if g.get("text")), "")
        gid = base.get("media_group_id")
        if isinstance(gid, str) and gid and "idempotency_key" not in base:
            cid = base.get("chat_id")
            first_mid = base.get("message_id")
            first_uid = base.get("update_id")
            if first_mid is not None:
                base["idempotency_key"] = f"album:{cid}:{gid}:{first_mid}"
            elif isinstance(first_uid, int) and not isinstance(first_uid, bool):
                base["idempotency_key"] = f"album:{cid}:{gid}:upd:{first_uid}"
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
        self.albums = albums or AlbumCollector(
            config.timing.album_buffer_s,
            store=store,
            max_items=config.limits.album_max_items,
            max_wait_s=config.timing.album_max_wait_s,
        )
        self.language = language or LanguageService(store)
        self.metrics = metrics
        self.heartbeat = heartbeat
        self.updater = updater
        self._last_overflow_alert_ts = 0.0
        self._last_drop_alert_ts = 0.0
        self._drop_agg = RepeatedEventAggregator(window_s=60.0)
        self._voice_queue: queue.Queue[str | None] = queue.Queue()
        self._voice_thread: threading.Thread | None = None
        self._voice_lock = threading.Lock()
        self._known_asleep_keys: set[str] = set()
        self._known_asleep_lock = threading.Lock()

    def _emit_drop_summary(self, summary: Mapping[str, Any]) -> None:
        suppressed = int(summary.get("suppressed_count") or 0)
        reason = str(summary.get("reason") or "not_owner")
        from_id = summary.get("from_id")
        chat_id = summary.get("chat_id")
        update_id = summary.get("update_id")
        self.store.log_dropped(
            update_id=update_id,
            reason=reason,
            from_id=from_id,
            chat_id=chat_id,
            suppressed_count=suppressed,
        )
        log_event(
            _LOGGER,
            logging.INFO,
            "update_dropped_summary",
            update_id=update_id,
            reason=reason,
            from_id=from_id,
            chat_id=chat_id,
            suppressed_count=suppressed,
        )

    def flush_drop_summaries(self, *, now: float | None = None, force: bool = False) -> int:
        """Flush expired coalesced non-owner drop summaries (IDs-only)."""
        summaries = self._drop_agg.flush(now=now, force=force)
        for summary in summaries:
            self._emit_drop_summary(summary)
        return len(summaries)

    def _record_owner_interaction(self) -> None:
        if self.heartbeat is not None:
            self.heartbeat.record_owner_interaction()
        if self.updater is not None:
            self.updater.record_owner_interaction_confirmed()

    def settings_subset(
        self,
        *,
        chat_id: int | str | None = None,
        inbound_is_voice: bool = False,
    ) -> WorkerPrefs:
        """Return compact user preference flags (including resolved language) for workers."""
        settings = self.store.get_settings()
        subset: WorkerPrefs = {
            "length": str(settings.get("length") or "normal"),
            "voice_lock": bool(settings.get("voice_lock", True)) or is_voice_env_disabled(),
            "voice_reply_mode": resolve_voice_reply_mode(
                settings, chat_id, owner_id=self.config.owner_id
            ),
            "reply_with_voice": should_reply_with_voice(
                settings,
                chat_id,
                owner_id=self.config.owner_id,
                inbound_is_voice=inbound_is_voice,
            ),
            "status_verbosity": normalize_status_verbosity(
                settings.get("status_verbosity", "normal")
            ),
            "actions": bool(settings.get("actions", DEFAULT_ACTIONS)),
            "suggest": bool(settings.get("suggest", DEFAULT_SUGGEST)),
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
        valid_uid = uid if isinstance(uid, int) and not isinstance(uid, bool) else None
        if not self.firewall.is_owner(sid):
            # HARD INVARIANT: non-owners get ZERO API calls, ZERO queued items, IDs-only log.
            reason = "not_owner" if sid is not None else "unsupported"
            if self.metrics is not None:
                self.metrics.inc_labeled("dropped_reasons", reason)
            should_emit, summary = self._drop_agg.record(
                (reason, sid, drop_chat_id),
                fields={
                    "update_id": uid,
                    "reason": reason,
                    "from_id": sid,
                    "chat_id": drop_chat_id,
                },
            )
            if should_emit:
                try:
                    self.store.log_dropped(
                        update_id=uid,
                        reason=reason,
                        from_id=sid,
                        chat_id=drop_chat_id,
                    )
                except Exception:
                    self._drop_agg.clear((reason, sid, drop_chat_id))
                    raise
                log_event(
                    _LOGGER,
                    logging.INFO,
                    "update_dropped",
                    update_id=uid,
                    reason=reason,
                    from_id=sid,
                    chat_id=drop_chat_id,
                )
            elif summary is not None:
                self._emit_drop_summary(summary)
            return []

        if self.metrics is not None:
            self.metrics.inc("updates_received")

        msg_obj = update.get(kind) if isinstance(kind, str) else None
        msg_id = msg_obj.get("message_id") if isinstance(msg_obj, Mapping) else None
        with correlation_scope(drop_chat_id, msg_id):
            log_event(_LOGGER, logging.INFO, "update_received", update_id=uid, kind=kind)
            pre_asleep = self.thinking.is_known_asleep()
            out: list[InboxItem] = []
            if kind == "message":
                msg = update.get("message")
                out = (
                    self._handle_message(msg, update_id=valid_uid)
                    if isinstance(msg, Mapping)
                    else []
                )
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
                query_text = str(res.get("query") or "")
                if self.secret_guard.contains_secret(query_text):
                    log_event(
                        _LOGGER,
                        logging.WARNING,
                        "secret_blocked",
                        surface="chosen_inline_result",
                    )
                    self.commands.send_local(
                        self.config.owner_id,
                        t("secret.manual_delete", self.language.resolve()),
                    )
                    return []
                self.language.observe_owner_text(query_text)
                out = [
                    {
                        "type": "inline",
                        "inline_message_id": res.get("inline_message_id"),
                        "inline_kind": res.get("result_id"),
                        "inline_task": res.get("query"),
                        "chat_id": self.config.owner_id,
                        "message_id": None,
                        "text": query_text,
                    }
                ]
            elif kind == "message_reaction":
                # Reactions do NOT reset the 12h heartbeat inactivity clock.
                reaction = update.get("message_reaction")
                if isinstance(reaction, Mapping):
                    self._handle_reaction(reaction)
                return []
            elif kind == "stopped_message_generation":
                stopped = update.get("stopped_message_generation")
                if isinstance(stopped, Mapping):
                    chat = _as_map(stopped.get("chat"))
                    cid = chat.get("id")
                    ctype = chat.get("type")
                    if (
                        isinstance(cid, (int, str))
                        and not isinstance(cid, bool)
                        and ctype == "private"
                        and self.firewall.is_owner(cid)
                    ):
                        self._record_owner_interaction()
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
            if pre_asleep and out:
                with self._known_asleep_lock:
                    if len(self._known_asleep_keys) > 200:
                        self._known_asleep_keys.clear()
                    for item in out:
                        cid = item.get("chat_id")
                        mid = item.get("message_id")
                        if cid is not None and mid is not None:
                            self._known_asleep_keys.add(task_key(cid, mid))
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
        chat_id = chat.get("id", self.config.owner_id)
        ctype = chat.get("type")
        if ctype in ("group", "supergroup"):
            if not self.firewall.is_group_invoked(message):
                return []
            raw_mid = message.get("message_id")
            valid_mid = (
                raw_mid if isinstance(raw_mid, int) and not isinstance(raw_mid, bool) else None
            )
            self.store.allow_chat(
                chat_id,
                message_id=valid_mid,
                title=str(chat.get("title") or ""),
                refresh_expiry=False,
            )
        elif ctype == "private":
            if not self.firewall.is_owner(chat_id):
                return []
        else:
            return []
        self._record_owner_interaction()
        if self.secret_guard.scan_message(message):
            return self._redact_secret_message(message)
        body = str(message.get("text") or message.get("caption") or "")
        self.language.observe_owner_text(body)
        return [message_to_item(message, "edit")]

    def _ensure_voice_worker(self) -> None:
        with self._voice_lock:
            if self._voice_thread is not None and self._voice_thread.is_alive():
                return
            thread = threading.Thread(target=self._voice_worker_loop, name="tg-voice", daemon=True)
            self._voice_thread = thread
            thread.start()

    def stop_voice_worker(self, timeout: float = 5.0) -> None:
        """Stop the background async voice download worker gracefully."""
        with self._voice_lock:
            thread = self._voice_thread
        if thread is None or not thread.is_alive():
            return
        self._voice_queue.put(None)
        thread.join(timeout=timeout)

    def _voice_worker_loop(self) -> None:
        while True:
            job_key = self._voice_queue.get()
            if job_key is None:
                return
            try:
                self._process_voice_job(job_key)
            except Exception as exc:
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "voice_download_failed",
                    job_key=job_key,
                    error=str(exc)[:120],
                    exc_info=True,
                )

    def _attach_voice_meta(self, item: InboxItem, voice_kind: str, meta: VoiceMeta) -> None:
        if voice_kind == "voice":
            item["voice"] = meta
        elif voice_kind == "audio":
            item["audio"] = meta
        elif voice_kind == "video_note":
            item["video_note"] = meta
        item["voice_media"] = dict(meta)  # type: ignore[typeddict-item]

    def _notify_voice_error(
        self,
        chat_id: int | str,
        message_id: int | str | None,
        lang: str,
        err: str,
        *,
        forwarded: bool,
    ) -> None:
        raw_err = str(err or "error")
        explanation = explain_error(raw_err, lang, service="telegram")
        reason = bidi_ltr(html.escape((clean_error_detail(raw_err) or "error")[:80]))
        err_key = "voice.forwarded_unavailable" if forwarded else "voice.download_failed"
        self.commands.send_local(
            chat_id,
            t(err_key, lang, explanation=explanation, reason=reason),
            reply_to=message_id,
        )

    def _process_voice_job(self, job_key: str) -> None:
        job = self.store.list_pending_voices().get(job_key)
        if not isinstance(job, dict):
            return
        raw_item = job.get("item")
        raw_meta = job.get("voice_meta")
        voice_kind = str(job.get("voice_kind") or "voice")
        voice_forwarded = bool(job.get("voice_forwarded"))
        lang = str(job.get("lang") or self.language.resolve())
        combined_text = str(job.get("combined_text") or "")
        if not isinstance(raw_item, dict) or not isinstance(raw_meta, dict):
            self.store.remove_pending_voice(job_key)
            return

        item: InboxItem = dict(raw_item)  # type: ignore[assignment]
        chat_id = item.get("chat_id", self.config.owner_id)
        mid = item.get("message_id")
        downloaded = download_voice_media(
            self.config,
            self.store,
            self.transport,
            chat_id,
            mid,
            raw_meta,  # type: ignore[arg-type]
            forwarded=voice_forwarded,
        )
        self._attach_voice_meta(item, voice_kind, downloaded)
        if downloaded.get("download_error"):
            self._notify_voice_error(
                chat_id,
                mid,
                lang,
                str(downloaded["download_error"]),
                forwarded=voice_forwarded,
            )
            if not combined_text.strip():
                self.store.remove_pending_voice(job_key)
                return
        self.queue_items([item])
        self.store.remove_pending_voice(job_key)

    def recover_pending_voices(self) -> int:
        """Resume any durable pending async voice downloads after daemon restart."""
        pending = self.store.list_pending_voices()
        if not pending:
            return 0
        count = 0
        for job_key in sorted(pending.keys()):
            if self.config.sync_bg:
                self._process_voice_job(job_key)
            else:
                self._ensure_voice_worker()
                self._voice_queue.put(job_key)
            count += 1
        return count

    def _handle_message(
        self, message: Mapping[str, Any], *, update_id: int | None = None
    ) -> list[InboxItem]:
        chat = _as_map(message.get("chat"))
        chat_id = chat.get("id", self.config.owner_id)
        ctype = chat.get("type")
        raw_mid = message.get("message_id")
        valid_mid = raw_mid if isinstance(raw_mid, int) and not isinstance(raw_mid, bool) else None
        text = str(message.get("text") or "")
        caption = str(message.get("caption") or "")
        combined_text = text or caption

        # Explicit chat-type allowlist and invocation check BEFORE topic recording or side effects.
        if ctype in ("group", "supergroup"):
            if not self.firewall.is_group_invoked(message):
                return []
            self.store.allow_chat(
                chat_id,
                message_id=valid_mid,
                title=str(chat.get("title") or ""),
            )
        elif ctype == "private":
            if not self.firewall.is_owner(chat_id):
                return []
        else:
            return []

        # Record topic service messages only after private-owner or invoked-group verification.
        ft_created = message.get("forum_topic_created")
        ft_edited = message.get("forum_topic_edited")
        ft_closed = message.get("forum_topic_closed")
        ft_reopened = message.get("forum_topic_reopened")
        if (
            ft_created is not None
            or ft_edited is not None
            or ft_closed is not None
            or ft_reopened is not None
        ):
            raw_tid = message.get("message_thread_id")
            if isinstance(raw_tid, int) and not isinstance(raw_tid, bool) and raw_tid > 0:
                t_name = ""
                if isinstance(ft_created, Mapping):
                    t_name = str(ft_created.get("name") or "").strip()
                elif isinstance(ft_edited, Mapping):
                    t_name = str(ft_edited.get("name") or "").strip()
                t_status: str | None = None
                if ft_closed is not None:
                    t_status = "closed"
                elif ft_created is not None or ft_reopened is not None:
                    t_status = "open"
                self.store.record_topic(
                    raw_tid,
                    chat_id,
                    name=t_name,
                    source="service",
                    status=t_status,
                )
            else:
                self.store.append_jsonl_locked(
                    self.store.paths.topics,
                    [
                        {
                            "ts": time.time(),
                            "thread": raw_tid,
                            "chat_id": chat_id,
                        }
                    ],
                )
            return []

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

        # Central secret policy covers text, caption, reply, quote, forward, media, contact, poll.
        if self.secret_guard.scan_message(message):
            return self._redact_secret_message(message)

        # Auto language detection (no-op in manual mode, or for commands/short/code text).
        lang = self.language.observe_owner_text(combined_text)

        # Voice / audio / video_note handling (lock check + pre-checks + sync/async download)
        voice_kind, voice_meta, voice_forwarded = extract_voice_media(message)
        if voice_kind is not None and voice_meta is not None:
            if self.store.get_settings().get("voice_lock", True) or is_voice_env_disabled():
                voice_btns = (
                    [
                        [
                            {
                                "text": t("voice.btn.enable", lang),
                                "data": "voice:on",
                                "style": "success",
                            }
                        ]
                    ]
                    if chat.get("type") == "private" and not is_voice_env_disabled()
                    else None
                )
                self.commands.send_local(
                    chat_id,
                    t("voice.locked", lang),
                    reply_to=message.get("message_id"),
                    buttons=voice_btns,
                )
                return []
            item = message_to_item(message)
            mid = message.get("message_id")
            if update_id is not None:
                item["update_id"] = update_id
                item["idempotency_key"] = f"upd:{update_id}"
            elif mid is not None:
                item["idempotency_key"] = f"msg:{chat_id}:{mid}"

            pre_err = precheck_voice_media(self.config, voice_meta)
            if pre_err is not None:
                failed_meta: VoiceMeta = dict(voice_meta)  # type: ignore[assignment]
                failed_meta["download_error"] = pre_err
                self._attach_voice_meta(item, voice_kind, failed_meta)
                self._notify_voice_error(chat_id, mid, lang, pre_err, forwarded=voice_forwarded)
                if not combined_text.strip():
                    return []
                return [item]

            if not self.config.sync_bg:
                job_key = (
                    item.get("idempotency_key") or f"voice:{chat_id}:{int(time.time() * 1000)}"
                )
                job = {
                    "item": dict(item),
                    "voice_kind": voice_kind,
                    "voice_meta": dict(voice_meta),
                    "voice_forwarded": voice_forwarded,
                    "lang": lang,
                    "combined_text": combined_text,
                }
                if self.store.record_pending_voice(str(job_key), job):
                    log_event(
                        _LOGGER,
                        logging.INFO,
                        "voice_download_queued",
                        job_key=str(job_key),
                        kind=voice_kind,
                        forwarded=voice_forwarded,
                    )
                    self._ensure_voice_worker()
                    self._voice_queue.put(str(job_key))
                return []

            downloaded = download_voice_media(
                self.config,
                self.store,
                self.transport,
                chat_id,
                mid,
                voice_meta,
                forwarded=voice_forwarded,
            )
            self._attach_voice_meta(item, voice_kind, downloaded)
            if downloaded.get("download_error"):
                self._notify_voice_error(
                    chat_id,
                    mid,
                    lang,
                    str(downloaded["download_error"]),
                    forwarded=voice_forwarded,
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
            mode_name = str(pending_mode.get("mode") or "")
            if mode_name == "rem_edit":
                prompt_id = pending_mode.get("prompt_id")
                if isinstance(prompt_id, int):
                    self.transport.call(
                        "editMessageReplyMarkup",
                        {
                            "chat_id": chat_id,
                            "message_id": prompt_id,
                            "reply_markup": build_keyboard([]),
                        },
                        no_log=True,
                    )
                self.commands.reminder_cmds.apply_edit_text(
                    chat_id, str(pending_mode.get("rid") or ""), text, lang
                )
                return []
            if mode_name == "prompt_edit":
                prompt_id = pending_mode.get("prompt_id")
                if isinstance(prompt_id, int):
                    self.transport.call(
                        "editMessageReplyMarkup",
                        {
                            "chat_id": chat_id,
                            "message_id": prompt_id,
                            "reply_markup": build_keyboard([]),
                        },
                        no_log=True,
                    )
                self.commands.history_cmds.apply_prompt_edit(
                    chat_id, int(pending_mode.get("prompt_idx", -1)), text, lang
                )
                return []
            if mode_name == "backup_custom_hours":
                prompt_id = pending_mode.get("prompt_id")
                if isinstance(prompt_id, int):
                    self.transport.call(
                        "editMessageReplyMarkup",
                        {
                            "chat_id": chat_id,
                            "message_id": prompt_id,
                            "reply_markup": build_keyboard([]),
                        },
                        no_log=True,
                    )
                self.commands.backup_cmds.apply_custom_hours_input(chat_id, text, lang)
                return []
            mode_label = (
                t(f"mode.{mode_name}", lang)
                if mode_name in ("image", "video", "code", "search", "summary")
                else mode_name
            )
            prompt_id = pending_mode.get("prompt_id")
            if isinstance(prompt_id, int):
                self.transport.call(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": prompt_id,
                        "text": t("mode.received_labeled", lang, label=mode_label),
                        "parse_mode": "HTML",
                        "reply_markup": build_keyboard([]),
                    },
                    no_log=True,
                )
            item = message_to_item(message)
            item["mode"] = mode_name
            if mode_name == "image":
                img_opts: dict[str, Any] = {}
                if pending_mode.get("image_style"):
                    img_opts["style"] = str(pending_mode["image_style"])
                if pending_mode.get("image_size"):
                    img_opts["size"] = str(pending_mode["image_size"])
                if img_opts:
                    item["mode_options"] = img_opts
            elif mode_name == "search":
                item["mode_options"] = {"format": "source_cards", "require_sources": True}
            elif mode_name == "code":
                item["mode_options"] = {"pin_code_file": True}
            elif mode_name == "summary":
                item["mode_options"] = {"target": "text"}
            return [item]

        # Private owner backup zip restore (runs before document quick-menu)
        if (
            message.get("document")
            and not message.get("media_group_id")
            and not message.get("photo")
            and chat.get("type") == "private"
            and is_backup_enabled(self.store.get_settings())
        ):
            raw_doc = message.get("document")
            if isinstance(raw_doc, Mapping) and self.commands.backup.stage_restore_document(
                chat_id,
                message.get("message_id"),
                raw_doc,
                caption,
                lang,
            ):
                return []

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
                        [
                            {"text": t("photo.menu.send", lang), "data": f"img:send:{mid}"},
                            {"text": t("photo.menu.cancel", lang), "data": f"img:no:{mid}"},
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

        # Document without caption (single doc, not part of an album) -> quick menu
        if (
            message.get("document")
            and not caption
            and not message.get("media_group_id")
            and not message.get("photo")
            and chat.get("type") == "private"
        ):
            mid = message.get("message_id")
            doc = message.get("document")
            if isinstance(mid, int) and isinstance(doc, Mapping):
                doc_name = str(doc.get("file_name") or "file").strip()[:80]
                if not self.secret_guard.contains_secret(doc_name):
                    safe_name = html.escape(doc_name)
                    if lang == "fa":
                        safe_name = bidi_ltr(safe_name)
                    menu_res = self.commands.send_local(
                        chat_id,
                        t("doc.menu.prompt", lang, name=safe_name),
                        reply_to=mid,
                        buttons=[
                            [
                                {"text": t("qm.btn.sum", lang), "data": f"qm:sum:{mid}"},
                                {"text": t("qm.btn.ext", lang), "data": f"qm:ext:{mid}"},
                            ],
                            [
                                {"text": t("qm.btn.tr", lang), "data": f"qm:tr:{mid}"},
                                {"text": t("qm.btn.save", lang), "data": f"qm:save:{mid}"},
                            ],
                            [
                                {"text": t("qm.btn.send", lang), "data": f"qm:send:{mid}"},
                                {"text": t("qm.btn.no", lang), "data": f"qm:no:{mid}"},
                            ],
                        ],
                    )
                    menu_res_obj = menu_res.get("result")
                    menu_msg_id = (
                        menu_res_obj.get("message_id") if isinstance(menu_res_obj, dict) else None
                    )
                    now_qm = time.time()
                    reply_ttl = self.config.timing.photo_menu_reply_ttl_s
                    doc_meta: dict[str, Any] = {
                        "file_id": doc.get("file_id"),
                        "file_name": doc.get("file_name"),
                        "mime_type": doc.get("mime_type"),
                    }
                    rec: dict[str, Any] = {
                        "kind": "doc",
                        "document": doc_meta,
                        "menu_msg_id": menu_msg_id,
                        "chat_id": chat_id,
                        "ts": now_qm,
                    }
                    if is_forwarded_message(message):
                        fwd_label = self._format_fwd_label(message)
                        if fwd_label and not self.secret_guard.contains_secret(fwd_label):
                            rec["forwarded_from"] = fwd_label[:200]
                    self.store.update_dict(
                        self.store.paths.quick_menu,
                        lambda cur: {
                            **{
                                k: v
                                for k, v in cur.items()
                                if isinstance(v, Mapping)
                                and now_qm - float(v.get("ts", 0)) < reply_ttl
                            },
                            str(mid): rec,
                        },
                    )
                    return []

        # Standalone forwarded message (private, non-voice/photo/doc/video/album) -> quick menu
        if (
            is_forwarded_message(message)
            and chat.get("type") == "private"
            and not message.get("media_group_id")
            and not message.get("photo")
            and not message.get("document")
            and not message.get("video")
            and bool(combined_text.strip())
        ):
            mid = message.get("message_id")
            origin_label = self._format_fwd_label(message)
            if (
                isinstance(mid, int)
                and not self.secret_guard.contains_secret(combined_text)
                and not self.secret_guard.contains_secret(origin_label)
            ):
                if origin_label:
                    safe_origin = html.escape(origin_label[:80])
                    if lang == "fa":
                        safe_origin = bidi_ltr(safe_origin)
                    prompt_text = t("fwd.menu.prompt", lang, origin=safe_origin)
                else:
                    prompt_text = t("fwd.menu.prompt_plain", lang)
                menu_res = self.commands.send_local(
                    chat_id,
                    prompt_text,
                    reply_to=mid,
                    buttons=[
                        [
                            {"text": t("qm.btn.sum", lang), "data": f"qm:sum:{mid}"},
                            {"text": t("qm.btn.ext", lang), "data": f"qm:ext:{mid}"},
                        ],
                        [
                            {"text": t("qm.btn.tr", lang), "data": f"qm:tr:{mid}"},
                            {"text": t("qm.btn.save", lang), "data": f"qm:save:{mid}"},
                        ],
                        [
                            {"text": t("qm.btn.send", lang), "data": f"qm:send:{mid}"},
                            {"text": t("qm.btn.no", lang), "data": f"qm:no:{mid}"},
                        ],
                    ],
                )
                menu_res_obj = menu_res.get("result")
                menu_msg_id = (
                    menu_res_obj.get("message_id") if isinstance(menu_res_obj, dict) else None
                )
                now_qm = time.time()
                reply_ttl = self.config.timing.photo_menu_reply_ttl_s
                fwd_rec: dict[str, Any] = {
                    "kind": "fwd",
                    "text": combined_text[:4000],
                    "forwarded_from": origin_label[:200],
                    "menu_msg_id": menu_msg_id,
                    "chat_id": chat_id,
                    "ts": now_qm,
                }
                self.store.update_dict(
                    self.store.paths.quick_menu,
                    lambda cur: {
                        **{
                            k: v
                            for k, v in cur.items()
                            if isinstance(v, Mapping) and now_qm - float(v.get("ts", 0)) < reply_ttl
                        },
                        str(mid): fwd_rec,
                    },
                )
                return []

        # Text replying to a captionless photo (10m) or sent shortly after it (2m) attaches.
        reply_to = message.get("reply_to_message")
        if text and chat.get("type") == "private":
            reply_mid = reply_to.get("message_id") if isinstance(reply_to, Mapping) else None
            reply_mid_int = reply_mid if isinstance(reply_mid, int) else None
            attached = self._pop_recent_photo(chat_id, reply_to_message_id=reply_mid_int)
            if attached is not None:
                menu_msg_id = attached.get("menu_msg_id")
                if isinstance(menu_msg_id, int):
                    self.transport.call(
                        "editMessageText",
                        {
                            "chat_id": chat_id,
                            "message_id": menu_msg_id,
                            "text": t("photo.attached_note", lang),
                            "parse_mode": "HTML",
                            "reply_markup": build_keyboard([]),
                        },
                        no_log=True,
                    )
                item = message_to_item(message)
                item["photo_file_id"] = attached.get("file_id")
                item["photo_attached"] = True
                return [item]
            attached_qm = self._pop_recent_quick_menu(chat_id, reply_to_message_id=reply_mid_int)
            if attached_qm is not None:
                menu_msg_id = attached_qm.get("menu_msg_id")
                if isinstance(menu_msg_id, int):
                    self.transport.call(
                        "editMessageText",
                        {
                            "chat_id": chat_id,
                            "message_id": menu_msg_id,
                            "text": t("qm.attached_note", lang),
                            "parse_mode": "HTML",
                            "reply_markup": build_keyboard([]),
                        },
                        no_log=True,
                    )
                item = message_to_item(message)
                item["quick_menu_attached"] = True
                if attached_qm.get("kind") == "doc" and isinstance(
                    attached_qm.get("document"), Mapping
                ):
                    item["reply_document"] = dict(attached_qm["document"])  # type: ignore[typeddict-item]
                elif attached_qm.get("kind") == "fwd":
                    fwd_text = str(attached_qm.get("text") or "")[:4000]
                    if fwd_text:
                        item["attached_forward_text"] = fwd_text
                if attached_qm.get("forwarded_from"):
                    item["forwarded_from"] = str(attached_qm["forwarded_from"])[:200]
                return [item]

        # Reply with just a time expression -> quick reminder
        if isinstance(reply_to, Mapping) and text:
            zone, tz_name, tz_err = resolve_owner_timezone(
                self.store.get_settings(), self.config.timezone
            )
            if not (tz_err is not None and tz_name == "UNSET"):
                now_ts = time.time()
                ts, rest = parse_when(text, tz=tz_name, allow_bare_hour=False, now_ts=now_ts)
                if ts is not None and not rest:
                    fallback_rem = t("reminder.default_text", lang)
                    rem_text = str(reply_to.get("text") or reply_to.get("caption") or fallback_rem)[
                        :200
                    ]
                    self.reminders.add(ts, rem_text, reply_to.get("message_id"), created_tz=tz_name)
                    when = format_reminder_when(ts, now_ts, zone, lang)
                    self.commands.send_local(
                        chat_id,
                        t(
                            "reminder.registered_full",
                            lang,
                            when=when,
                            text=html.escape(rem_text[:120]),
                        ),
                        reply_to=message.get("message_id"),
                    )
                    return []

        # Natural-language backup schedule intent (private owner plain text only -> confirm button)
        if (
            text
            and chat.get("type") == "private"
            and not message.get("photo")
            and not message.get("document")
            and not message.get("video")
            and not message.get("reply_to_message")
            and is_backup_enabled(self.store.get_settings())
        ):
            parsed_bkp = parse_backup_schedule_intent(text)
            if parsed_bkp is not None:
                self.commands.backup_cmds.propose_nl_schedule(
                    chat_id,
                    parsed_bkp,
                    lang,
                    reply_to=message.get("message_id"),
                )
                return []

        return [message_to_item(message)]

    @staticmethod
    def _format_fwd_label(message: Mapping[str, Any]) -> str:
        origin_obj = message.get("forward_origin")
        if isinstance(origin_obj, Mapping):
            sender_user = origin_obj.get("sender_user")
            if isinstance(sender_user, Mapping):
                name = str(
                    sender_user.get("first_name") or sender_user.get("username") or ""
                ).strip()
                if name:
                    return name[:200]
            chat_obj = origin_obj.get("chat") or origin_obj.get("sender_chat")
            if isinstance(chat_obj, Mapping):
                title = str(chat_obj.get("title") or chat_obj.get("username") or "").strip()
                if title:
                    return title[:200]
            hidden = str(origin_obj.get("sender_user_name") or "").strip()
            if hidden:
                return hidden[:200]
        return format_forward_origin(message)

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

    def _pop_recent_photo(
        self, chat_id: int | str, *, reply_to_message_id: int | None = None
    ) -> dict[str, Any] | None:
        return self._pop_recent_menu_entry(
            self.store.paths.photo_menu,
            chat_id,
            reply_to_message_id=reply_to_message_id,
        )

    def _pop_recent_quick_menu(
        self, chat_id: int | str, *, reply_to_message_id: int | None = None
    ) -> dict[str, Any] | None:
        return self._pop_recent_menu_entry(
            self.store.paths.quick_menu,
            chat_id,
            reply_to_message_id=reply_to_message_id,
        )

    def _pop_recent_menu_entry(
        self, path: Any, chat_id: int | str, *, reply_to_message_id: int | None = None
    ) -> dict[str, Any] | None:
        now = time.time()
        implicit_ttl = self.config.timing.photo_menu_ttl_s
        reply_ttl = self.config.timing.photo_menu_reply_ttl_s
        popped: list[dict[str, Any] | None] = [None]

        def _extract(cur: dict[str, Any]) -> dict[str, Any]:
            if reply_to_message_id is not None:
                for k, v in cur.items():
                    if not isinstance(v, Mapping):
                        continue
                    if str(v.get("chat_id", self.config.owner_id)) != str(chat_id):
                        continue
                    ts = float(v.get("ts", 0))
                    if now - ts >= reply_ttl:
                        continue
                    if k == str(reply_to_message_id) or v.get("menu_msg_id") == reply_to_message_id:
                        popped[0] = dict(v)
                        return {rk: rv for rk, rv in cur.items() if rk != k}
                return cur

            best_key: str | None = None
            best_ts = 0.0
            for k, v in cur.items():
                if not isinstance(v, Mapping):
                    continue
                ts = float(v.get("ts", 0))
                if (
                    now - ts < implicit_ttl
                    and str(v.get("chat_id", self.config.owner_id)) == str(chat_id)
                    and ts >= best_ts
                ):
                    best_ts = ts
                    best_key = k
            if best_key is None:
                return cur
            popped[0] = dict(cur[best_key])
            return {k: v for k, v in cur.items() if k != best_key}

        self.store.update_dict(path, _extract)
        return popped[0]

    def _handle_inline_query(self, query_obj: Mapping[str, Any]) -> None:
        query = str(query_obj.get("query") or "")
        if self.secret_guard.contains_secret(query):
            log_event(_LOGGER, logging.WARNING, "secret_blocked", surface="inline_query")
            self.transport.call(
                "answerInlineQuery",
                {
                    "inline_query_id": query_obj.get("id"),
                    "results": [],
                    "cache_time": 0,
                    "is_personal": True,
                },
            )
            return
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
                "input_message_content": {
                    "message_text": t("inline.placeholder", lang, mode=title)
                },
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
        ctype = chat.get("type")
        if ctype == "private":
            if not self.firewall.is_owner(chat_id):
                return
        elif ctype in ("group", "supergroup"):
            # Reactions NEVER refresh group allowance expiry.
            if (
                not isinstance(chat_id, (int, str))
                or isinstance(chat_id, bool)
                or not self.store.is_chat_allowed(chat_id)
            ):
                return
        else:
            return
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
        for item in items:
            raw_tid = item.get("message_thread_id")
            if (
                str(item.get("chat_id")) == str(self.config.owner_id)
                and isinstance(raw_tid, int)
                and not isinstance(raw_tid, bool)
                and raw_tid > 0
                and "topic_project" not in item
            ):
                proj_ctx = self.commands.topic_projects.worker_context_payload(
                    self.config.owner_id, raw_tid
                )
                if proj_ctx is not None:
                    item["topic_project"] = proj_ctx
            cleaned = self.secret_guard.sanitize_inbox_item(item)
            raw_item: dict[str, Any] = item  # type: ignore[assignment]
            raw_item.clear()
            raw_item.update(cleaned)
        tagged = self.mark_concurrent(items)
        probe_action = self.heartbeat.pending_probe_action() if self.heartbeat is not None else None
        now = time.time()
        pres = self.thinking.presence.snapshot(now)
        for item in tagged:
            inbound_voice = any(
                item.get(k) for k in ("voice", "audio", "video_note", "voice_media")
            ) or bool(item.get("transcript_action"))
            item["prefs"] = self.settings_subset(
                chat_id=item.get("chat_id"),
                inbound_is_voice=inbound_voice,
            )
            if probe_action is not None:
                item["probe_action"] = probe_action
            if not pres.muse_verified_online:
                item.setdefault("queued_while_asleep", True)
            item.setdefault("queued_at", now)
            cid = item.get("chat_id")
            mid = item.get("message_id")
            uid = item.get("update_id")
            item.setdefault("correlation_id", correlation_id(cid, mid))
            if "idempotency_key" not in item:
                if uid is not None:
                    item["idempotency_key"] = f"upd:{uid}"
                elif mid is not None:
                    item["idempotency_key"] = f"msg:{cid}:{mid}"

        # 1. QUEUE FIRST under inbox.lock so the hook wakes a worker in < 0.3 s.
        append_res = self.store.append_inbox_detailed(tagged)
        accepted = append_res.written + append_res.spilled
        if self.metrics is not None and accepted:
            self.metrics.inc("queued_items", accepted)
            if append_res.spilled:
                self.metrics.inc("inbox_overflow_spilled", append_res.spilled)
        log_event(
            _LOGGER,
            logging.INFO,
            "queued",
            count=len(tagged),
            accepted=accepted,
            spilled=append_res.spilled,
            dropped=append_res.dropped,
            deduped=append_res.deduped,
        )
        ui_lang = self.language.resolve()
        if append_res.spilled > 0 and (now - self._last_overflow_alert_ts) >= 60.0:
            self._last_overflow_alert_ts = now
            self.commands.send_local(
                self.config.owner_id,
                t(
                    "inbox.overflow_alert",
                    ui_lang,
                    count=append_res.spilled,
                    total=append_res.overflow_total,
                ),
            )
        if append_res.dropped > 0 and (now - self._last_drop_alert_ts) >= 60.0:
            self._last_drop_alert_ts = now
            backlog_cap = (
                self.config.limits.inbox_max_items + self.config.limits.inbox_overflow_max_items
            )
            self.commands.send_local(
                self.config.owner_id,
                t(
                    "inbox.overflow_dropped_alert",
                    ui_lang,
                    dropped=append_res.dropped,
                    cap=backlog_cap,
                ),
            )
        if accepted == 0:
            return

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
        raw_thread = item.get("message_thread_id")
        thread_id = int(raw_thread) if isinstance(raw_thread, int) else None
        notes: list[str] = []
        mode_val = str(item.get("mode") or "")
        if mode_val in ("image", "video", "code", "search", "summary"):
            notes.append(t(f"mode.{mode_val}", ui_lang))
        if item.get("photo_attached"):
            notes.append(t("photo.attached_note", ui_lang))
        if item.get("quick_menu_attached"):
            notes.append(t("qm.attached_note", ui_lang))
        tk = task_key(cid, mid)
        with self._known_asleep_lock:
            was_known_asleep = tk in self._known_asleep_keys
            self._known_asleep_keys.discard(tk)
        is_asleep_now = bool(item.get("queued_while_asleep")) and (
            was_known_asleep or self.thinking.is_known_asleep()
        )
        self.thinking.start(
            cid,
            mid,
            self.commands.send_local,
            lang=ui_lang,
            thread_id=thread_id,
            concurrent=bool(item.get("concurrent")),
            asleep_queued=is_asleep_now,
            context_note=" · ".join(notes),
        )
        if not self.thinking.has_visible_indicator(cid, mid):
            verbosity = normalize_status_verbosity(
                self.store.get_settings().get("status_verbosity", "normal")
            )
            if verbosity == "quiet":
                self.transport.call(
                    "setMessageReaction",
                    {
                        "chat_id": cid,
                        "message_id": mid,
                        "reaction": [{"type": "emoji", "emoji": "👀"}],
                    },
                )
                if (
                    is_asleep_now
                    and str(cid) == str(self.config.owner_id)
                    and self.store.claim_asleep_ack(self.config.timing.asleep_ack_cooldown_s)
                ):
                    self.commands.send_local(
                        cid,
                        t("queue.asleep_ack", ui_lang),
                        silent=True,
                        buttons=[[{"text": t("queue.btn.view", ui_lang), "data": "cmd:queue"}]],
                    )
            if self.approvals.get_pending_for(cid, mid) is None:
                self.transport.call("sendChatAction", {"chat_id": cid, "action": "typing"})
