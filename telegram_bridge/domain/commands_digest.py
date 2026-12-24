"""Zero-token `/digest` command handler for morning briefs and deadline nudges."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from telegram_bridge.config import (
    DEFAULT_DIGEST_MAX_PER_DAY,
    DEFAULT_DIGEST_NUDGE_MIN,
    DEFAULT_DIGEST_TIME,
    normalize_digest_max_per_day,
    normalize_digest_nudge_min,
    normalize_digest_time,
)
from telegram_bridge.domain.commands_registry import CommandContext, CommandRegistry
from telegram_bridge.models import InboxItem
from telegram_bridge.presentation.i18n import t

_PERSIAN_ARABIC_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


class DigestCommands:
    """Handles `/digest [status|on|off|now|time HH:MM|nudge min|cap n]`."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx

    def register(self, registry: CommandRegistry) -> None:
        registry.register(("/digest",), group="reminders", handler=self._cmd_digest)

    def _cmd_digest(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        stripped = args.strip()
        if not stripped or stripped.lower() == "status":
            body, buttons = self.ctx.digest.render_settings_panel(lang)
            self.ctx.send_local(chat_id, body, buttons=buttons)
            return []

        parts = stripped.split()
        sub = parts[0].lower()
        if sub in ("on", "enable") and len(parts) == 1:
            self.ctx.store.update_settings({"digest_enabled": True})
            body, buttons = self.ctx.digest.render_settings_panel(lang)
            self.ctx.send_local(chat_id, body, buttons=buttons)
            return []
        if sub in ("off", "disable") and len(parts) == 1:
            self.ctx.store.update_settings({"digest_enabled": False})
            body, buttons = self.ctx.digest.render_settings_panel(lang)
            self.ctx.send_local(chat_id, body, buttons=buttons)
            return []
        if sub == "now" and len(parts) == 1:
            body, buttons = self.ctx.digest.render_morning_brief(lang, preview=True)
            self.ctx.send_local(chat_id, body, buttons=buttons)
            return []
        if sub == "time" and len(parts) == 2:
            cleaned = parts[1].strip().translate(_PERSIAN_ARABIC_DIGITS)
            segs = cleaned.split(":", 1)
            if (
                len(segs) != 2
                or not (segs[0].isdigit() and segs[1].isdigit())
                or not (0 <= int(segs[0]) <= 23 and 0 <= int(segs[1]) <= 59)
            ):
                self.ctx.send_local(chat_id, t("digest.usage", lang))
                return []
            val = normalize_digest_time(cleaned)
            self.ctx.store.update_settings({"digest_time": val})
            body, buttons = self.ctx.digest.render_settings_panel(lang)
            self.ctx.send_local(chat_id, body, buttons=buttons)
            return []
        if sub == "nudge" and len(parts) == 2:
            cleaned = parts[1].strip().translate(_PERSIAN_ARABIC_DIGITS)
            if not cleaned.isdigit():
                self.ctx.send_local(chat_id, t("digest.usage", lang))
                return []
            val_int = normalize_digest_nudge_min(cleaned)
            self.ctx.store.update_settings({"digest_nudge_min": val_int})
            body, buttons = self.ctx.digest.render_settings_panel(lang)
            self.ctx.send_local(chat_id, body, buttons=buttons)
            return []
        if sub == "cap" and len(parts) == 2:
            cleaned = parts[1].strip().translate(_PERSIAN_ARABIC_DIGITS)
            if not cleaned.isdigit():
                self.ctx.send_local(chat_id, t("digest.usage", lang))
                return []
            cap_int = normalize_digest_max_per_day(cleaned)
            self.ctx.store.update_settings({"digest_max_per_day": cap_int})
            body, buttons = self.ctx.digest.render_settings_panel(lang)
            self.ctx.send_local(chat_id, body, buttons=buttons)
            return []

        _ = (DEFAULT_DIGEST_TIME, DEFAULT_DIGEST_NUDGE_MIN, DEFAULT_DIGEST_MAX_PER_DAY)
        self.ctx.send_local(chat_id, t("digest.usage", lang))
        return []
