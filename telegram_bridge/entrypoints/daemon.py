"""Always-on Telegram listener daemon (sole getUpdates consumer)."""

from __future__ import annotations

import logging
import os
import signal
import socket
import threading
import time
from contextlib import suppress
from typing import Any

from telegram_bridge.config import ALLOWED_UPDATES, BridgeConfig
from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.callbacks import CallbackHandler
from telegram_bridge.domain.commands import CommandHandler
from telegram_bridge.domain.heartbeat import HeartbeatService
from telegram_bridge.domain.language import LanguageService
from telegram_bridge.domain.reminders import ReminderService
from telegram_bridge.domain.router import AlbumCollector, UpdateRouter
from telegram_bridge.domain.security import OwnerFirewall, SecretGuard
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.entrypoints.gateway import TelegramGateway
from telegram_bridge.errors import classify_exception
from telegram_bridge.logging_utils import (
    PollSuppressionTracker,
    configure_logging,
    get_logger,
    log_event,
    scrub_secrets,
)
from telegram_bridge.presentation.i18n import t
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.client import TelegramClient
from telegram_bridge.transport.protocol import TelegramTransport

_LOGGER = get_logger("telegram_bridge.daemon")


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
    ) -> None:
        self.config = config
        self.store = store or StateStore(config)
        self.metrics = MetricsStore(self.store)
        self.transport: TelegramTransport = transport or TelegramClient(
            config, self.store, metrics=self.metrics
        )
        self._sleep = sleep_fn
        self.start_ts = time.time()
        self._last_error = ""
        self._last_error_class = ""
        self._stop_event = threading.Event()
        self._last_rotate_ts = 0.0
        self._last_typing_ts = 0.0
        self._poll_tracker = PollSuppressionTracker()

        self.firewall = OwnerFirewall(config)
        self.secret_guard = SecretGuard()
        self.language = LanguageService(self.store)
        self.reminders = ReminderService(config, self.store)
        self.approvals = ApprovalService(config, self.store)
        self.heartbeat = HeartbeatService(
            config,
            self.store,
            reminders=self.reminders,
            approvals=self.approvals,
            metrics=self.metrics,
        )
        self.thinking = ThinkingManager(config, self.store, self.transport)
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
        )

    @property
    def last_error(self) -> str:
        return self._last_error

    def set_last_error(self, message: str, *, error_class: str = "") -> None:
        self._last_error = scrub_secrets(message)[:200]
        if error_class:
            self._last_error_class = error_class

    def wake_check(self, now: float | None = None) -> bool:
        """Detect VM sleep/wake via loop.heartbeat mtime (NOT listener.heartbeat).

        Silent wake by default: returns True ONLY if opt-in `wake_notice` is True and
        no inbox/resume items are pending. Never re-arms 12h dormancy without owner activity.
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
        if any(
            0 <= (sleep_start - start_ts) < self.config.timing.wake_resume_window_s
            for start_ts in pending.values()
        ):
            self.heartbeat.record_sleep_gap(gap, current_ts, reason="vm_wake_resume", inbox_depth=1)
            resume_item: dict[str, Any] = {
                "type": "resume",
                "chat_id": self.config.owner_id,
                "message_id": None,
                "text": "continue unfinished task",
                "queued_at": current_ts,
            }
            if self.heartbeat.is_dormant(current_ts):
                resume_item["queued_during_dormancy"] = True
            self.store.append_inbox_locked([resume_item])
            return False

        self.heartbeat.record_sleep_gap(gap, current_ts, reason="vm_wake", inbox_depth=0)
        return bool(self.store.get_settings().get("wake_notice", False))

    def health_tick(self, now: float | None = None) -> None:
        """Run one maintenance cycle: watchdog, approvals, modes, reminders, nudges, rotation."""
        current_ts = now if now is not None else time.time()
        hb_age = self.store.file_age(self.store.paths.loop_heartbeat, current_ts)
        if hb_age is not None and hb_age < self.config.timing.loop_hb_stale_s:
            sd_notify("WATCHDOG=1")
            self.store.touch_heartbeat(self.store.paths.listener_heartbeat, current_ts)

        self.approvals.expire(current_ts)
        self.commands.expire_mode_prompts(current_ts)
        self.reminders.tick(current_ts, self.commands.send_local)

        # Permission nudge (at most once per task when 60-900 s old and no CLI send since start).
        pending = self.store.read_pending()
        last_send = self.store.read_last_send()
        nudged_list = self.store.read_list(self.store.paths.nudged)
        nudged_set = {str(x) for x in nudged_list}
        newly_nudged: list[str] = []
        if newly_nudged_needed := [
            key
            for key, start_ts in pending.items()
            if self.config.timing.nudge_min_age_s
            <= (current_ts - start_ts)
            <= self.config.timing.nudge_max_age_s
            and last_send < start_ts
            and key not in nudged_set
        ]:
            ui_lang = self.language.resolve()
            for key in newly_nudged_needed:
                self.commands.send_local(self.config.owner_id, t("nudge.allow", ui_lang))
                newly_nudged.append(key)
        if newly_nudged:
            cap = self.config.limits.nudged_max_items
            self.store.update_list(
                self.store.paths.nudged,
                lambda cur: [*cur, *[k for k in newly_nudged if k not in cur]][-cap:],
            )

        if current_ts - self._last_rotate_ts > self.config.timing.rotate_interval_s:
            self._last_rotate_ts = current_ts
            self.store.rotate_all(current_ts)

        fresh = [
            k
            for k, start_ts in pending.items()
            if current_ts - start_ts < self.config.timing.pending_fresh_s
        ]
        if fresh and current_ts - self._last_typing_ts >= self.config.timing.typing_interval_s:
            self._last_typing_ts = current_ts
            self.transport.call(
                "sendChatAction",
                {"chat_id": self.config.owner_id, "action": "typing"},
            )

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
        self.store.touch_heartbeat(self.store.paths.loop_heartbeat)
        timeout = (
            0
            if notice_due
            else (
                self.config.timing.poll_album_timeout_s
                if self.albums.has_pending
                else self.config.timing.poll_timeout_s
            )
        )
        current_offset = self.store.read_offset()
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
        if not resp.get("ok"):
            desc = str(resp.get("description") or "getUpdates failed")
            code = resp.get("error_code")
            err_class = str(resp.get("error_class") or "")
            self.set_last_error(f"getUpdates ({code}): {desc}", error_class=err_class)
            if code == 401:
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "api_error",
                    method="getUpdates",
                    error_class="auth",
                    error_code=401,
                )
                return notice_due, self.config.timing.auth_error_sleep_s
            if code == 409:
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "api_error",
                    method="getUpdates",
                    error_class="conflict",
                    error_code=409,
                )
                return notice_due, self.config.timing.conflict_error_sleep_s
            params = resp.get("parameters")
            if code == 429 and isinstance(params, dict) and params.get("retry_after") is not None:
                delay = max(
                    1.0,
                    min(float(params["retry_after"]), self.config.timing.backoff_max_s),
                )
                return notice_due, delay
            log_event(
                _LOGGER,
                logging.WARNING,
                "api_error",
                method="getUpdates",
                error_class=err_class or "unknown",
                error_code=code,
                description=desc,
            )
            return notice_due, None

        raw_updates = resp.get("result")
        updates = raw_updates if isinstance(raw_updates, list) else []
        if not updates:
            suppressed = self._poll_tracker.record_empty_poll()
            if suppressed is not None:
                log_event(_LOGGER, logging.DEBUG, "poll_suppressed", empty_polls=suppressed)

        next_notice_due = notice_due
        if notice_due:
            next_notice_due = False
            owner_updates = [
                u
                for u in updates
                if isinstance(u, dict)
                and self.firewall.is_owner(self.firewall.extract_sender(u)[0])
            ]
            if not owner_updates:
                self.commands.send_local(
                    self.config.owner_id, t("wake.notice", self.language.resolve())
                )

        items: list[dict[str, Any]] = []
        processed_uids: list[int] = []
        max_uid: int | None = None
        for upd in updates:
            if not isinstance(upd, dict):
                continue
            uid = upd.get("update_id")
            if isinstance(uid, int):
                if current_offset > 0 and uid < current_offset:
                    continue
                if max_uid is None or uid > max_uid:
                    max_uid = uid
                if self.store.is_update_processed(uid):
                    log_event(_LOGGER, logging.INFO, "update_deduplicated", update_id=uid)
                    continue
                processed_uids.append(uid)
            try:
                items.extend(self.router.dispatch(upd))
            except Exception as exc:
                err_class = classify_exception(exc).value
                self.set_last_error(f"dispatch: {exc}", error_class=err_class)
                log_event(
                    _LOGGER,
                    logging.ERROR,
                    "dispatch_error",
                    update_id=uid,
                    error_class=err_class,
                    error=str(exc),
                    exc_info=True,
                )

        collected = self.albums.collect(items, time.time())
        self.router.queue_items(collected)

        for uid in processed_uids:
            self.store.mark_update_processed(uid)

        if max_uid is not None:
            self.store.write_offset(max_uid + 1)

        return next_notice_due, 0.0

    def request_stop(self) -> None:
        """Signal the daemon loop and background threads to exit gracefully."""
        self._stop_event.set()

    def run_forever(self) -> None:
        """Start background maintenance threads and run the sole getUpdates loop."""
        self.config.validate_runtime()
        self.store.ensure_dir()
        configure_logging(
            log_file=self.store.paths.bridge_log,
            max_bytes=self.config.limits.log_max_bytes,
            backup_count=self.config.limits.log_backup_count,
        )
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
            # Flush any buffered album items on graceful shutdown so nothing is lost.
            flushed = self.albums.flush_all()
            if flushed:
                self.router.queue_items(flushed)


def run_daemon(config: BridgeConfig | None = None) -> None:
    """Instantiate and run the production ListenerDaemon."""
    cfg = config or BridgeConfig.from_env(cli_mode=False)
    daemon = ListenerDaemon(cfg)
    daemon.run_forever()
