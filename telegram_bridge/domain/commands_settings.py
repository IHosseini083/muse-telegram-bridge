"""Settings, language, and owner timezone zero-token command handlers."""

from __future__ import annotations

import html
import logging
import time
from collections.abc import Mapping
from typing import Any

from telegram_bridge.config import (
    DEFAULT_ARCHIVE_RETENTION_DAYS,
    DEFAULT_DEAD_LETTER_RETENTION_DAYS,
    DEFAULT_HISTORY_RETENTION_DAYS,
    STATUS_VERBOSITY_LEVELS,
    VOICE_REPLY_MODES,
    normalize_retention_days,
    normalize_status_verbosity,
)
from telegram_bridge.domain.commands_registry import CommandContext, CommandRegistry
from telegram_bridge.domain.voice import (
    check_voice_delivery_ready,
    is_voice_locked,
    resolve_voice_reply_mode,
)
from telegram_bridge.errors import ValidationError
from telegram_bridge.logging_utils import get_logger, log_event
from telegram_bridge.models import ButtonRows, InboxItem
from telegram_bridge.presentation.i18n import (
    LANGUAGE_MODES,
    bidi_ltr,
    format_language_mode_label,
    t,
)
from telegram_bridge.presentation.keyboards import (
    build_language_buttons,
    build_settings_buttons,
    build_timezone_buttons,
    build_verbosity_buttons,
    build_voice_buttons,
    render_settings_text,
)
from telegram_bridge.state.store import StateStore
from telegram_bridge.tz import format_local_time, resolve_owner_timezone, validate_timezone

_LOGGER = get_logger("telegram_bridge.settings")

_PRIVACY_RETENTION_PROFILES: tuple[tuple[int, int, int], ...] = (
    (7, 7, 7),
    (30, 14, 14),
    (90, 30, 30),
    (365, 90, 90),
)


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def render_privacy_view(
    store: StateStore,
    default_tz: str,
    lang: str,
    *,
    now: float | None = None,
) -> tuple[str, ButtonRows]:
    """Render localized `/privacy` retention summary and confirmation-gated purge buttons."""
    summary = store.privacy_summary(now=now)
    ret = summary["retention"]
    classes = summary["classes"]
    zone, _tz_name, _ = resolve_owner_timezone(store.get_settings(), default_tz)
    rows_text: list[str] = []
    for cls_name in ("history", "archive", "dead_letter", "dropped"):
        info = classes[cls_name]
        oldest_raw = info.get("oldest_ts")
        if isinstance(oldest_raw, (int, float)):
            oldest_str = bidi_ltr(format_local_time(float(oldest_raw), zone, "%Y-%m-%d"))
        else:
            oldest_str = t("privacy.oldest_none", lang)
        rows_text.append(
            t(
                "privacy.row",
                lang,
                label=t(f"privacy.class.{cls_name}", lang),
                count=bidi_ltr(str(info.get("count", 0))),
                size=bidi_ltr(_format_bytes(int(info.get("bytes", 0)))),
                oldest=oldest_str,
            )
        )
    text = t(
        "privacy.header",
        lang,
        retention=t(
            "privacy.retention_line",
            lang,
            history_days=ret["history_days"],
            archive_days=ret["archive_days"],
            dlq_days=ret["dead_letter_days"],
        ),
        rows="\n".join(rows_text),
    )
    buttons: ButtonRows = [
        [
            {"text": t("privacy.btn.purge_history", lang), "data": "priv:ask:history"},
            {"text": t("privacy.btn.purge_archive", lang), "data": "priv:ask:archive"},
        ],
        [
            {"text": t("privacy.btn.purge_dlq", lang), "data": "priv:ask:dead_letter"},
            {"text": t("privacy.btn.purge_dropped", lang), "data": "priv:ask:dropped"},
        ],
        [
            {"text": t("privacy.btn.purge_all", lang), "data": "priv:ask:all"},
            {"text": t("privacy.btn.cycle_ret", lang), "data": "priv:cycle"},
        ],
    ]
    return text, buttons


