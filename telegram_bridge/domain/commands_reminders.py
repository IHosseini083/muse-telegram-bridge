"""Zero-token reminder command handlers (`/later`, `/remind`, `/reminders`)."""

from __future__ import annotations

import html
import time
from collections.abc import Mapping
from typing import Any

from telegram_bridge.domain.commands_registry import CommandContext, CommandRegistry, format_clock
from telegram_bridge.domain.reminders import (
    VALID_RECURRENCES,
    format_reminder_when,
    parse_when_with_recurrence,
)
from telegram_bridge.errors import ValidationError
from telegram_bridge.models import ButtonRows, InboxItem
from telegram_bridge.presentation.i18n import bidi_ltr, format_digits, t
from telegram_bridge.tz import resolve_owner_timezone


class ReminderCommands:
    """Handles `/later`, `/remind`, `/reminders`, and `/schedule` using strict owner timezone."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx

    def register(self, registry: CommandRegistry) -> None:
        registry.register(("/later", "/remind"), group="reminders", handler=self._cmd_remind)
        registry.register(("/reminders",), group="reminders", handler=self._cmd_list)
        registry.register(
            ("/schedule", "/schedules"), group="reminders", handler=self._cmd_schedule
        )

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

        parts = raw_args.split(None, 2)
        if parts[0].lower() == "edit" and len(parts) >= 3:
            target = parts[1].strip()
            new_val = parts[2].strip()
            rid = self._resolve_reminder_ref(target)
            if rid is None:
                self.ctx.send_local(chat_id, t("reminder.edit.not_found", lang))
                return []
            self.apply_edit_text(chat_id, rid, new_val, lang)
            return []

        now_ts = time.time()
        parsed = parse_when_with_recurrence(raw_args, tz=tz_name, now_ts=now_ts)
        if parsed.ts is not None and parsed.rest:
            self.ctx.reminders.add(
                parsed.ts,
                parsed.rest,
                msg.get("message_id"),
                created_tz=tz_name,
                recurrence=parsed.recurrence,
                recur_hour=parsed.hour,
                recur_minute=parsed.minute,
                recur_weekday=parsed.weekday,
            )
            when = format_reminder_when(parsed.ts, now_ts, zone, lang)
            if parsed.recurrence in VALID_RECURRENCES:
                recur_label = t(f"reminder.recur.{parsed.recurrence}", lang)
                self.ctx.send_local(
                    chat_id,
                    t(
                        "reminder.registered_recur",
                        lang,
                        recur=recur_label,
                        when=when,
                        text=html.escape(parsed.rest[:120]),
                    ),
                )
            else:
                self.ctx.send_local(
                    chat_id,
                    t(
                        "reminder.registered_full",
                        lang,
                        when=when,
                        text=html.escape(parsed.rest[:120]),
                    ),
                )
        elif parsed.ts is not None:
            when = format_reminder_when(parsed.ts, now_ts, zone, lang)
            self.ctx.send_local(chat_id, t("reminder.missing_text", lang, when=when))
        else:
            bad = " ".join(raw_args.split()[:3])[:40]
            self.ctx.send_local(
                chat_id,
                t("reminder.parse_error", lang, bad=bidi_ltr(html.escape(bad))),
            )
        return []

    def _resolve_reminder_ref(self, ref: str) -> str | None:
        pending = self.ctx.reminders.list_pending()
        if ref.isdigit():
            idx = int(ref)
            if 1 <= idx <= len(pending):
                return str(pending[idx - 1]["id"])
        for rec in pending:
            if str(rec.get("id")) == ref:
                return ref
        return None

    def apply_edit_text(self, chat_id: int | str, rid: str, raw_text: str, lang: str) -> bool:
        """Apply user-supplied schedule and/or text update to an active reminder."""
        cleaned = raw_text.strip()
        if not cleaned:
            self.ctx.send_local(chat_id, t("reminder.edit.not_found", lang))
            return False
        settings = self.ctx.store.get_settings()
        zone, tz_name, tz_err = resolve_owner_timezone(settings, self.ctx.config.timezone)
        if tz_err is not None and tz_name == "UNSET":
            raise ValidationError(tz_err)
        now_ts = time.time()
        parsed = parse_when_with_recurrence(
            cleaned, tz=tz_name, now_ts=now_ts, allow_bare_hour=False
        )
        if parsed.ts is not None:
            new_text = parsed.rest if parsed.rest else None
            if parsed.recurrence in VALID_RECURRENCES:
                updated = self.ctx.reminders.edit(
                    rid,
                    ts=parsed.ts,
                    text=new_text,
                    recurrence=parsed.recurrence,
                    recur_hour=parsed.hour,
                    recur_minute=parsed.minute,
                    recur_weekday=parsed.weekday,
                )
            else:
                updated = self.ctx.reminders.edit(
                    rid,
                    ts=parsed.ts,
                    text=new_text,
                    recurrence=None,
                )
        else:
            updated = self.ctx.reminders.edit(rid, text=cleaned[:200])

        if updated is None:
            self.ctx.send_local(chat_id, t("reminder.edit.not_found", lang))
            return False
        when = format_reminder_when(float(updated["ts"]), now_ts, zone, lang)
        safe_text = html.escape(str(updated.get("text") or "")[:120])
        recur = updated.get("recurrence")
        if recur in VALID_RECURRENCES:
            self.ctx.send_local(
                chat_id,
                t(
                    "reminder.edit.updated_recur",
                    lang,
                    recur=t(f"reminder.recur.{recur}", lang),
                    when=when,
                    text=safe_text,
                ),
            )
        else:
            self.ctx.send_local(
                chat_id,
                t("reminder.edit.updated", lang, when=when, text=safe_text),
            )
        return True

    def render_reminders_view(self, lang: str) -> tuple[str, ButtonRows | None]:
        """Render `/reminders` list with recurrence tags and edit/snooze/delete buttons."""
        pending = self.ctx.reminders.list_pending()
        if not pending:
            return t("reminder.empty", lang), None
        settings = self.ctx.store.get_settings()
        lines: list[str] = []
        rows: ButtonRows = []
        for idx, rec in enumerate(pending, start=1):
            when = bidi_ltr(
                format_clock(float(rec["ts"]), settings, self.ctx.config.timezone, "%m/%d %H:%M")
            )
            full_text = str(rec.get("text") or "")
            short_clock = format_clock(
                float(rec["ts"]), settings, self.ctx.config.timezone, "%H:%M"
            )
            recur = rec.get("recurrence")
            badge = (
                f" 🔁 {t(f'reminder.recur.{recur}', lang)}" if recur in VALID_RECURRENCES else ""
            )
            idx_s = format_digits(idx, lang)
            lines.append(f"{idx_s}. ⏰ {when}{badge} — {html.escape(full_text[:80])}")
            rid = str(rec["id"])
            rows.append(
                [
                    {"text": f"⏰ {idx_s}. {bidi_ltr(short_clock)}", "data": "noop"},
                    {"text": t("reminder.btn.edit", lang), "data": f"rem:edit:{rid}"},
                    {"text": "⏰", "data": f"rem:snz_menu:{rid}"},
                    {"text": "❌", "data": f"rem:del:{rid}"},
                ]
            )
        body = t("reminder.title", lang) + "\n" + "\n".join(lines)
        return body, rows

    def _cmd_list(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        body, rows = self.render_reminders_view(lang)
        self.ctx.send_local(chat_id, body, buttons=rows)
        return []

    def _cmd_schedule(
        self, msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        scheduler = self.ctx.scheduler
        if scheduler is None:
            return []
        raw_args = args.strip()
        if not raw_args:
            body, rows = scheduler.render_list_view(lang)
            self.ctx.send_local(chat_id, body, buttons=rows)
            return []

        parts = raw_args.split()
        head = parts[0].lower()
        if head in ("list", "ls"):
            body, rows = scheduler.render_list_view(lang)
            self.ctx.send_local(chat_id, body, buttons=rows)
            return []
        if head in ("cancel", "del", "rm") and len(parts) >= 2:
            jid = scheduler.resolve_ref(parts[1])
            if jid is None or not scheduler.cancel(jid):
                self.ctx.send_local(chat_id, t("schedule.not_found", lang))
                return []
            self.ctx.send_local(chat_id, t("schedule.cancelled", lang))
            return []
        if head in ("pause", "resume") and len(parts) >= 2:
            jid = scheduler.resolve_ref(parts[1])
            updated = scheduler.toggle_pause(jid) if jid is not None else None
            if updated is None:
                self.ctx.send_local(chat_id, t("schedule.not_found", lang))
                return []
            key = "schedule.paused" if updated.get("paused") else "schedule.resumed"
            self.ctx.send_local(chat_id, t(key, lang))
            return []
        if head == "snooze" and len(parts) >= 2:
            jid = scheduler.resolve_ref(parts[1])
            preset = parts[2].lower() if len(parts) >= 3 else "15"
            if preset not in ("15", "60", "tom"):
                self.ctx.send_local(chat_id, t("schedule.usage", lang))
                return []
            updated = scheduler.snooze(jid, preset) if jid is not None else None
            if updated is None:
                self.ctx.send_local(chat_id, t("schedule.not_found", lang))
                return []
            settings = self.ctx.store.get_settings()
            zone, _tz_name, _ = resolve_owner_timezone(settings, self.ctx.config.timezone)
            when = format_reminder_when(float(updated["next_ts"]), time.time(), zone, lang)
            self.ctx.send_local(chat_id, t("schedule.snoozed", lang, when=when))
            return []

        settings = self.ctx.store.get_settings()
        zone, tz_name, tz_err = resolve_owner_timezone(settings, self.ctx.config.timezone)
        if tz_err is not None and tz_name == "UNSET":
            raise ValidationError(tz_err)
        now_ts = time.time()
        parsed = parse_when_with_recurrence(raw_args, tz=tz_name, now_ts=now_ts)
        if parsed.ts is None:
            bad = " ".join(raw_args.split()[:3])[:40]
            self.ctx.send_local(
                chat_id,
                t("schedule.parse_error", lang, bad=bidi_ltr(html.escape(bad))),
            )
            return []
        if not parsed.rest:
            when = format_reminder_when(parsed.ts, now_ts, zone, lang)
            self.ctx.send_local(chat_id, t("schedule.missing_prompt", lang, when=when))
            return []

        raw_tid = msg.get("message_thread_id")
        tid = (
            int(raw_tid)
            if isinstance(raw_tid, int) and not isinstance(raw_tid, bool) and raw_tid > 0
            else None
        )
        created, err = scheduler.add(
            parsed.ts,
            parsed.rest,
            created_tz=tz_name,
            recurrence=parsed.recurrence,
            recur_hour=parsed.hour,
            recur_minute=parsed.minute,
            recur_weekday=parsed.weekday,
            thread_id=tid,
            now=now_ts,
        )
        if created is None:
            if err == "secret_blocked":
                self.ctx.send_local(chat_id, t("secret.manual_delete", lang))
            elif err == "limit_reached":
                self.ctx.send_local(chat_id, t("schedule.limit_reached", lang))
            else:
                self.ctx.send_local(chat_id, t("schedule.usage", lang))
            return []

        when = format_reminder_when(parsed.ts, now_ts, zone, lang)
        wake_note = t(scheduler.wake_honesty_key(now_ts), lang)
        safe_prompt = html.escape(parsed.rest[:120])
        if parsed.recurrence in VALID_RECURRENCES:
            msg_text = t(
                "schedule.created_recur",
                lang,
                recur=t(f"reminder.recur.{parsed.recurrence}", lang),
                when=when,
                prompt=safe_prompt,
            )
        else:
            msg_text = t("schedule.created", lang, when=when, prompt=safe_prompt)
        jid = str(created["id"])
        btns: ButtonRows = [
            [
                {"text": t("schedule.btn.list", lang), "data": "sch:list"},
                {"text": t("schedule.btn.cancel", lang), "data": f"sch:del:{jid}"},
            ]
        ]
        self.ctx.send_local(chat_id, f"{msg_text}\n{wake_note}", buttons=btns)
        return []
