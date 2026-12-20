"""Settings, language, and owner timezone zero-token command handlers."""

from __future__ import annotations

import html
import logging
import time
from collections.abc import Mapping
from typing import Any

from telegram_bridge.config import (
    STATUS_VERBOSITY_LEVELS,
    normalize_status_verbosity,
)
from telegram_bridge.domain.commands_registry import CommandContext, CommandRegistry
from telegram_bridge.domain.voice import check_voice_delivery_ready
from telegram_bridge.errors import ValidationError
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.models import InboxItem
from telegram_bridge.presentation.i18n import (
    LANGUAGE_MODES,
    bidi_ltr,
    format_language_mode_label,
    t,
)
from telegram_bridge.presentation.keyboards import (
    build_language_buttons,
    build_settings_buttons,
    build_verbosity_buttons,
)
from telegram_bridge.tz import format_local_time, resolve_owner_timezone, validate_timezone

_LOGGER = get_logger("telegram_bridge.settings")


class SettingsCommands:
    """Handles `/settings`, `/language`, and `/timezone`."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx

    def register(self, registry: CommandRegistry) -> None:
        registry.register(("/settings",), group="settings", handler=self._cmd_settings)
        registry.register(("/language",), group="settings", handler=self._cmd_language)
        registry.register(("/timezone",), group="settings", handler=self._cmd_timezone)
        registry.register(("/verbose",), group="settings", handler=self._cmd_verbose)
        registry.register(("/voice",), group="settings", handler=self._cmd_voice)

    def _cmd_settings(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        cur_settings = self.ctx.store.get_settings()
        self.ctx.send_local(
            chat_id,
            t("settings.title", lang),
            buttons=build_settings_buttons(
                cur_settings,
                lang,
                detected_lang=self.ctx.language.detected(),
            ),
        )
        return []

    def _cmd_language(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        arg_val = args.strip().lower()
        if arg_val:
            if arg_val in LANGUAGE_MODES:
                new_mode, new_lang = self.ctx.language.set_mode(arg_val)
                label = format_language_mode_label(new_mode, new_lang, self.ctx.language.detected())
                self.ctx.send_local(chat_id, t("language.updated", new_lang, value=label))
            else:
                self.ctx.send_local(chat_id, t("language.usage", lang))
            return []
        cur_mode = self.ctx.language.mode()
        cur_label = format_language_mode_label(cur_mode, lang, self.ctx.language.detected())
        self.ctx.send_local(
            chat_id,
            t("language.title", lang, current=cur_label),
            buttons=build_language_buttons(cur_mode, lang),
        )
        return []

    def _cmd_timezone(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        now = time.time()
        settings = self.ctx.store.get_settings()
        zone, cur_tz, _ = resolve_owner_timezone(settings, self.ctx.config.timezone)
        candidate = args.strip()
        if not candidate:
            self.ctx.send_local(
                chat_id,
                t(
                    "tz.current",
                    lang,
                    tz=bidi_ltr(html.escape(cur_tz)),
                    local_time=bidi_ltr(format_local_time(now, zone, "%Y-%m-%d %H:%M")),
                )
                + "\n\n"
                + t("tz.usage", lang),
            )
            return []
        try:
            validate_timezone(candidate)
            self.ctx.store.update_settings({"timezone": candidate})
            log_event(_LOGGER, logging.INFO, "timezone_updated", timezone=candidate)
            self.ctx.send_local(
                chat_id,
                t(
                    "tz.updated",
                    lang,
                    tz=bidi_ltr(html.escape(candidate)),
                    local_time=bidi_ltr(format_local_time(now, candidate, "%Y-%m-%d %H:%M")),
                ),
            )
        except ValidationError:
            self.ctx.send_local(
                chat_id,
                t(
                    "tz.invalid",
                    lang,
                    tz=bidi_ltr(html.escape(candidate)),
                    current=bidi_ltr(html.escape(cur_tz)),
                ),
            )
        return []

    def _cmd_verbose(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        arg = args.strip().lower()
        if arg:
            if arg in (*STATUS_VERBOSITY_LEVELS, "off"):
                chosen = normalize_status_verbosity(arg)
                self.ctx.store.update_settings({"status_verbosity": chosen})
                label = t(f"settings.verbosity.{chosen}", lang)
                self.ctx.send_local(chat_id, t("verbose.updated", lang, value=label))
            else:
                self.ctx.send_local(chat_id, t("verbose.usage", lang))
            return []
        cur = normalize_status_verbosity(
            self.ctx.store.get_settings().get("status_verbosity", "normal")
        )
        cur_label = t(f"settings.verbosity.{cur}", lang)
        self.ctx.send_local(
            chat_id,
            t("verbose.title", lang, current=cur_label),
            buttons=build_verbosity_buttons(cur, lang),
        )
        return []

    def _cmd_voice(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        arg = args.strip().lower()
        settings = self.ctx.store.get_settings()
        locked = bool(settings.get("voice_lock", True))
        ready, reason = check_voice_delivery_ready(
            self.ctx.config, self.ctx.store, self.ctx.transport
        )
        if arg in ("off", "lock"):
            self.ctx.store.update_settings({"voice_lock": True})
            self.ctx.send_local(chat_id, t("voice.locked_set", lang))
            return []
        if arg in ("on", "unlock"):
            if not ready:
                self.ctx.store.update_settings({"voice_lock": True})
                self.ctx.send_local(
                    chat_id,
                    t("voice.unlock_failed", lang, reason=bidi_ltr(html.escape(reason))),
                )
                return []
            self.ctx.store.update_settings({"voice_lock": False})
            self.ctx.send_local(chat_id, t("voice.unlocked", lang))
            return []
        if arg and arg != "status":
            self.ctx.send_local(chat_id, t("voice.usage", lang))
            return []
        state_key = "voice.state.locked" if locked else "voice.state.unlocked"
        ready_key = "voice.ready.yes" if ready else "voice.ready.no"
        self.ctx.send_local(
            chat_id,
            t(
                "voice.status",
                lang,
                state=t(state_key, lang),
                ready=t(ready_key, lang, reason=bidi_ltr(html.escape(reason))),
            ),
        )
        return []
