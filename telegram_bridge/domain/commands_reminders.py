"""Zero-token reminder command handlers (`/later`, `/remind`, `/reminders`)."""

from __future__ import annotations

import html
import time
from collections.abc import Mapping
from typing import Any

from telegram_bridge.domain.commands_registry import CommandContext, CommandRegistry, format_clock
from telegram_bridge.domain.reminders import format_reminder_when, parse_when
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
        zone, tz_name, tz_err = resolve_owner_timezone(settings, self.ctx.config.timezone)
        if tz_err is not None and tz_name == "UNSET":
            raise ValidationError(tz_err)
        raw_args = args.strip()
        if not raw_args:
            self.ctx.send_local(chat_id, t("reminder.usage", lang))
            return []
        now_ts = time.time()
        ts, rest = parse_when(raw_args, tz=tz_name, now_ts=now_ts)
        if ts is not None and rest:
            self.ctx.reminders.add(ts, rest, msg.get("message_id"), created_tz=tz_name)
            when = format_reminder_when(ts, now_ts, zone, lang)
            self.ctx.send_local(
                chat_id,
                t("reminder.registered_full", lang, when=when, text=html.escape(rest[:120])),
            )
        elif ts is not None:
            when = format_reminder_when(ts, now_ts, zone, lang)
            self.ctx.send_local(chat_id, t("reminder.missing_text", lang, when=when))
        else:
            bad = " ".join(raw_args.split()[:3])[:40]
            self.ctx.send_local(
                chat_id,
                t("reminder.parse_error", lang, bad=bidi_ltr(html.escape(bad))),
            )
        return []

    def _cmd_list(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        pending = self.ctx.reminders.list_pending()
        if not pending:
            self.ctx.send_local(chat_id, t("reminder.empty", lang))
            return []
        settings = self.ctx.store.get_settings()
        lines: list[str] = []
        rows = []
        for idx, rec in enumerate(pending, start=1):
            when = bidi_ltr(
                format_clock(float(rec["ts"]), settings, self.ctx.config.timezone, "%m/%d %H:%M")
            )
            full_text = str(rec.get("text") or "")
            short_clock = format_clock(
                float(rec["ts"]), settings, self.ctx.config.timezone, "%H:%M"
            )
            lines.append(f"{idx}. ⏰ {when} — {html.escape(full_text[:80])}")
            rows.append(
                [
                    {"text": f"⏰ {idx}. {bidi_ltr(short_clock)}", "data": "noop"},
                    {"text": "❌", "data": f"rem:del:{rec['id']}"},
                ]
            )
        body = t("reminder.title", lang) + "\n" + "\n".join(lines)
        self.ctx.send_local(chat_id, body, buttons=rows)
        return []
