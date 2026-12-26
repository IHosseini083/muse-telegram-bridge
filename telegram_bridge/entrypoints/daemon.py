"""Always-on Telegram listener daemon (sole getUpdates consumer)."""

from __future__ import annotations

import logging
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from typing import Any

from telegram_bridge import __version__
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
from telegram_bridge.domain.digest import DigestService
from telegram_bridge.domain.heartbeat import HeartbeatService
from telegram_bridge.domain.language import LanguageService
from telegram_bridge.domain.presence import PresenceService
from telegram_bridge.domain.reminders import ReminderService
from telegram_bridge.domain.router import AlbumCollector, UpdateRouter
from telegram_bridge.domain.scheduler import ScheduleService
from telegram_bridge.domain.security import OwnerFirewall, SecretGuard
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.domain.updater import (
    ReleaseProvider,
    UpdateApplyResult,
    UpdateCheckResult,
    UpdateRuntimeOps,
    UpdateService,
)
from telegram_bridge.entrypoints.ensure_listener import compute_proxy_fingerprint
from telegram_bridge.entrypoints.gateway import TelegramGateway, compute_profile_hash
from telegram_bridge.errors import (
    ErrorClass,
    FutureSchemaError,
    classify_api_error,
    classify_exception,
    compute_backoff_s,
    is_proxy_auth_error,
)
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
from telegram_bridge.state.locking import try_file_lock
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import _IDEMPOTENCY_TTL_S, StateStore
from telegram_bridge.transport.client import TelegramClient
from telegram_bridge.transport.protocol import TelegramTransport

