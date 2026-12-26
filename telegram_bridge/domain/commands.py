"""Zero-token local command router facade delegating to registered command groups."""

from __future__ import annotations

import html
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from telegram_bridge.config import BridgeConfig
from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.backup import BackupService
from telegram_bridge.domain.commands_backup import BackupCommands
from telegram_bridge.domain.commands_digest import DigestCommands
from telegram_bridge.domain.commands_history import HistoryCommands
from telegram_bridge.domain.commands_modes import ModeCommands
from telegram_bridge.domain.commands_registry import (
    CommandContext,
    CommandRegistry,
    _as_map,
    message_to_item,
    normalize_persian,
    suggest_command,
)
from telegram_bridge.domain.commands_reminders import ReminderCommands
from telegram_bridge.domain.commands_settings import SettingsCommands
from telegram_bridge.domain.commands_status import StatusCommands
from telegram_bridge.domain.commands_update import UpdateCommands
from telegram_bridge.domain.digest import DigestService
from telegram_bridge.domain.heartbeat import HeartbeatService
from telegram_bridge.domain.language import LanguageService
from telegram_bridge.domain.muse_continuity import MuseContinuityService
from telegram_bridge.domain.presence import PresenceService
from telegram_bridge.domain.prompt_library import find_prompt_by_shortcut
from telegram_bridge.domain.reminders import ReminderService
from telegram_bridge.domain.scheduler import ScheduleService
from telegram_bridge.domain.security import SecretGuard
from telegram_bridge.domain.semantic_search import LocalSemanticIndex
from telegram_bridge.domain.thinking import ThinkingManager
from telegram_bridge.domain.topic_projects import TopicProjectService
from telegram_bridge.errors import (
    FutureSchemaError,
    StateError,
    ValidationError,
    classify_exception,
)
from telegram_bridge.logging_utils import correlation_scope, get_logger, log_event
from telegram_bridge.models import ButtonRows, InboxItem
from telegram_bridge.presentation.error_ui import format_user_error
from telegram_bridge.presentation.html_render import strip_html
from telegram_bridge.presentation.i18n import COMMAND_CATALOG, bidi_ltr, t
from telegram_bridge.presentation.keyboards import build_keyboard
from telegram_bridge.state.metrics import MetricsStore
from telegram_bridge.state.store import StateStore
from telegram_bridge.transport.protocol import ApiResponse, TelegramTransport

_LOGGER = get_logger("telegram_bridge.commands")

__all__ = ["PRIVATE_ONLY_COMMANDS", "CommandHandler", "message_to_item", "normalize_persian"]

PRIVATE_ONLY_COMMANDS: frozenset[str] = frozenset(
    {
        "/history",
        "/export",
        "/backup",
        "/find",
        "/saved",
        "/bookmark",
        "/save",
        "/prompts",
        "/files",
        "/panel",
        "/status",
        "/queue",
        "/dashboard",
        "/diag",
        "/doctor",
        "/settings",
        "/heartbeat",
        "/awake",
        "/update",
        "/language",
        "/timezone",
        "/verbose",
        "/voice",
        "/test",
        "/later",
        "/remind",
        "/reminders",
        "/schedule",
        "/schedules",
        "/digest",
        "/muse",
        "/topic",
        "/topics",
        "/new",
        "/undo",
        "/privacy",
    }
)


