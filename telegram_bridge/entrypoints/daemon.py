"""Always-on Telegram listener daemon (sole getUpdates consumer)."""

from __future__ import annotations

import logging
import os
import re
import signal
import socket
import sys
import threading
import time
import traceback
from collections.abc import Callable, Sequence
from contextlib import suppress
from typing import Any

from telegram_bridge.config import (
    ALLOWED_UPDATES,
    BridgeConfig,
    resolve_max_dispatch_attempts,
)
from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.callbacks import CallbackHandler
from telegram_bridge.domain.commands import CommandHandler
from telegram_bridge.domain.commands_update import (
    format_update_available_text,
    format_update_outcome,
)
from telegram_bridge.domain.heartbeat import HeartbeatService
from telegram_bridge.domain.language import LanguageService
from telegram_bridge.domain.presence import PresenceService
from telegram_bridge.domain.reminders import ReminderService
from telegram_bridge.domain.router import AlbumCollector, UpdateRouter
from telegram_bridge.domain.security import OwnerFirewall, SecretGuard
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.domain.updater import (
    ReleaseProvider,
    UpdateApplyResult,
    UpdateCheckResult,
    UpdateRuntimeOps,
    UpdateService,
)
from telegram_bridge.entrypoints.gateway import TelegramGateway
from telegram_bridge.errors import ErrorClass, classify_exception
from telegram_bridge.logging_utils import (
    PollSuppressionTracker,
    configure_logging,
    get_logger,
    log_event,
    scrub_secrets,
)
from telegram_bridge.models import InboxItem
from telegram_bridge.presentation.i18n import bidi_ltr, t
from telegram_bridge.presentation.keyboards import build_keyboard, build_update_buttons
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.client import TelegramClient
from telegram_bridge.transport.protocol import TelegramTransport

_LOGGER = get_logger("telegram_bridge.daemon")
_SENSITIVE_WORK_RE = re.compile(
    r"\b(pay|payment|purchase|buy|transfer|wire|delete|remove|drop|rm|wipe|"
    r"email|mail|send|login|sign\s*in|password|secret|token|credential|"
    r"api[_\s-]?key|deploy|publish|revoke|refund)\b"
    r"|پرداخت|خرید|حذف|پاک|ایمیل|ارسال\s*پیام|ورود|رمز|انتقال|دیپلوی|لغو",
    re.I,
)