def next_retention_profile(settings: Mapping[str, Any]) -> dict[str, int]:
    """Advance retention days to the next preset `(history, archive, dead_letter)` profile."""
    cur_h = normalize_retention_days(
        settings.get("history_retention_days"), DEFAULT_HISTORY_RETENTION_DAYS
    )
    cur_a = normalize_retention_days(
        settings.get("archive_retention_days"), DEFAULT_ARCHIVE_RETENTION_DAYS
    )
    cur_d = normalize_retention_days(
        settings.get("dead_letter_retention_days"), DEFAULT_DEAD_LETTER_RETENTION_DAYS
    )
    cur_tuple = (cur_h, cur_a, cur_d)
    if cur_tuple in _PRIVACY_RETENTION_PROFILES:
        idx = (_PRIVACY_RETENTION_PROFILES.index(cur_tuple) + 1) % len(_PRIVACY_RETENTION_PROFILES)
    else:
        idx = 0
        for i, prof in enumerate(_PRIVACY_RETENTION_PROFILES):
            if prof[0] > cur_h:
                idx = i
                break
    nh, na, nd = _PRIVACY_RETENTION_PROFILES[idx]
    return {
        "history_retention_days": nh,
        "archive_retention_days": na,
        "dead_letter_retention_days": nd,
    }