class CommandHandler:
    """Executes all zero-token local commands without waking a Muse worker."""

    def __init__(
        self,
        config: BridgeConfig,
        store: StateStore,
        transport: TelegramTransport,
        reminders: ReminderService,
        approvals: ApprovalService,
        thinking: ThinkingManager,
        language: LanguageService | None = None,
        *,
        start_ts: float | None = None,
        last_error_getter: Callable[[], str] | None = None,
        send_media_fn: Callable[..., ApiResponse] | None = None,
        metrics: MetricsStore | None = None,
        heartbeat: HeartbeatService | None = None,
        presence: PresenceService | None = None,
        updater: Any = None,
        digest: DigestService | None = None,
        topic_projects: TopicProjectService | None = None,
        muse_continuity: MuseContinuityService | None = None,
        scheduler: ScheduleService | None = None,
        semantic_index: LocalSemanticIndex | None = None,
        backup: BackupService | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.transport = transport
        self.reminders = reminders
        self.approvals = approvals
        self.thinking = thinking
        self.language = language or LanguageService(store)
        self.start_ts = start_ts if start_ts is not None else time.time()
        self._get_last_error = last_error_getter or (lambda: "")
        self._send_media_fn = send_media_fn

        self.metrics = metrics or MetricsStore(store)
        self.presence = presence or PresenceService(config, store)
        self.heartbeat = heartbeat or HeartbeatService(
            config,
            store,
            reminders=reminders,
            approvals=approvals,
            metrics=self.metrics,
        )
        self.digest = digest or DigestService(
            config,
            store,
            reminders,
            heartbeat=self.heartbeat,
            presence=self.presence,
        )
        self.scheduler = scheduler or ScheduleService(
            config,
            store,
            heartbeat=self.heartbeat,
            presence=self.presence,
            secret_guard=thinking.streamer.secret_guard,
        )
        self.semantic_index = semantic_index or LocalSemanticIndex(
            store, secret_guard=thinking.streamer.secret_guard
        )
        self.topic_projects = topic_projects or TopicProjectService(
            config,
            store,
            transport,
            secret_guard=thinking.streamer.secret_guard,
        )
        self.muse_continuity = muse_continuity or MuseContinuityService(
            config,
            store,
            transport,
            secret_guard=thinking.streamer.secret_guard,
        )
        self.backup = backup or BackupService(
            config,
            store,
            transport,
            self.language,
            self.send_local,
            send_media_fn=send_media_fn,
            secret_guard=thinking.streamer.secret_guard,
        )
        self.ctx = CommandContext(
            config=config,
            store=store,
            transport=transport,
            reminders=reminders,
            digest=self.digest,
            topic_projects=self.topic_projects,
            muse_continuity=self.muse_continuity,
            approvals=approvals,
            thinking=thinking,
            language=self.language,
            start_ts=self.start_ts,
            get_last_error=self._get_last_error,
            send_media_fn=send_media_fn,
            send_local=self.send_local,
            metrics=self.metrics,
            heartbeat=self.heartbeat,
            presence=self.presence,
            updater=updater,
            scheduler=self.scheduler,
            semantic_index=self.semantic_index,
            backup=self.backup,
        )
        self.updater = updater
        self.registry = CommandRegistry()
        self.status_cmds = StatusCommands(self.ctx)
        self.history_cmds = HistoryCommands(self.ctx)
        self.settings_cmds = SettingsCommands(self.ctx)
        self.reminder_cmds = ReminderCommands(self.ctx)
        self.digest_cmds = DigestCommands(self.ctx)
        self.mode_cmds = ModeCommands(self.ctx)
        self.update_cmds = UpdateCommands(self.ctx)
        self.backup_cmds = BackupCommands(self.ctx)

        for group in (
            self.status_cmds,
            self.history_cmds,
            self.settings_cmds,
            self.reminder_cmds,
            self.digest_cmds,
            self.mode_cmds,
            self.update_cmds,
            self.backup_cmds,
        ):
            group.register(self.registry)

    def _lang(self) -> str:
        return self.language.resolve()

    def _is_private_owner_chat(self, chat_id: int | str, chat_type: str | None) -> bool:
        if not self.config.is_owner_configured:
            return False
        if chat_type != "private":
            return False
        return not isinstance(chat_id, bool) and str(chat_id) == str(self.config.owner_id)

    def send_local(
        self,
        chat_id: int | str,
        text: str,
        *,
        buttons: Sequence[Sequence[Mapping[str, Any]]] | None = None,
        reply_to: int | str | None = None,
        thread_id: int | None = None,
        silent: bool = True,
        disable_notification: bool | None = None,
        timeout: int | None = None,
    ) -> ApiResponse:
        """Send an internal listener HTML message with plain-text and thread fallbacks."""
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if (
            isinstance(thread_id, int)
            and not isinstance(thread_id, bool)
            and thread_id > 0
            and str(chat_id) == str(self.config.owner_id)
        ):
            payload["message_thread_id"] = thread_id
        if buttons is not None:
            payload["reply_markup"] = build_keyboard(buttons, limits=self.config.limits)
        if reply_to is not None:
            payload["reply_parameters"] = {
                "message_id": int(reply_to),
                "allow_sending_without_reply": True,
            }
        if disable_notification is not None:
            payload["disable_notification"] = disable_notification
        elif silent:
            payload["disable_notification"] = True

        res = self.transport.call("sendMessage", payload, timeout=timeout, no_log=True)
        if not res.get("ok") and "can't parse entities" in str(res.get("description") or ""):
            payload.pop("parse_mode", None)
            payload["text"] = strip_html(text)
            res = self.transport.call("sendMessage", payload, timeout=timeout, no_log=True)
            res["fallback_plain"] = True
        if (
            not res.get("ok")
            and "message_thread_id" in payload
            and "message thread not found" in str(res.get("description") or "").lower()
        ):
            payload.pop("message_thread_id", None)
            res = self.transport.call("sendMessage", payload, timeout=timeout, no_log=True)
            res["thread_fallback"] = True
        return res

    def mode_prompt(self, chat_id: int | str, mode: str, label: str) -> list[InboxItem]:
        return self.mode_cmds.mode_prompt(chat_id, mode, label)

    def expire_mode_prompts(self, now: float | None = None) -> int:
        return self.mode_cmds.expire_mode_prompts(now=now)

    def stop_flow(self, chat_id: int | str, key: str | None) -> None:
        self.mode_cmds.stop_flow(chat_id, key)

    def status_text(self) -> str:
        return self.status_cmds.status_text()

    def panel_text(self) -> str:
        return self.status_cmds.panel_text()

    def diag_text(self) -> str:
        return self.status_cmds.diag_text()

    def doctor_text(self) -> str:
        return self.status_cmds.doctor_text()

    def heartbeat_text(self) -> str:
        return self.status_cmds.heartbeat_text()

    def export_history(self, thread_id: int | str | None) -> Path:
        return self.history_cmds.export_history(thread_id)

    def find_history(self, chat_id: int | str, query: str) -> None:
        self.history_cmds.find_history(chat_id, query)

    def run_self_test(self, chat_id: int | str) -> list[tuple[str, bool]]:
        return self.status_cmds.run_self_test(chat_id)

    def handle(self, message: Mapping[str, Any], text: str) -> list[InboxItem]:
        """Dispatch a slash command through the registry."""
        chat = _as_map(message.get("chat"))
        chat_id = chat.get("id", self.config.owner_id)
        chat_type = chat.get("type")
        parts = text.split(None, 1)
        cmd = parts[0].split("@")[0].lower()
        args = parts[1] if len(parts) > 1 else ""
        lang = self._lang()
        msg_id = message.get("message_id")

        with correlation_scope(chat_id, msg_id):
            spec = self.registry.get(cmd)
            if spec is not None:
                if cmd in PRIVATE_ONLY_COMMANDS and not self._is_private_owner_chat(
                    chat_id, str(chat_type) if chat_type is not None else None
                ):
                    log_event(
                        _LOGGER,
                        logging.WARNING,
                        "private_surface_blocked",
                        surface="command",
                        command=cmd,
                        chat_id=chat_id,
                        chat_type=str(chat_type or ""),
                    )
                    self.send_local(
                        chat_id,
                        t("security.private_only", lang),
                        reply_to=msg_id,
                    )
                    return []
                log_event(_LOGGER, logging.INFO, "command_handled", command=cmd, group=spec.group)
                try:
                    return spec.handler(message, chat_id, args, lang)
                except FutureSchemaError:
                    raise
                except (ValidationError, StateError) as exc:
                    err_cls = classify_exception(exc)
                    log_event(
                        _LOGGER,
                        logging.WARNING,
                        "api_error",
                        method=cmd,
                        error_class=err_cls.value,
                        error=str(exc),
                    )
                    body, btns = format_user_error(err_cls, lang, message_safe=True)
                    self.send_local(chat_id, body, buttons=btns)
                    return []

            is_private = self._is_private_owner_chat(
                chat_id, str(chat_type) if chat_type is not None else None
            )
            if is_private:
                shortcut_rec = find_prompt_by_shortcut(
                    self.store.read_list(self.store.paths.prompts), cmd
                )
                if shortcut_rec is not None:
                    sc_text = str(shortcut_rec.get("text") or "")
                    sc_name = str(shortcut_rec.get("name") or cmd.lstrip("/"))
                    if SecretGuard().contains_secret(sc_text):
                        self.send_local(chat_id, t("secret.manual_delete", lang))
                        return []
                    full_text = f"{sc_text}\n\n{args.strip()}" if args.strip() else sc_text
                    raw_tid = message.get("message_thread_id")
                    tid = (
                        raw_tid
                        if isinstance(raw_tid, int)
                        and not isinstance(raw_tid, bool)
                        and raw_tid > 0
                        else None
                    )
                    log_event(
                        _LOGGER,
                        logging.INFO,
                        "prompt_shortcut_used",
                        shortcut=str(shortcut_rec.get("shortcut") or cmd.lstrip("/")),
                    )
                    self.send_local(
                        chat_id,
                        t("prompts.shortcut_used", lang, name=html.escape(sc_name)),
                        thread_id=tid,
                    )
                    return [
                        {
                            "type": None,
                            "chat_id": chat_id,
                            "message_id": msg_id,
                            "message_thread_id": tid,
                            "text": full_text,
                            "template": sc_name,
                            "thinking": "bubble",
                        }
                    ]
            log_event(_LOGGER, logging.INFO, "command_handled", command=cmd, group="unknown")
            reply_to = msg_id if str(chat_id) != str(self.config.owner_id) else None
            alias_map: dict[str, str] = {}
            for meta in COMMAND_CATALOG:
                alias_map[meta.name] = meta.name
                for alias in meta.aliases:
                    alias_map[alias] = meta.name
            suggestion = suggest_command(cmd, alias_map)
            sug_btns: ButtonRows = []
            if suggestion is not None and (
                is_private or f"/{suggestion}" not in PRIVATE_ONLY_COMMANDS
            ):
                sug_disp = bidi_ltr(f"/{suggestion}") if lang == "fa" else f"/{suggestion}"
                text_out = t("cmd.unknown_suggest", lang, suggestion=sug_disp)
                sug_btns.append(
                    [
                        {
                            "text": t("cmd.unknown.btn.try", lang, cmd=f"/{suggestion}"),
                            "data": f"cmd:{suggestion}",
                        }
                    ]
                )
            else:
                text_out = t("cmd.unknown", lang)
            sug_btns.append([{"text": t("cmd.unknown.btn.help", lang), "data": "cmd:help"}])
            self.send_local(chat_id, text_out, buttons=sug_btns, reply_to=reply_to)
            return []