def sd_notify(msg: str) -> None:
    """Send a systemd readiness or watchdog notification when NOTIFY_SOCKET is set."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr or not hasattr(socket, "AF_UNIX"):
        return
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        try:
            target = "\0" + addr[1:] if addr.startswith("@") else addr
            sock.connect(target)
            sock.sendall(msg.encode("utf-8"))
        finally:
            sock.close()
    except OSError:
        pass


class ListenerDaemon:
    """Sole getUpdates consumer orchestrating firewall, commands, health, and thinking loops."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore | None = None,
        transport: TelegramTransport | None = None,
        *,
        sleep_fn: Any = time.sleep,
        mono_fn: Callable[[], float] = time.monotonic,
        exit_fn: Callable[[int], None] = os._exit,
        release_provider: ReleaseProvider | None = None,
        update_runtime_ops: UpdateRuntimeOps | None = None,
    ) -> None:
        self.config = config
        self.store = store or StateStore(config)
        self.metrics = MetricsStore(self.store)
        self.transport: TelegramTransport = transport or TelegramClient(
            config, self.store, metrics=self.metrics
        )
        self._sleep = sleep_fn
        self._mono = mono_fn
        self._exit_fn = exit_fn
        self.start_ts = time.time()
        self._last_error = ""
        self._last_error_class = ""
        self._consecutive_poll_timeouts = 0
        self._poll_loop_mono = float(self._mono())
        self._poll_in_flight = False
        self._watchdog_last_probe_mono = float(self._mono())
        self._watchdog_strikes = 0
        self._stop_event = threading.Event()
        self._last_rotate_ts = 0.0
        self._last_typing_by_chat: dict[str, float] = {}
        self._poll_tracker = PollSuppressionTracker()

        self.firewall = OwnerFirewall(config)
        self.secret_guard = SecretGuard()
        self.language = LanguageService(self.store)
        self.reminders = ReminderService(config, self.store)
        self.approvals = ApprovalService(config, self.store)
        self.presence = PresenceService(config, self.store)
        self.heartbeat = HeartbeatService(
            config,
            self.store,
            reminders=self.reminders,
            approvals=self.approvals,
            metrics=self.metrics,
        )
        self.thinking = ThinkingManager(
            config,
            self.store,
            self.transport,
            approvals=self.approvals,
            presence=self.presence,
        )
        self.gateway = TelegramGateway(
            config,
            self.store,
            self.transport,
            thinking=self.thinking,
            approvals=self.approvals,
            reminders=self.reminders,
            language=self.language,
            metrics=self.metrics,
        )
        self.updater = UpdateService(
            config,
            self.store,
            self.transport,
            provider=release_provider,
            runtime_ops=update_runtime_ops,
            metrics=self.metrics,
        )
        self.commands = CommandHandler(
            config,
            self.store,
            self.transport,
            self.reminders,
            self.approvals,
            self.thinking,
            self.language,
            start_ts=self.start_ts,
            last_error_getter=lambda: self._last_error,
            send_media_fn=self.gateway.send_media,
            metrics=self.metrics,
            heartbeat=self.heartbeat,
            presence=self.presence,
            updater=self.updater,
        )
        self.callbacks = CallbackHandler(
            config,
            self.store,
            self.transport,
            self.commands,
            self.reminders,
            self.approvals,
            self.language,
        )
        self.albums = AlbumCollector(config.timing.album_buffer_s, store=self.store)
        self.router = UpdateRouter(
            config,
            self.store,
            self.transport,
            self.firewall,
            self.secret_guard,
            self.reminders,
            self.approvals,
            self.thinking,
            self.commands,
            self.callbacks,
            self.albums,
            self.language,
            metrics=self.metrics,
            heartbeat=self.heartbeat,
            updater=self.updater,
        )

    def _maybe_auto_update(self, now_ts: float) -> None:
        def _notify(check_res: UpdateCheckResult, apply_res: UpdateApplyResult | None) -> None:
            lang = self.language.resolve()
            if apply_res is not None:
                self.commands.send_local(
                    self.config.owner_id,
                    format_update_outcome(apply_res, lang, auto=True),
                )
            else:
                self.commands.send_local(
                    self.config.owner_id,
                    format_update_available_text(check_res, lang, auto_notify=True),
                    buttons=build_update_buttons(check_res.latest_tag, lang, confirm_step=True),
                )

        try:
            self.updater.maybe_auto_check_on_wake(now=now_ts, notify_fn=_notify)
        except Exception as exc:
            log_event(
                _LOGGER,
                logging.WARNING,
                "update_check_failed",
                source="auto_wake",
                error=scrub_secrets(str(exc))[:200],
            )

    @property
    def last_error(self) -> str:
        return self._last_error

    def set_last_error(self, message: str, *, error_class: str = "") -> None:
        self._last_error = scrub_secrets(message)[:200]
        if error_class:
            self._last_error_class = error_class

    def _has_sensitive_unfinished_work(
        self, pending_keys: Sequence[str], current_ts: float
    ) -> bool:
        """Return True if any interrupted pending task involves approvals or sensitive actions."""
        if self.approvals.has_pending_unexpired(current_ts):
            return True
        pending_set = set(pending_keys)
        approvals = self.store.read_dict(self.store.paths.approvals)
        for rec in approvals.values():
            if not isinstance(rec, dict):
                continue
            key = f"{rec.get('chat_id')}:{rec.get('reply_to')}"
            if key in pending_set:
                return True
        for path in (self.store.paths.inbox_archive, self.store.paths.history):
            for row in self.store.read_jsonl(path, limit=50):
                cid = row.get("chat_id")
                mid = row.get("message_id")
                if f"{cid}:{mid}" not in pending_set:
                    continue
                if row.get("type") == "approval":
                    return True
                bdata = str(row.get("button_data") or "")
                if bdata.startswith(("appr:", "cred_done:")):
                    return True
                text = str(row.get("text") or "")
                if text and _SENSITIVE_WORK_RE.search(text):
                    return True
        return False

    def wake_check(self, now: float | None = None) -> bool:
        """Detect VM sleep/wake via loop.heartbeat mtime (NOT listener.heartbeat).

        Silent wake by default: returns True ONLY if opt-in `wake_notice` is True and
        no inbox/resume items are pending. Never auto-resumes during dormancy or for
        sensitive unfinished work without fresh owner confirmation.
        """
        current_ts = now if now is not None else time.time()
        gap = self.store.file_age(self.store.paths.loop_heartbeat, current_ts)
        if gap is None or gap <= self.config.timing.wake_sleep_gap_s:
            return False

        inbox_rows = self.store.read_jsonl(self.store.paths.inbox)
        inbox_depth = len(inbox_rows)
        if inbox_depth > 0:
            self.heartbeat.record_sleep_gap(
                gap, current_ts, reason="vm_wake_inbox", inbox_depth=inbox_depth
            )
            return False

        pending = self.store.read_pending()
        sleep_start = current_ts - gap
        interrupted_keys = [
            key
            for key, start_ts in pending.items()
            if 0 <= (sleep_start - start_ts) < self.config.timing.wake_resume_window_s
        ]
        if interrupted_keys:
            if self.heartbeat.is_dormant(current_ts):
                log_event(
                    _LOGGER,
                    logging.INFO,
                    "wake_resume_skipped",
                    reason="dormant",
                    count=len(interrupted_keys),
                )
                self.heartbeat.record_sleep_gap(
                    gap, current_ts, reason="vm_wake_dormant_no_resume", inbox_depth=0
                )
                return False
            if self._has_sensitive_unfinished_work(interrupted_keys, current_ts):
                log_event(
                    _LOGGER,
                    logging.INFO,
                    "wake_resume_skipped",
                    reason="sensitive_work",
                    count=len(interrupted_keys),
                )
                self.heartbeat.record_sleep_gap(
                    gap, current_ts, reason="vm_wake_sensitive_no_resume", inbox_depth=0
                )
                return False

            self.heartbeat.record_sleep_gap(gap, current_ts, reason="vm_wake_resume", inbox_depth=1)
            resume_item: dict[str, Any] = {
                "type": "resume",
                "chat_id": self.config.owner_id,
                "message_id": None,
                "text": "continue unfinished task",
                "queued_at": current_ts,
                "require_confirmation_for_sensitive": True,
            }
            self.store.append_inbox_locked([resume_item])
            return False

        self.heartbeat.record_sleep_gap(gap, current_ts, reason="vm_wake", inbox_depth=0)
        if not self.heartbeat.is_dormant(current_ts):
            self._maybe_auto_update(current_ts)
        # Never announce "I'm awake" from the listener alone — VM wake does not prove Muse is awake.
        return False

    def _check_poll_watchdog(self, now_utc: float) -> None:
        now_mono = float(self._mono())
        if (
            now_mono - self._watchdog_last_probe_mono
        ) < self.config.timing.watchdog_probe_interval_s:
            return
        self._watchdog_last_probe_mono = now_mono
        stalled_s = now_mono - self._poll_loop_mono
        if stalled_s <= self.config.timing.poll_wedge_threshold_s:
            self._watchdog_strikes = 0
            return
        self._watchdog_strikes += 1
        if self._watchdog_strikes < self.config.timing.watchdog_max_strikes:
            return

        stack_parts: list[str] = []
        frames = sys._current_frames()
        for tid, frame in frames.items():
            stack_parts.append(f"thread={tid}: " + " | ".join(traceback.format_stack(frame)[-4:]))
        scrubbed_stacks = scrub_secrets(" ; ".join(stack_parts))[:1500]
        self.store.update_dict(
            self.store.paths.heartbeat,
            lambda cur: {
                **cur,
                "last_watchdog_restart_ts": now_utc,
                "last_watchdog_reason": "poll_loop_wedged",
            },
        )
        log_event(
            _LOGGER,
            logging.ERROR,
            "poll_loop_wedged",
            stalled_s=round(stalled_s, 1),
            strikes=self._watchdog_strikes,
            stacks=scrubbed_stacks,
        )
        self.request_stop()
        self._exit_fn(75)

    def health_tick(self, now: float | None = None) -> None:
        """Run one maintenance cycle: watchdog, approvals, modes, reminders, typing, rotation."""
        current_ts = now if now is not None else time.time()
        hb_age = self.store.file_age(self.store.paths.loop_heartbeat, current_ts)
        if hb_age is not None and hb_age < self.config.timing.loop_hb_stale_s:
            sd_notify("WATCHDOG=1")
            self.store.touch_heartbeat(self.store.paths.listener_heartbeat, current_ts)

        self._check_poll_watchdog(current_ts)

        # Auto-expire approval cards cleanly (strip buttons and refresh active task bubbles).
        expired_approvals = self.approvals.expire_and_list(current_ts)
        if expired_approvals:
            ui_lang = self.language.resolve()
            for rec in expired_approvals:
                card_mid = rec.get("card_message_id")
                cid = rec.get("chat_id", self.config.owner_id)
                if isinstance(card_mid, int):
                    self.transport.call(
                        "editMessageText",
                        {
                            "chat_id": cid,
                            "message_id": card_mid,
                            "text": t("approval.expired", ui_lang),
                            "parse_mode": "HTML",
                            "reply_markup": build_keyboard([]),
                        },
                        no_log=True,
                    )
                self.thinking.refresh_task_status(cid, rec.get("reply_to"), now=current_ts)
                log_event(_LOGGER, logging.INFO, "approval_expired", approval_id=rec.get("id"))

        self.thinking.expire_worker_approvals(current_ts)
        self.commands.expire_mode_prompts(current_ts)
        self.reminders.tick(current_ts, self.commands.send_local)

        # Sync global bot short description ONLY on verified Muse presence transitions.
        self.presence.sync_short_description(self.transport, now=current_ts)

        # Detect stale scheduled wake probe while heartbeat is on (single alert + re-provision).
        if self.heartbeat.check_probe_health(current_ts):
            self.commands.send_local(
                self.config.owner_id,
                t("hb.probe.stale_alert", self.language.resolve()),
            )

        # Opt-in auto-update check on verified wake (off by default, interval-gated, quiet errors).
        if self.presence.snapshot(current_ts).muse_verified_online:
            self._maybe_auto_update(current_ts)

        if current_ts - self._last_rotate_ts > self.config.timing.rotate_interval_s:
            self._last_rotate_ts = current_ts
            self.store.rotate_all(current_ts)
        self.metrics.flush()

        # Show typing indicator per active processing chat (stop when done, waiting on approval,
        # or sitting asleep in the queue past wake grace).
        pending = self.store.read_pending()
        thinking_snap = self.store.read_dict(self.store.paths.thinking)
        for key, start_ts in pending.items():
            if (current_ts - start_ts) >= self.config.timing.pending_fresh_s:
                continue
            if ":" in key:
                chat_str, src = key.rsplit(":", 1)
                chat_target: int | str = (
                    int(chat_str) if chat_str.lstrip("-").isdigit() else chat_str
                )
            else:
                chat_str = str(self.config.owner_id)
                chat_target = self.config.owner_id
                src = key
            if self.thinking.has_active_approval(chat_target, src, now=current_ts):
                continue
            th_rec = thinking_snap.get(key) if isinstance(thinking_snap.get(key), dict) else {}
            if (
                self.store.is_task_in_inbox(chat_target, src)
                and not self.presence.snapshot(current_ts).muse_verified_online
                and (current_ts - start_ts) >= self.config.timing.wake_grace_s
            ):
                continue
            last_t = self._last_typing_by_chat.get(chat_str, 0.0)
            if (current_ts - last_t) < self.config.timing.typing_interval_s:
                continue
            self._last_typing_by_chat[chat_str] = current_ts
            typing_payload: dict[str, Any] = {"chat_id": chat_target, "action": "typing"}
            raw_tid = th_rec.get("thread_id") if isinstance(th_rec, dict) else None
            if isinstance(raw_tid, int) and raw_tid > 0:
                typing_payload["message_thread_id"] = raw_tid
            self.transport.call("sendChatAction", typing_payload, no_log=True)

    def _health_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.health_tick()
            except Exception as exc:
                err_class = classify_exception(exc).value
                self.set_last_error(f"health: {exc}", error_class=err_class)
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "health_tick_error",
                    error_class=err_class,
                    error=str(exc),
                    exc_info=True,
                )
            self._stop_event.wait(self.config.timing.health_tick_s)

    def _thinker_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.thinking.tick(fallback_send_fn=self.commands.send_local)
            except Exception as exc:
                err_class = classify_exception(exc).value
                self.set_last_error(f"thinker: {exc}", error_class=err_class)
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "thinker_tick_error",
                    error_class=err_class,
                    error=str(exc),
                    exc_info=True,
                )
            self._stop_event.wait(self.config.timing.thinking_tick_s)

    def poll_once(self, *, notice_due: bool = False) -> tuple[bool, float | None]:
        """Execute a single getUpdates cycle. Returns `(new_notice_due, suggested_error_sleep)`."""
        _ = notice_due
        self._poll_loop_mono = float(self._mono())
        self._poll_in_flight = True
        self.store.touch_heartbeat(self.store.paths.loop_heartbeat)
        timeout = (
            self.config.timing.poll_album_timeout_s
            if self.albums.has_pending
            else self.config.timing.poll_timeout_s
        )
        current_offset = self.store.read_offset()
        try:
            resp = self.transport.call(
                "getUpdates",
                {
                    "timeout": timeout,
                    "allowed_updates": list(ALLOWED_UPDATES),
                    "offset": current_offset,
                },
                timeout=self.config.timing.poll_http_timeout_s,
                no_log=True,
            )
        finally:
            self._poll_in_flight = False
            self._poll_loop_mono = float(self._mono())

        if not resp.get("ok"):
            desc = str(resp.get("description") or "getUpdates failed")
            code = resp.get("error_code")
            err_class = str(resp.get("error_class") or "")
            if code == 401:
                self.set_last_error(f"getUpdates (401): {desc}", error_class="auth")
                return False, self.config.timing.auth_error_sleep_s
            if code == 409:
                self.set_last_error(f"getUpdates (409): {desc}", error_class="conflict")
                return False, self.config.timing.conflict_error_sleep_s
            params = resp.get("parameters")
            if code == 429 and isinstance(params, dict) and params.get("retry_after") is not None:
                self.set_last_error(f"getUpdates (429): {desc}", error_class="rate_limit")
                return False, max(1.0, float(params["retry_after"]))
            if err_class == ErrorClass.NETWORK_TIMEOUT.value:
                self._consecutive_poll_timeouts += 1
                if self._consecutive_poll_timeouts >= 3:
                    self.set_last_error(f"getUpdates ({code}): {desc}", error_class=err_class)
                return False, None
            self.set_last_error(f"getUpdates ({code}): {desc}", error_class=err_class)
            return False, None

        self._consecutive_poll_timeouts = 0
        self._watchdog_strikes = 0
        if self._last_error_class in (
            ErrorClass.NETWORK_TIMEOUT.value,
            ErrorClass.TELEGRAM_5XX.value,
            ErrorClass.RATE_LIMIT.value,
        ):
            self._last_error = ""
            self._last_error_class = ""

        raw_updates = resp.get("result")
        updates = raw_updates if isinstance(raw_updates, list) else []
        if not updates:
            suppressed = self._poll_tracker.record_empty_poll()
            if suppressed is not None:
                log_event(_LOGGER, logging.DEBUG, "poll_suppressed", empty_polls=suppressed)

        next_notice_due = False

        items: list[InboxItem] = []
        succeeded_uids: list[int] = []
        dead_lettered_uids: list[int] = []
        pending_dead_letter_alerts: list[tuple[int, int]] = []
        contiguous_ok_uid: int | None = None
        hit_failure = False
        attempts_snapshot = self.store.read_dispatch_attempts() if updates else {}
        max_attempts = resolve_max_dispatch_attempts(self.store.get_settings()) if updates else 0
        for upd in updates:
            if not isinstance(upd, dict):
                continue
            raw_uid = upd.get("update_id")
            valid_uid: int | None = (
                raw_uid if isinstance(raw_uid, int) and not isinstance(raw_uid, bool) else None
            )
            if valid_uid is not None and current_offset > 0 and valid_uid < current_offset:
                continue
            if valid_uid is not None and self.store.is_update_dead_lettered(valid_uid):
                log_event(_LOGGER, logging.INFO, "update_deduplicated", update_id=valid_uid)
                if not hit_failure:
                    contiguous_ok_uid = (
                        valid_uid
                        if contiguous_ok_uid is None
                        else max(contiguous_ok_uid, valid_uid)
                    )
                continue
            if valid_uid is not None and self.store.is_update_processed(valid_uid):
                log_event(_LOGGER, logging.INFO, "update_deduplicated", update_id=valid_uid)
                if not hit_failure:
                    contiguous_ok_uid = (
                        valid_uid
                        if contiguous_ok_uid is None
                        else max(contiguous_ok_uid, valid_uid)
                    )
                continue
            try:
                dispatched = self.router.dispatch(upd)
            except Exception as exc:
                err_class = classify_exception(exc).value
                self.set_last_error(f"dispatch: {exc}", error_class=err_class)
                is_owner_update = False
                with suppress(Exception):
                    sid, _kind, _cid = self.firewall.extract_sender(upd)
                    is_owner_update = self.firewall.is_owner(sid)
                if valid_uid is not None and is_owner_update:
                    attempt_count = self.store.record_dispatch_failure(valid_uid, err_class)
                    log_event(
                        _LOGGER,
                        logging.ERROR,
                        "dispatch_error",
                        update_id=valid_uid,
                        attempts=attempt_count,
                        error_class=err_class,
                        error=str(exc),
                        exc_info=True,
                    )
                    if attempt_count >= max_attempts:
                        newly_dead = self.store.record_dead_letter(
                            valid_uid,
                            upd,
                            attempts=attempt_count,
                            error_class=err_class,
                            error=str(exc),
                        )
                        self.store.clear_dispatch_attempts(valid_uid)
                        dead_lettered_uids.append(valid_uid)
                        log_event(
                            _LOGGER,
                            logging.ERROR,
                            "update_dead_lettered",
                            update_id=valid_uid,
                            attempts=attempt_count,
                            error_class=err_class,
                            newly=newly_dead,
                        )
                        if newly_dead:
                            pending_dead_letter_alerts.append((valid_uid, attempt_count))
                        if not hit_failure:
                            contiguous_ok_uid = (
                                valid_uid
                                if contiguous_ok_uid is None
                                else max(contiguous_ok_uid, valid_uid)
                            )
                        continue
                else:
                    log_event(
                        _LOGGER,
                        logging.ERROR,
                        "dispatch_error",
                        update_id=raw_uid,
                        error_class=err_class,
                        error=str(exc),
                        exc_info=True,
                    )
                hit_failure = True
                continue
            items.extend(dispatched)
            if valid_uid is not None:
                succeeded_uids.append(valid_uid)
                if not hit_failure:
                    contiguous_ok_uid = (
                        valid_uid
                        if contiguous_ok_uid is None
                        else max(contiguous_ok_uid, valid_uid)
                    )

        try:
            collected = self.albums.collect(items, time.time())
            self.router.queue_items(collected)
        except Exception as exc:
            err_class = classify_exception(exc).value
            self.set_last_error(f"queue: {exc}", error_class=err_class)
            log_event(
                _LOGGER,
                logging.ERROR,
                "dispatch_error",
                error_class=err_class,
                error=str(exc),
                exc_info=True,
            )
            return next_notice_due, None

        for uid in succeeded_uids:
            self.store.mark_update_processed(uid)
            if str(uid) in attempts_snapshot:
                self.store.clear_dispatch_attempts(uid)
        for uid in dead_lettered_uids:
            self.store.mark_update_processed(uid)

        if contiguous_ok_uid is not None:
            self.store.write_offset(contiguous_ok_uid + 1)

        if pending_dead_letter_alerts:
            ui_lang = self.language.resolve()
            dl_path = bidi_ltr(str(self.store.paths.dead_letter.name))
            for dl_uid, dl_attempts in pending_dead_letter_alerts:
                try:
                    self.commands.send_local(
                        self.config.owner_id,
                        t(
                            "dead_letter.alert",
                            ui_lang,
                            update_id=bidi_ltr(str(dl_uid)),
                            attempts=bidi_ltr(str(dl_attempts)),
                            path=dl_path,
                            cmd=bidi_ltr(f"bin/tg.py dead-letter-replay --update-id {dl_uid}"),
                        ),
                    )
                except Exception as exc:
                    log_event(
                        _LOGGER,
                        logging.WARNING,
                        "api_error",
                        method="dead_letter_alert",
                        update_id=dl_uid,
                        error_class=classify_exception(exc).value,
                        error=str(exc),
                    )

        return next_notice_due, None if hit_failure else 0.0

    def replay_dead_letter(self, update_id: int) -> dict[str, Any]:
        """Safely replay one dead-lettered update through the standard dispatch pipeline."""
        status, entry = self.store.claim_dead_letter_replay(update_id)
        if status == "replayed":
            return {
                "ok": False,
                "deduplicated": True,
                "description": f"dead-letter update {update_id} already replayed",
            }
        if status == "in_progress":
            return {
                "ok": False,
                "description": f"dead-letter update {update_id} replay already in progress",
            }
        if status == "missing" or entry is None:
            return {"ok": False, "description": f"dead-letter update {update_id} not found"}

        saved_update = entry.get("update")
        if not isinstance(saved_update, dict):
            self.store.finish_dead_letter_replay(
                update_id,
                ok=False,
                error_class="malformed_update",
                error="stored dead-letter update payload is missing or invalid",
            )
            return {"ok": False, "description": "stored dead-letter payload is invalid"}

        try:
            dispatched = self.router.dispatch(saved_update)
            collected: list[InboxItem] = []
            for item in dispatched:
                gid = item.get("media_group_id")
                if isinstance(gid, str) and gid:
                    collected.append(AlbumCollector._combine([dict(item)]))
                else:
                    collected.append(item)
            self.router.queue_items(collected)
        except Exception as exc:
            err_class = classify_exception(exc).value
            scrubbed = scrub_secrets(str(exc))
            self.store.finish_dead_letter_replay(
                update_id,
                ok=False,
                error_class=err_class,
                error=scrubbed,
            )
            log_event(
                _LOGGER,
                logging.ERROR,
                "dispatch_error",
                update_id=update_id,
                error_class=err_class,
                error=scrubbed,
                exc_info=True,
            )
            return {
                "ok": False,
                "update_id": update_id,
                "error_class": err_class,
                "description": scrubbed,
            }

        self.store.mark_update_processed(update_id)
        self.store.finish_dead_letter_replay(update_id, ok=True)
        log_event(
            _LOGGER, logging.INFO, "update_replayed", update_id=update_id, queued=len(collected)
        )
        return {"ok": True, "update_id": update_id, "queued": len(collected)}

    def request_stop(self) -> None:
        """Signal the daemon loop and background threads to exit gracefully."""
        self._stop_event.set()

    def sync_profile_on_startup(self) -> bool:
        """Best-effort refresh of Telegram commands and profile metadata on startup."""
        try:
            res = self.gateway.set_profile()
        except Exception as exc:
            log_event(
                _LOGGER,
                logging.WARNING,
                "profile_sync_failed",
                error_class=classify_exception(exc).value,
                error=scrub_secrets(str(exc)),
            )
            return False

        counts: dict[str, int] = {}
        verified = res.get("verified")
        if isinstance(verified, dict):
            for locale_key, resp in verified.items():
                if isinstance(resp, dict) and isinstance(resp.get("result"), list):
                    counts[str(locale_key)] = len(resp["result"])
        ok = bool(res.get("ok"))
        log_event(
            _LOGGER,
            logging.INFO if ok else logging.WARNING,
            "profile_synced" if ok else "profile_sync_failed",
            ok=ok,
            counts=counts,
        )
        return ok

    def run_forever(self) -> None:
        """Start background maintenance threads and run the sole getUpdates loop."""
        self.config.validate_runtime()
        self.store.ensure_dir()
        self.store.validate_state_schemas()
        configure_logging(
            log_file=self.store.paths.bridge_log,
            max_bytes=self.config.limits.log_max_bytes,
            backup_count=self.config.limits.log_backup_count,
        )
        self.store.cleanup_stale_state_files(startup=True)
        self.thinking.reconcile_on_startup()
        notice_due = self.wake_check()
        self.store.touch_heartbeat(self.store.paths.loop_heartbeat)

        def _handle_sig(_signum: int, _frame: Any) -> None:
            self.request_stop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            with suppress(ValueError, OSError):
                signal.signal(sig, _handle_sig)

        threading.Thread(target=self._health_loop, name="tg-health", daemon=True).start()
        threading.Thread(target=self._thinker_loop, name="tg-thinker", daemon=True).start()
        sd_notify("READY=1")
        self.transport.call("deleteWebhook", {"drop_pending_updates": False}, no_log=True)
        self.sync_profile_on_startup()

        backoff = self.config.timing.backoff_initial_s
        try:
            while not self._stop_event.is_set():
                notice_due, err_delay = self.poll_once(notice_due=notice_due)
                if err_delay == 0.0:
                    backoff = self.config.timing.backoff_initial_s
                elif err_delay is not None:
                    self._sleep(err_delay)
                    backoff = min(backoff * 2, self.config.timing.backoff_max_s)
                else:
                    self._sleep(backoff)
                    backoff = min(backoff * 2, self.config.timing.backoff_max_s)
        finally:
            # Flush any buffered album items and metrics on graceful shutdown so nothing is lost.
            flushed = self.albums.flush_all()
            if flushed:
                self.router.queue_items(flushed)
            self.metrics.flush()
            with suppress(Exception):
                self.presence.sync_short_description(self.transport, force_offline=True)


def run_daemon(config: BridgeConfig | None = None) -> None:
    """Instantiate and run the production ListenerDaemon."""
    cfg = config or BridgeConfig.from_env(cli_mode=False)
    daemon = ListenerDaemon(cfg)
    daemon.run_forever()