_LOGGER = get_logger("telegram_bridge.daemon")
EXIT_FUTURE_SCHEMA: int = 78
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
        self._consecutive_proxy_407 = 0
        self._last_poll_ok_ts = 0.0
        self._last_health_persist_ts = 0.0
        self._poll_loop_mono = float(self._mono())
        self._poll_in_flight = False
        self._watchdog_last_probe_mono = float(self._mono())
        self._watchdog_strikes = 0
        self._watchdog_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._dispatch_queue: queue.Queue[list[dict[str, Any]] | None] = queue.Queue()
        self._dispatch_thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._poll_cursor = 0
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
        self.digest = DigestService(
            config,
            self.store,
            self.reminders,
            heartbeat=self.heartbeat,
            presence=self.presence,
        )
        self.scheduler = ScheduleService(
            config,
            self.store,
            heartbeat=self.heartbeat,
            presence=self.presence,
            secret_guard=self.secret_guard,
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
            digest=self.digest,
            scheduler=self.scheduler,
        )
        self.backup = self.commands.backup
        self.callbacks = CallbackHandler(
            config,
            self.store,
            self.transport,
            self.commands,
            self.reminders,
            self.approvals,
            self.language,
        )
        self.albums = AlbumCollector(
            config.timing.album_buffer_s,
            store=self.store,
            max_items=config.limits.album_max_items,
            max_wait_s=config.timing.album_max_wait_s,
        )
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
                    buttons=build_update_buttons(check_res.latest_tag, lang, confirm_step=False),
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

    def _record_listener_health(
        self,
        *,
        now_ts: float | None = None,
        ok: bool | None = None,
        proxy_407: bool = False,
        error_class: str = "",
        force: bool = False,
    ) -> None:
        current_ts = float(now_ts if now_ts is not None else time.time())
        if (
            ok is True
            and not force
            and self._consecutive_proxy_407 == 0
            and self._last_health_persist_ts > 0.0
            and (current_ts - self._last_health_persist_ts) < 30.0
        ):
            return
        self._last_health_persist_ts = current_ts
        with suppress(Exception):
            fp = compute_proxy_fingerprint(os.environ, self.store.paths.proxy_fp_key)
            pid = os.getpid()
            threshold = self.config.timing.proxy_407_unhealthy_threshold
            consecutive = self._consecutive_proxy_407

            def _apply(cur: dict[str, Any]) -> dict[str, Any]:
                nxt = dict(cur)
                nxt["pid"] = pid
                nxt["proxy_env_fp"] = fp
                nxt["updated_at"] = current_ts
                if ok is True:
                    nxt["last_poll_ok_ts"] = current_ts
                    nxt["consecutive_proxy_407"] = 0
                    nxt["proxy_unhealthy"] = False
                    nxt["last_poll_error_class"] = ""
                    nxt["recreate_attempts"] = 0
                    nxt["recreate_backoff_until"] = 0.0
                    nxt["recreate_notified_ts"] = 0.0
                    nxt["recreate_exhausted"] = False
                elif proxy_407:
                    nxt["consecutive_proxy_407"] = consecutive
                    nxt["last_proxy_407_ts"] = current_ts
                    nxt["last_poll_error_class"] = ErrorClass.PROXY_AUTH.value
                    nxt["proxy_unhealthy"] = consecutive >= threshold
                elif error_class:
                    nxt["last_poll_error_class"] = error_class
                return nxt

            self.store.update_dict(self.store.paths.listener_health, _apply)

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
        with self._watchdog_lock:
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
            strikes = self._watchdog_strikes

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
            strikes=strikes,
            stacks=scrubbed_stacks,
        )
        self.request_stop()
        self._exit_fn(75)

    def watchdog_tick(self, now: float | None = None) -> None:
        """Pure local liveness tick (zero API calls, zero rotation, zero heavy I/O)."""
        current_ts = now if now is not None else time.time()
        hb_age = self.store.file_age(self.store.paths.loop_heartbeat, current_ts)
        if hb_age is not None and hb_age < self.config.timing.loop_hb_stale_s:
            sd_notify("WATCHDOG=1")
            self.store.touch_heartbeat(self.store.paths.listener_heartbeat, current_ts)
        self._check_poll_watchdog(current_ts)

    def _watchdog_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.watchdog_tick()
            except Exception as exc:
                err_class = classify_exception(exc).value
                self.set_last_error(f"watchdog: {exc}", error_class=err_class)
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "watchdog_tick_error",
                    error_class=err_class,
                    error=str(exc),
                    exc_info=True,
                )
            self._stop_event.wait(self.config.timing.watchdog_notify_interval_s)

    def flush_wake_batch_notice(
        self, now: float | None = None, *, timeout: int | None = None
    ) -> bool:
        """Send one silent summary notice when >=2 queued messages were drained together on wake."""
        current_ts = now if now is not None else time.time()
        batch = self.store.pop_wake_batch(now=current_ts, max_age_s=600.0)
        if not isinstance(batch, Mapping):
            return False
        count = int(batch.get("count") or 0)
        if count < 2:
            return False
        from telegram_bridge.presentation.i18n import format_digits

        ui_lang = self.language.resolve()
        self.commands.send_local(
            self.config.owner_id,
            t("queue.wake_batch", ui_lang, count=format_digits(count, ui_lang)),
            silent=True,
            timeout=timeout,
        )
        return True

    def health_tick(self, now: float | None = None) -> None:
        """Run one maintenance cycle with short bounded timeouts on non-critical API calls."""
        current_ts = now if now is not None else time.time()
        if self._watchdog_thread is None or not self._watchdog_thread.is_alive():
            self.watchdog_tick(current_ts)
        else:
            self._check_poll_watchdog(current_ts)

        api_timeout = self.config.timing.health_api_timeout_s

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
                        timeout=api_timeout,
                        no_log=True,
                    )
                self.thinking.refresh_task_status(cid, rec.get("reply_to"), now=current_ts)
                log_event(_LOGGER, logging.INFO, "approval_expired", approval_id=rec.get("id"))

        self.thinking.expire_worker_approvals(current_ts)
        self.commands.expire_mode_prompts(current_ts)

        def _send_reminder_bounded(cid: int | str, text: str, **kw: Any) -> Any:
            return self.commands.send_local(cid, text, timeout=api_timeout, **kw)

        self.reminders.tick(current_ts, _send_reminder_bounded)
        self.digest.tick(current_ts, _send_reminder_bounded)
        self.scheduler.tick(current_ts, _send_reminder_bounded)
        self.backup.tick(current_ts)
        self.backup.expire_pending(current_ts)

        # Sync global bot short description ONLY on verified Muse presence transitions.
        self.presence.sync_short_description(self.transport, now=current_ts, timeout=api_timeout)

        # Detect stale scheduled wake probe while heartbeat is on (single alert + re-provision).
        if self.heartbeat.check_probe_health(current_ts):
            self.commands.send_local(
                self.config.owner_id,
                t("hb.probe.stale_alert", self.language.resolve()),
                timeout=api_timeout,
            )

        # Compute presence snapshot once per tick.
        presence_snap = self.presence.snapshot(current_ts)

        # Opt-in auto-update check on verified wake (off by default, interval-gated, quiet errors).
        if presence_snap.muse_verified_online:
            self._maybe_auto_update(current_ts)

        # Deliver at most one silent wake-batch notice when >=2 queued messages were picked up.
        self.flush_wake_batch_notice(current_ts, timeout=api_timeout)

        # Edit pinned live dashboard in place only when semantic content changed (throttled).
        self.commands.status_cmds.refresh_pinned_dashboard(current_ts, timeout=api_timeout)

        if current_ts - self._last_rotate_ts > self.config.timing.rotate_interval_s:
            self._last_rotate_ts = current_ts
            self.store.rotate_all(current_ts)
            with suppress(OSError):
                self.updater.prune_old_backups()
        flush_logs_fn = getattr(self.transport, "flush_log_summaries", None)
        if callable(flush_logs_fn):
            flush_logs_fn()
        self.router.flush_drop_summaries(now=current_ts)
        self.metrics.flush()

        # Show typing indicator per active processing chat (stop when done, waiting on approval,
        # when a visible bubble/draft is active, or sitting asleep in the queue past wake grace).
        pending = self.store.read_pending()
        thinking_snap = self.store.read_dict(self.store.paths.thinking) if pending else {}
        inbox_keys = self.store.inbox_key_set() if pending else set()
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
                isinstance(th_rec, dict)
                and not th_rec.get("done")
                and th_rec.get("mode") in ("bubble", "draft")
                and (th_rec.get("bubble_id") or th_rec.get("draft_id"))
            ):
                continue
            if (
                key in inbox_keys
                and not presence_snap.muse_verified_online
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
            self.transport.call("sendChatAction", typing_payload, timeout=api_timeout, no_log=True)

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

    def start_dispatch_worker(self) -> threading.Thread:
        """Start the single ordered background dispatch worker thread."""
        if self._dispatch_thread is not None and self._dispatch_thread.is_alive():
            return self._dispatch_thread
        thread = threading.Thread(target=self._dispatch_loop, name="tg-dispatch", daemon=True)
        self._dispatch_thread = thread
        thread.start()
        return thread

    def stop_dispatch_worker(self, timeout: float = 5.0) -> None:
        """Stop the background dispatch worker gracefully after draining queued batches."""
        thread = self._dispatch_thread
        if thread is None or not thread.is_alive():
            return
        self._dispatch_queue.put(None)
        thread.join(timeout=timeout)

    def _dispatch_loop(self) -> None:
        while True:
            batch = self._dispatch_queue.get()
            if batch is None:
                return
            pending_batch = batch
            attempt = 0
            while not self._stop_event.is_set():
                try:
                    _notice, _delay, retry_updates = self._process_updates(pending_batch)
                except FutureSchemaError as exc:
                    self.set_last_error(
                        f"dispatch: {exc}", error_class=classify_exception(exc).value
                    )
                    log_event(
                        _LOGGER,
                        logging.ERROR,
                        "dispatch_error",
                        error_class=ErrorClass.STATE_CORRUPTION.value,
                        error=str(exc),
                        exc_info=True,
                    )
                    self.request_stop()
                    raise
                except Exception as exc:
                    err_class = classify_exception(exc).value
                    self.set_last_error(f"dispatch: {exc}", error_class=err_class)
                    log_event(
                        _LOGGER,
                        logging.ERROR,
                        "dispatch_error",
                        error_class=err_class,
                        error=str(exc),
                        exc_info=True,
                    )
                    break
                if not retry_updates:
                    break
                pending_batch = retry_updates
                delay = compute_backoff_s(
                    attempt,
                    self.config.timing.backoff_initial_s,
                    self.config.timing.backoff_max_s,
                )
                attempt += 1
                self._stop_event.wait(delay)

    @staticmethod
    def _ensure_item_idempotency(items: list[InboxItem], valid_uid: int) -> None:
        total = len(items)
        for idx, item in enumerate(items):
            item.setdefault("update_id", valid_uid)
            if "idempotency_key" not in item:
                item["idempotency_key"] = (
                    f"upd:{valid_uid}" if total == 1 else f"upd:{valid_uid}:{idx}"
                )

    def _process_updates(
        self,
        updates: list[dict[str, Any]],
        *,
        current_offset: int | None = None,
    ) -> tuple[bool, float | None, list[dict[str, Any]]]:
        """Process a batch of Telegram updates with dispatch journal and two-phase album commit."""
        eff_offset = self.store.read_offset() if current_offset is None else current_offset
        next_notice_due = False

        items: list[InboxItem] = []
        queued_uids: list[int] = []
        local_done_uids: list[int] = []
        local_batch_uids: list[int] = []
        deduped_uids: list[int] = []
        dead_lettered_uids: list[int] = []
        pending_dead_letter_alerts: list[tuple[int, int]] = []
        retry_updates: list[dict[str, Any]] = []
        contiguous_ok_uid: int | None = None
        hit_failure = False
        batch_now = time.time()
        attempts_snapshot = self.store.read_dispatch_attempts() if updates else {}
        processed_snapshot: set[str] = set()
        dead_letter_snapshot: set[str] = set()
        if updates:
            raw_processed = self.store.read_dict(self.store.paths.processed_updates)
            processed_snapshot = {
                str(k)
                for k, v in raw_processed.items()
                if isinstance(v, (int, float)) and (batch_now - float(v)) < _IDEMPOTENCY_TTL_S
            }
            raw_dead = self.store.read_dict(self.store.paths.dead_letter)
            dead_letter_snapshot = {str(k) for k, v in raw_dead.items() if isinstance(v, dict)}
        max_attempts = resolve_max_dispatch_attempts(self.store.get_settings()) if updates else 0

        for idx, upd in enumerate(updates):
            if not isinstance(upd, dict):
                continue
            raw_uid = upd.get("update_id")
            valid_uid: int | None = (
                raw_uid if isinstance(raw_uid, int) and not isinstance(raw_uid, bool) else None
            )
            if valid_uid is not None and eff_offset > 0 and valid_uid < eff_offset:
                deduped_uids.append(valid_uid)
                continue
            if valid_uid is not None and str(valid_uid) in dead_letter_snapshot:
                log_event(_LOGGER, logging.INFO, "update_deduplicated", update_id=valid_uid)
                deduped_uids.append(valid_uid)
                if not hit_failure:
                    contiguous_ok_uid = (
                        valid_uid
                        if contiguous_ok_uid is None
                        else max(contiguous_ok_uid, valid_uid)
                    )
                continue
            if valid_uid is not None and str(valid_uid) in processed_snapshot:
                log_event(_LOGGER, logging.INFO, "update_deduplicated", update_id=valid_uid)
                deduped_uids.append(valid_uid)
                if not hit_failure:
                    contiguous_ok_uid = (
                        valid_uid
                        if contiguous_ok_uid is None
                        else max(contiguous_ok_uid, valid_uid)
                    )
                continue

            journal_items = (
                self.store.get_dispatch_journal_entry(valid_uid) if valid_uid is not None else None
            )
            if journal_items is not None:
                dispatched: list[InboxItem] = [
                    dict(entry)  # type: ignore[misc]
                    for entry in journal_items
                ]
            else:
                try:
                    dispatched = self.router.dispatch(upd)
                except Exception as exc:
                    err_class = classify_exception(exc).value
                    self.set_last_error(f"dispatch: {exc}", error_class=err_class)
                    is_owner_update = False
                    drop_sid: int | None = None
                    drop_cid: int | str | None = None
                    with suppress(Exception):
                        drop_sid, _kind, drop_cid = self.firewall.extract_sender(upd)
                        is_owner_update = self.firewall.is_owner(drop_sid)
                    if valid_uid is not None:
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
                            dl_payload: Mapping[str, Any] = (
                                upd
                                if is_owner_update
                                else {
                                    "update_id": valid_uid,
                                    "non_owner": True,
                                    "from_id": drop_sid,
                                    "chat_id": drop_cid,
                                }
                            )
                            newly_dead = self.store.record_dead_letter(
                                valid_uid,
                                dl_payload,
                                attempts=attempt_count,
                                error_class=err_class,
                                error=str(exc) if is_owner_update else err_class,
                            )
                            self.store.clear_dispatch_attempts(valid_uid)
                            dead_lettered_uids.append(valid_uid)
                            dead_letter_snapshot.add(str(valid_uid))
                            log_event(
                                _LOGGER,
                                logging.ERROR,
                                "update_dead_lettered",
                                update_id=valid_uid,
                                attempts=attempt_count,
                                error_class=err_class,
                                newly=newly_dead,
                            )
                            if newly_dead and is_owner_update:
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
                    retry_updates.append(upd)
                    continue

            if not dispatched:
                # Pure local update (command/callback/reaction/async-voice-queued): mark processed
                # immediately when more updates follow in this batch so a later failure never
                # re-executes side effects; otherwise batch into the single end-of-batch write.
                if valid_uid is not None:
                    processed_snapshot.add(str(valid_uid))
                    if idx < len(updates) - 1:
                        self.store.mark_update_processed(valid_uid)
                        if str(valid_uid) in attempts_snapshot:
                            self.store.clear_dispatch_attempts(valid_uid)
                        self.store.remove_pending_updates([valid_uid])
                    else:
                        local_batch_uids.append(valid_uid)
                    local_done_uids.append(valid_uid)
                    if not hit_failure:
                        contiguous_ok_uid = (
                            valid_uid
                            if contiguous_ok_uid is None
                            else max(contiguous_ok_uid, valid_uid)
                        )
                continue

            if valid_uid is not None:
                self._ensure_item_idempotency(dispatched, valid_uid)
                if journal_items is None:
                    self.store.record_dispatch_journal(valid_uid, dispatched)
                queued_uids.append(valid_uid)
                if not hit_failure:
                    contiguous_ok_uid = (
                        valid_uid
                        if contiguous_ok_uid is None
                        else max(contiguous_ok_uid, valid_uid)
                    )
            items.extend(dispatched)

        try:
            collected, flushed_gids = self.albums.collect_pending(items, time.time())
            self.router.queue_items(collected)
            self.albums.commit_groups(flushed_gids)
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
            if local_batch_uids:
                self.store.mark_updates_processed(local_batch_uids)
                self.store.clear_dispatch_attempts_batch(
                    [uid for uid in local_batch_uids if str(uid) in attempts_snapshot]
                )
                self.store.remove_pending_updates(local_batch_uids)
            queued_set = set(queued_uids)
            queue_retry = [
                u for u in updates if isinstance(u, dict) and u.get("update_id") in queued_set
            ]
            return next_notice_due, None, queue_retry + retry_updates

        mark_batch = queued_uids + dead_lettered_uids + local_batch_uids
        if mark_batch:
            self.store.mark_updates_processed(mark_batch)
        clear_attempts = [
            uid for uid in (queued_uids + local_batch_uids) if str(uid) in attempts_snapshot
        ]
        if clear_attempts:
            self.store.clear_dispatch_attempts_batch(clear_attempts)
        if queued_uids:
            self.store.clear_dispatch_journal(queued_uids)

        finished_spool = queued_uids + local_done_uids + dead_lettered_uids + deduped_uids
        if finished_spool:
            self.store.remove_pending_updates(finished_spool)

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

        return next_notice_due, None if hit_failure else 0.0, retry_updates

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
        async_dispatch = (
            (not self.config.sync_bg)
            and self._dispatch_thread is not None
            and self._dispatch_thread.is_alive()
        )
        persisted_offset = self.store.read_offset()
        if async_dispatch:
            self._poll_cursor = max(self._poll_cursor, persisted_offset)
            current_offset = self._poll_cursor
        else:
            current_offset = persisted_offset

        batch_limit = max(1, min(100, int(self.config.limits.poll_batch_limit)))
        try:
            resp = self.transport.call(
                "getUpdates",
                {
                    "timeout": timeout,
                    "limit": batch_limit,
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
            if (
                err_class == ErrorClass.PROXY_AUTH.value
                or is_proxy_auth_error(resp)
                or classify_api_error(resp) == ErrorClass.PROXY_AUTH
            ):
                self._consecutive_proxy_407 += 1
                self.set_last_error(
                    f"getUpdates (407): {desc}", error_class=ErrorClass.PROXY_AUTH.value
                )
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "proxy_auth_error",
                    consecutive=self._consecutive_proxy_407,
                    description=scrub_secrets(desc)[:160],
                )
                self._record_listener_health(
                    proxy_407=True, error_class=ErrorClass.PROXY_AUTH.value, force=True
                )
                restart_threshold = max(2, int(self.config.timing.proxy_407_unhealthy_threshold))
                if self._consecutive_proxy_407 >= restart_threshold:
                    log_event(
                        _LOGGER,
                        logging.WARNING,
                        "proxy_auth_self_restart",
                        consecutive=self._consecutive_proxy_407,
                    )
                    self._spawn_ensure_listener()
                    self.request_stop()
                    return False, 0.0
                return False, self.config.timing.proxy_407_error_sleep_s
            if code == 401:
                self.set_last_error(f"getUpdates (401): {desc}", error_class="auth")
                return False, self.config.timing.auth_error_sleep_s
            if code in (400, 409) and "webhook" in desc.lower():
                self.transport.call("deleteWebhook", {"drop_pending_updates": False}, no_log=True)
                self.set_last_error(f"getUpdates ({code}): {desc}", error_class="conflict")
                return False, self.config.timing.conflict_error_sleep_s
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
        self._last_poll_ok_ts = time.time()
        with self._watchdog_lock:
            self._watchdog_strikes = 0
        if self._last_error_class in (
            ErrorClass.NETWORK_TIMEOUT.value,
            ErrorClass.TELEGRAM_5XX.value,
            ErrorClass.RATE_LIMIT.value,
            ErrorClass.PROXY_AUTH.value,
        ):
            self._last_error = ""
            self._last_error_class = ""
        self._record_listener_health(now_ts=self._last_poll_ok_ts, ok=True)
        self._consecutive_proxy_407 = 0

        raw_updates = resp.get("result")
        updates = raw_updates if isinstance(raw_updates, list) else []
        if updates:
            self.metrics.observe("poll_batch_size", float(len(updates)))
            if len(updates) >= batch_limit:
                self.metrics.inc("poll_batches_capped")
        else:
            suppressed = self._poll_tracker.record_empty_poll()
            if suppressed is not None:
                log_event(_LOGGER, logging.DEBUG, "poll_suppressed", empty_polls=suppressed)

        if async_dispatch:
            if updates:
                # Durable spool BEFORE advancing in-memory cursor so Telegram ack never loses data.
                self.store.spool_pending_updates(updates)
                max_uid: int | None = None
                for upd in updates:
                    if isinstance(upd, Mapping):
                        raw_uid = upd.get("update_id")
                        if isinstance(raw_uid, int) and not isinstance(raw_uid, bool):
                            max_uid = raw_uid if max_uid is None else max(max_uid, raw_uid)
                if max_uid is not None:
                    self._poll_cursor = max(self._poll_cursor, max_uid + 1)
                self._dispatch_queue.put(updates)
            elif self.albums.has_pending:
                self._dispatch_queue.put([])
            return False, 0.0

        next_notice_due, err_delay, _retry = self._process_updates(
            updates, current_offset=current_offset
        )
        return next_notice_due, err_delay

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
            self._ensure_item_idempotency(dispatched, update_id)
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

    def sync_profile_on_startup(
        self,
        *,
        force: bool = False,
        now: float | None = None,
    ) -> bool:
        """Hash- and TTL-gated refresh of Telegram commands and profile metadata."""
        current_ts = float(now if now is not None else time.time())
        profile_hash = compute_profile_hash()
        cached = self.store.read_dict(self.store.paths.profile_sync)
        last_synced = float(cached.get("synced_at") or 0.0)
        if (
            not force
            and cached.get("hash") == profile_hash
            and (current_ts - last_synced) < self.config.timing.profile_sync_ttl_s
        ):
            log_event(
                _LOGGER,
                logging.DEBUG,
                "profile_sync_skipped",
                version=__version__,
                age_s=round(max(0.0, current_ts - last_synced), 1),
            )
            return True

        try:
            res = self.gateway.set_profile(verify=False)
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
        if ok:
            self.store.update_dict(
                self.store.paths.profile_sync,
                lambda cur: {
                    **cur,
                    "hash": profile_hash,
                    "synced_at": current_ts,
                    "version": __version__,
                    "webhook_cleared": True,
                },
            )
        log_event(
            _LOGGER,
            logging.INFO if ok else logging.WARNING,
            "profile_synced" if ok else "profile_sync_failed",
            ok=ok,
            counts=counts,
        )
        return ok

    def _run_post_startup_tasks(self) -> bool:
        """Run non-blocking startup maintenance and profile sync after polling begins."""
        with suppress(Exception):
            self.store.cleanup_stale_state_files(startup=True)
        with suppress(Exception):
            self.store.reclaim_stale_dead_letter_claims()
        with suppress(Exception):
            self.router.recover_pending_voices()
        with suppress(Exception):
            self.thinking.reconcile_on_startup()
        notice_due = False
        with suppress(Exception):
            notice_due = self.wake_check()
        cached_profile = self.store.read_dict(self.store.paths.profile_sync)
        if not cached_profile.get("webhook_cleared"):
            with suppress(Exception):
                self.transport.call("deleteWebhook", {"drop_pending_updates": False}, no_log=True)
        self.sync_profile_on_startup()
        return notice_due

    def _spawn_ensure_listener(self) -> bool:
        """Spawn detached `bin/ensure-listener.sh` if present; suppress OSError."""
        script = self.config.install_dir / "bin" / "ensure-listener.sh"
        if not script.is_file():
            return False
        try:
            subprocess.Popen(  # noqa: S603
                ["bash", str(script)],  # noqa: S607
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
                env=dict(os.environ),
            )
            return True
        except OSError:
            return False

    def run_forever(self) -> None:
        """Validate runtime, acquire singleton lock for process lifetime, and run daemon."""
        self.config.validate_runtime()
        self.store.ensure_dir()
        with try_file_lock(self.store.paths.listener_singleton_lock) as acquired:
            if not acquired:
                log_event(
                    _LOGGER,
                    logging.WARNING,
                    "listener_singleton_held",
                    pid=os.getpid(),
                )
                return
            self._run_forever_locked()

    def _run_forever_locked(self) -> None:
        """Start background maintenance threads and run the sole getUpdates loop."""
        self._record_listener_health(force=True)
        configure_logging(
            log_file=self.store.paths.bridge_log,
            max_bytes=self.config.limits.log_max_bytes,
            backup_count=self.config.limits.log_backup_count,
        )
        recovered_updates = self.store.load_pending_updates()
        notice_due = False
        self.store.touch_heartbeat(self.store.paths.loop_heartbeat)
        self.store.touch_heartbeat(self.store.paths.listener_heartbeat)

        def _handle_sig(_signum: int, _frame: Any) -> None:
            self.request_stop()

        for sig in (signal.SIGINT, signal.SIGTERM):
            with suppress(ValueError, OSError):
                signal.signal(sig, _handle_sig)

        self._watchdog_thread = threading.Thread(
            target=self._watchdog_loop, name="tg-watchdog", daemon=True
        )
        self._watchdog_thread.start()
        threading.Thread(target=self._health_loop, name="tg-health", daemon=True).start()
        threading.Thread(target=self._thinker_loop, name="tg-thinker", daemon=True).start()
        if not self.config.sync_bg:
            self.start_dispatch_worker()

        if recovered_updates:
            max_rec_uid = max(
                (
                    int(u["update_id"])
                    for u in recovered_updates
                    if isinstance(u.get("update_id"), int)
                    and not isinstance(u.get("update_id"), bool)
                ),
                default=0,
            )
            self._poll_cursor = max(
                self.store.read_offset(), max_rec_uid + 1 if max_rec_uid > 0 else 0
            )
            if not self.config.sync_bg:
                self._dispatch_queue.put(recovered_updates)
            else:
                self._process_updates(recovered_updates)

        sd_notify("READY=1")
        post_startup_done = False
        if not self.config.sync_bg:
            post_startup_done = True
            threading.Thread(
                target=self._run_post_startup_tasks,
                name="tg-startup-maint",
                daemon=True,
            ).start()

        err_attempt = 0
        try:
            while not self._stop_event.is_set():
                try:
                    notice_due, err_delay = self.poll_once(notice_due=notice_due)
                except FutureSchemaError:
                    raise
                except Exception as exc:
                    err_cls = classify_exception(exc)
                    self.set_last_error(f"poll_loop: {exc}", error_class=err_cls.value)
                    log_event(
                        _LOGGER,
                        logging.ERROR,
                        "poll_loop_error",
                        error_class=err_cls.value,
                        attempt=err_attempt,
                        error=str(exc),
                        exc_info=True,
                    )
                    if err_cls == ErrorClass.AUTH:
                        delay = self.config.timing.auth_error_sleep_s
                    elif err_cls == ErrorClass.CONFLICT:
                        delay = self.config.timing.conflict_error_sleep_s
                    else:
                        delay = compute_backoff_s(
                            err_attempt,
                            self.config.timing.backoff_initial_s,
                            self.config.timing.backoff_max_s,
                        )
                    err_attempt += 1
                    self._sleep(delay)
                    continue

                if not post_startup_done:
                    post_startup_done = True
                    notice_due = self._run_post_startup_tasks()

                if err_delay == 0.0:
                    err_attempt = 0
                elif err_delay is not None:
                    err_attempt += 1
                    self._sleep(err_delay)
                else:
                    delay = compute_backoff_s(
                        err_attempt,
                        self.config.timing.backoff_initial_s,
                        self.config.timing.backoff_max_s,
                    )
                    err_attempt += 1
                    self._sleep(delay)
        finally:
            self.request_stop()
            self.stop_dispatch_worker(timeout=5.0)
            self.router.stop_voice_worker(timeout=5.0)
            # Flush any buffered album items and metrics on graceful shutdown without losing data.
            with suppress(Exception):
                self.albums.flush_all(queue_fn=self.router.queue_items)
            self.metrics.flush()
            flush_logs_fn = getattr(self.transport, "flush_log_summaries", None)
            if callable(flush_logs_fn):
                with suppress(Exception):
                    flush_logs_fn(force=True)
            with suppress(Exception):
                self.presence.sync_short_description(
                    self.transport,
                    force_offline=True,
                    timeout=self.config.timing.health_api_timeout_s,
                )
            close_fn = getattr(self.transport, "close", None)
            if callable(close_fn):
                with suppress(Exception):
                    close_fn()


def run_daemon(config: BridgeConfig | None = None) -> None:
    """Instantiate and run the production ListenerDaemon."""
    cfg = config or BridgeConfig.from_env(cli_mode=False)
    daemon = ListenerDaemon(cfg)
    daemon.run_forever()