class SettingsCommands:
    """Handles `/settings`, `/language`, `/timezone`, `/verbose`, `/voice`, and `/privacy`."""

    def __init__(self, ctx: CommandContext) -> None:
        self.ctx = ctx

    def register(self, registry: CommandRegistry) -> None:
        registry.register(("/settings",), group="settings", handler=self._cmd_settings)
        registry.register(("/language",), group="settings", handler=self._cmd_language)
        registry.register(("/timezone",), group="settings", handler=self._cmd_timezone)
        registry.register(("/verbose",), group="settings", handler=self._cmd_verbose)
        registry.register(("/voice",), group="settings", handler=self._cmd_voice)
        registry.register(("/privacy",), group="settings", handler=self._cmd_privacy)

    def _cmd_privacy(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        text, buttons = render_privacy_view(self.ctx.store, self.ctx.config.timezone, lang)
        self.ctx.send_local(chat_id, text, buttons=buttons)
        return []

    def _cmd_settings(
        self, _msg: Mapping[str, Any], chat_id: int | str, _args: str, lang: str
    ) -> list[InboxItem]:
        cur_settings = self.ctx.store.get_settings()
        det = self.ctx.language.detected()
        self.ctx.send_local(
            chat_id,
            render_settings_text(cur_settings, lang, section="main", detected_lang=det),
            buttons=build_settings_buttons(
                cur_settings,
                lang,
                detected_lang=det,
                section="main",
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
                    "tz.picker_title",
                    lang,
                    tz=bidi_ltr(html.escape(cur_tz)),
                    local_time=bidi_ltr(format_local_time(now, zone, "%Y-%m-%d %H:%M")),
                ),
                buttons=build_timezone_buttons(cur_tz, lang),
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

    def _send_voice_status(
        self, chat_id: int | str, lang: str, *, ready: bool, reason: str
    ) -> None:
        settings = self.ctx.store.get_settings()
        locked = is_voice_locked(settings)
        eff_mode = resolve_voice_reply_mode(settings, chat_id, owner_id=self.ctx.config.owner_id)
        state_key = "voice.state.locked" if locked else "voice.state.unlocked"
        ready_key = "voice.ready.yes" if ready else "voice.ready.no"
        mode_key = "voice.reply_mode.locked" if locked else f"voice.reply_mode.{eff_mode}"
        body = (
            t(
                "voice.status",
                lang,
                state=t(state_key, lang),
                ready=t(ready_key, lang, reason=bidi_ltr(html.escape(reason))),
            )
            + "\n"
            + t("voice.status_reply_line", lang, mode=t(mode_key, lang))
        )
        self.ctx.send_local(
            chat_id,
            body,
            buttons=build_voice_buttons(locked, lang, reply_mode=eff_mode),
        )

    def _cmd_voice(
        self, _msg: Mapping[str, Any], chat_id: int | str, args: str, lang: str
    ) -> list[InboxItem]:
        raw_arg = args.strip()
        arg = raw_arg.lower()
        parts = raw_arg.split()
        settings = self.ctx.store.get_settings()
        locked = is_voice_locked(settings)
        ready, reason = check_voice_delivery_ready(
            self.ctx.config, self.ctx.store, self.ctx.transport
        )
        if arg in ("off", "lock"):
            self.ctx.store.update_settings({"voice_lock": True})
            self.ctx.send_local(
                chat_id,
                t("voice.locked_set", lang),
                buttons=build_voice_buttons(True, lang),
            )
            return []
        if arg in ("on", "unlock"):
            if not ready:
                self.ctx.store.update_settings({"voice_lock": True})
                self.ctx.send_local(
                    chat_id,
                    t("voice.unlock_failed", lang, reason=bidi_ltr(html.escape(reason))),
                )
                return []
            updated = self.ctx.store.update_settings({"voice_lock": False})
            eff_mode = resolve_voice_reply_mode(updated, chat_id, owner_id=self.ctx.config.owner_id)
            self.ctx.send_local(
                chat_id,
                t("voice.unlocked", lang),
                buttons=build_voice_buttons(False, lang, reply_mode=eff_mode),
            )
            return []
        if parts and parts[0].lower() == "reply":
            if len(parts) == 2 and parts[1].lower() in VOICE_REPLY_MODES:
                target_mode = parts[1].lower()
                if target_mode != "off" and locked:
                    self.ctx.send_local(chat_id, t("voice.reply_locked", lang))
                    return []
                updated = self.ctx.store.set_voice_reply_mode(target_mode, chat_id=chat_id)
                eff_mode = resolve_voice_reply_mode(
                    updated, chat_id, owner_id=self.ctx.config.owner_id
                )
                self.ctx.send_local(
                    chat_id,
                    t("voice.reply_set", lang, mode=t(f"voice.reply_mode.{eff_mode}", lang)),
                    buttons=build_voice_buttons(locked, lang, reply_mode=eff_mode),
                )
                return []
            if len(parts) == 3 and parts[2].lower() in (*VOICE_REPLY_MODES, "clear"):
                target_cid = parts[1].strip()
                target_mode = parts[2].lower()
                if not self.ctx.store.is_chat_allowed(target_cid):
                    self.ctx.send_local(chat_id, t("voice.reply_chat_invalid", lang))
                    return []
                if target_mode in ("auto", "always") and locked:
                    self.ctx.send_local(chat_id, t("voice.reply_locked", lang))
                    return []
                if target_mode == "clear":
                    self.ctx.store.set_voice_reply_mode(None, chat_id=target_cid)
                    self.ctx.send_local(
                        chat_id,
                        t("voice.reply_chat_cleared", lang, chat=bidi_ltr(html.escape(target_cid))),
                    )
                else:
                    self.ctx.store.set_voice_reply_mode(target_mode, chat_id=target_cid)
                    self.ctx.send_local(
                        chat_id,
                        t(
                            "voice.reply_chat_set",
                            lang,
                            chat=bidi_ltr(html.escape(target_cid)),
                            mode=t(f"voice.reply_mode.{target_mode}", lang),
                        ),
                    )
                return []
            self.ctx.send_local(chat_id, t("voice.usage", lang))
            return []
        if arg and arg != "status":
            self.ctx.send_local(chat_id, t("voice.usage", lang))
            return []
        self._send_voice_status(chat_id, lang, ready=ready, reason=reason)
        return []
