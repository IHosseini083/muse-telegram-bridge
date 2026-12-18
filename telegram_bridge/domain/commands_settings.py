"""Settings and language zero-token command handlers."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from telegram_bridge.domain.commands_registry import CommandContext, CommandRegistry
from telegram_bridge.presentation.i18n import (
    LANGUAGE_MODES,
    format_language_mode_label,
    t,
)
from telegram_bridge.presentation.keyboards import build_language_buttons, build_settings_buttons


class SettingsCommands:
    """Handles `/settings` and `/language`."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx

    def register(self, registry: CommandRegistry) -> None:
        registry.register(("/settings",), group="settings", handler=self._cmd_settings)
        registry.register(("/language",), group="settings", handler=self._cmd_language)

    def _cmd_settings(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[dict[str, Any]]:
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
    ) -> list[dict[str, Any]]:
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
