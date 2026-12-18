"""Zero-token reminder command handlers (`/later`, `/remind`, `/reminders`)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from telegram_bridge.domain.commands_registry import CommandContext, CommandRegistry, format_clock
from telegram_bridge.domain.reminders import parse_when
from telegram_bridge.errors import ValidationError
from telegram_bridge.models import InboxItem
from telegram_bridge.presentation.i18n import bidi_ltr, t
from telegram_bridge.tz import resolve_owner_timezone


class ReminderCommands:
    """Handles `/later`, `/remind`, and `/reminders` using strict owner timezone."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx

    def register(self, registry: CommandRegistry) -> None:
        registry.register(("/later", "/remind"), group="reminders", handler=self._cmd_remind)
        registry.register(("/reminders",), group="reminders", handler=self._cmd_list)

    def _cmd_remind(
        self, msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        settings = self.ctx.store.get_settings()
        _, tz_name, tz_err = resolve_owner_timezone(settings, self.ctx.config.timezone)
        if tz_err is not None and tz_name == "UNSET":
            raise ValidationError(tz_err)
        ts, rest = parse_when(args, tz=tz_name)
        if ts is not None and rest:
            self.ctx.reminders.add(ts, rest, msg.get("message_id"), created_tz=tz_name)
            when = bidi_ltr(format_clock(ts, settings, self.ctx.config.timezone, "%H:%M"))
            self.ctx.send_local(chat_id, t("reminder.registered_at", lang, when=when))
        else:
            self.ctx.send_local(chat_id, t("reminder.usage", lang))
        return []

    def _cmd_list(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        pending = self.ctx.reminders.list_pending()
        if not pending:
            self.ctx.send_local(chat_id, t("reminder.empty", lang))
            return []
        settings = self.ctx.store.get_settings()
        rows = []
        for rec in pending:
            when = bidi_ltr(
                format_clock(float(rec["ts"]), settings, self.ctx.config.timezone, "%m/%d %H:%M")
            )
            rows.append(
                [
                    {"text": f"⏰ {when} {str(rec.get('text') or '')[:30]}", "data": "noop"},
                    {"text": "❌", "data": f"rem:del:{rec['id']}"},
                ]
            )
        self.ctx.send_local(chat_id, t("reminder.title", lang), buttons=rows)
        return []
