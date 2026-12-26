"""Telegram inline keyboard builders, validation, and localized menu layouts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from telegram_bridge.config import (
    COMMON_TIMEZONES,
    DEFAULT_ACTIONS,
    DEFAULT_EPHEMERAL,
    DEFAULT_NOTIFY_ANSWERS,
    DEFAULT_NOTIFY_APPROVALS,
    DEFAULT_NOTIFY_BG_TASKS,
    DEFAULT_NOTIFY_DIGEST,
    DEFAULT_NOTIFY_REMINDERS,
    DEFAULT_QUIET_FROM,
    DEFAULT_QUIET_TO,
    DEFAULT_REMINDER_QUIET_HOURS,
    DEFAULT_RICH,
    DEFAULT_STATUS_VERBOSITY,
    DEFAULT_STREAM,
    DEFAULT_SUGGEST,
    DEFAULT_VOICE_LOCK,
    DEFAULT_VOICE_REPLY_MODE,
    LENGTH_CHOICES,
    QUIET_HOUR_CHOICES,
    STATUS_VERBOSITY_LEVELS,
    UPDATE_CHECK_INTERVAL_CHOICES,
    VOICE_REPLY_MODES,
    TelegramLimits,
    is_backup_enabled,
    is_backup_env_disabled,
    is_ephemeral_env_disabled,
    is_rich_env_disabled,
    is_stream_env_disabled,
    is_voice_env_disabled,
    normalize_bool_setting,
    normalize_status_verbosity,
    normalize_update_check_interval_hours,
    normalize_voice_reply_mode,
    validate_https_url,
)
from telegram_bridge.errors import ValidationError
from telegram_bridge.models import ButtonRows, InlineButton
from telegram_bridge.presentation.i18n import (
    DEFAULT_LOCALE,
    format_language_mode_label,
    normalize_language_mode,
    normalize_locale,
    render_help,
    t,
)

_LIMITS = TelegramLimits()
_ALLOWED_STYLES: frozenset[str] = frozenset({"success", "danger", "primary"})
SETTINGS_SECTIONS: tuple[str, ...] = (
    "main",
    "conversation",
    "display",
    "notifications",
    "system",
    "advanced",
)


def build_menu_buttons(lang: str = DEFAULT_LOCALE) -> ButtonRows:
    """Build the redesigned main menu (max 2 per row; diagnostics live in `/panel` only)."""
    return [
        [
            {"text": t("menu.btn.new", lang), "data": "cmd:new"},
            {"text": t("menu.btn.reminders", lang), "data": "cmd:reminders"},
        ],
        [
            {"text": t("menu.btn.image", lang), "data": "cmd:image"},
            {"text": t("menu.btn.video", lang), "data": "cmd:video"},
        ],
        [
            {"text": t("menu.btn.code", lang), "data": "cmd:code"},
            {"text": t("menu.btn.search", lang), "data": "cmd:search"},
        ],
        [
            {"text": t("menu.btn.files", lang), "data": "cmd:files"},
            {"text": t("menu.btn.saved", lang), "data": "cmd:saved"},
        ],
        [
            {"text": t("menu.btn.history", lang), "data": "cmd:history"},
            {"text": t("menu.btn.about", lang), "data": "menu:about"},
        ],
        [
            {"text": t("menu.btn.settings", lang), "data": "cmd:settings"},
            {"text": t("menu.btn.status", lang), "data": "cmd:status"},
        ],
        [
            {"text": t("menu.btn.help", lang), "data": "cmd:help"},
        ],
    ]


def build_onboarding_buttons(lang: str = DEFAULT_LOCALE) -> ButtonRows:
    """Build the first-run `/start` suggested actions keyboard."""
    return [
        [
            {"text": t("onboarding.btn.test", lang), "data": "onb:test"},
            {"text": t("onboarding.btn.language", lang), "data": "onb:language"},
        ],
        [
            {"text": t("onboarding.btn.status", lang), "data": "cmd:status"},
            {"text": t("onboarding.btn.help", lang), "data": "cmd:help"},
        ],
    ]


def build_panel_buttons(lang: str = DEFAULT_LOCALE) -> ButtonRows:
    """Build the focused `/panel` hub inline keyboard."""
    return [
        [
            {"text": t("panel.btn.settings", lang), "data": "panel:settings"},
            {"text": t("panel.btn.grants", lang), "data": "panel:grants"},
        ],
        [
            {"text": t("panel.btn.heartbeat", lang), "data": "panel:heartbeat"},
            {"text": t("panel.btn.groups", lang), "data": "panel:groups"},
        ],
        [
            {"text": t("panel.btn.status", lang), "data": "panel:status"},
            {"text": t("panel.btn.tech", lang), "data": "panel:diag"},
        ],
        [
            {"text": t("panel.btn.schedules", lang), "data": "sch:list"},
            {"text": t("panel.btn.backup", lang), "data": "bkp:sch:view"},
        ],
    ]


def build_heartbeat_buttons(
    enabled: bool,
    learned_enabled: bool,
    lang: str = DEFAULT_LOCALE,
) -> ButtonRows:
    """Build inline controls for `/heartbeat` and the panel heartbeat tab."""
    toggle_btn = (
        {"text": t("hb.btn.disable", lang), "data": "hb:off", "style": "danger"}
        if enabled
        else {"text": t("hb.btn.enable", lang), "data": "hb:on", "style": "success"}
    )
    rows: ButtonRows = [
        [toggle_btn],  # type: ignore[list-item]
        [{"text": t("hb.btn.refresh", lang), "data": "hb:refresh"}],
    ]
    if learned_enabled:
        rows.append([{"text": t("hb.btn.reset_routine", lang), "data": "hb:reset_routine"}])
    rows.append([{"text": t("panel.btn.back", lang), "data": "panel:main"}])
    return rows


def build_verbosity_buttons(
    current_level: str,
    lang: str = DEFAULT_LOCALE,
    *,
    back_data: str = "set:sec:display",
) -> ButtonRows:
    """Build the status-verbosity picker (max 2 buttons per row)."""
    norm = normalize_status_verbosity(current_level)

    def _lbl(level: str) -> str:
        prefix = "✓ " if norm == level else ""
        return f"{prefix}{t(f'settings.verbosity.{level}', lang)}"

    levels = STATUS_VERBOSITY_LEVELS
    return [
        [
            {"text": _lbl(levels[0]), "data": f"verb:{levels[0]}"},
            {"text": _lbl(levels[1]), "data": f"verb:{levels[1]}"},
        ],
        [
            {"text": _lbl(levels[2]), "data": f"verb:{levels[2]}"},
            {"text": _lbl(levels[3]), "data": f"verb:{levels[3]}"},
        ],
        [{"text": t("settings.btn.back", lang), "data": back_data}],
    ]


def build_language_buttons(
    current_mode: str,
    lang: str = DEFAULT_LOCALE,
    *,
    back_data: str | None = None,
) -> ButtonRows:
    """Build the explicit `/language` picker keyboard with active selection marked."""
    norm = normalize_language_mode(current_mode)

    def _lbl(mode: str, key: str) -> str:
        prefix = "✓ " if norm == mode else ""
        return f"{prefix}{t(key, lang)}"

    rows: ButtonRows = [
        [{"text": _lbl("auto", "language.btn.auto"), "data": "lang:auto"}],
        [
            {"text": _lbl("fa", "language.btn.fa"), "data": "lang:fa"},
            {"text": _lbl("en", "language.btn.en"), "data": "lang:en"},
        ],
    ]
    if back_data:
        rows.append([{"text": t("settings.btn.back", lang), "data": back_data}])
    return rows


def build_length_picker_buttons(
    current_length: str,
    lang: str = DEFAULT_LOCALE,
) -> ButtonRows:
    """Build the response-length picker marking the active choice."""
    cur = current_length if current_length in LENGTH_CHOICES else "normal"
    return [
        [
            {
                "text": f"{'✓ ' if cur == opt else ''}{t(f'settings.length.{opt}', lang)}",
                "data": f"set:val:length:{opt}",
            }
            for opt in LENGTH_CHOICES[:2]
        ],
        [
            {
                "text": (
                    f"{'✓ ' if cur == LENGTH_CHOICES[2] else ''}"
                    f"{t(f'settings.length.{LENGTH_CHOICES[2]}', lang)}"
                ),
                "data": f"set:val:length:{LENGTH_CHOICES[2]}",
            }
        ],
        [{"text": t("settings.btn.back", lang), "data": "set:sec:conversation"}],
    ]


def build_interval_picker_buttons(
    current_hours: int,
    lang: str = DEFAULT_LOCALE,
) -> ButtonRows:
    """Build the auto-update check interval picker marking the active choice."""
    cur = normalize_update_check_interval_hours(current_hours)
    rows: ButtonRows = []
    pair: list[dict[str, str]] = []
    for hrs in UPDATE_CHECK_INTERVAL_CHOICES:
        mark = "✓ " if cur == hrs else ""
        pair.append(
            {
                "text": f"{mark}{t('settings.interval_opt', lang, hours=hrs)}",
                "data": f"set:val:interval:{hrs}",
            }
        )
        if len(pair) == 2:
            rows.append(pair)  # type: ignore[arg-type]
            pair = []
    if pair:
        rows.append(pair)  # type: ignore[arg-type]
    rows.append([{"text": t("settings.btn.back", lang), "data": "set:sec:system"}])
    return rows


def build_quiet_time_picker_buttons(
    which: str,
    current_hhmm: str,
    lang: str = DEFAULT_LOCALE,
) -> ButtonRows:
    """Build the quiet-hours start/end time picker (`which` is `'from'` or `'to'`)."""
    field_key = "quiet_from" if which == "from" else "quiet_to"
    rows: ButtonRows = []
    pair: list[dict[str, str]] = []
    for hhmm in QUIET_HOUR_CHOICES:
        pair.append(
            {
                "text": f"{'✓ ' if current_hhmm == hhmm else ''}{hhmm}",
                "data": f"set:val:{field_key}:{hhmm}",
            }
        )
        if len(pair) == 2:
            rows.append(pair)  # type: ignore[arg-type]
            pair = []
    if pair:
        rows.append(pair)  # type: ignore[arg-type]
    rows.append([{"text": t("settings.btn.back", lang), "data": "set:sec:notifications"}])
    return rows


def build_timezone_buttons(
    current_tz: str,
    lang: str = DEFAULT_LOCALE,
    *,
    back_data: str | None = None,
) -> ButtonRows:
    """Build the common-city timezone picker marking the active timezone."""
    cur = (current_tz or "").strip()
    rows: ButtonRows = []
    pair: list[dict[str, str]] = []
    for iana, _fallback in COMMON_TIMEZONES:
        slug = iana.lower().replace("/", "_")
        label = t(f"tz.city.{slug}", lang)
        mark = "✓ " if cur == iana else ""
        pair.append({"text": f"{mark}{label}", "data": f"tz:{iana}"})
        if len(pair) == 2:
            rows.append(pair)  # type: ignore[arg-type]
            pair = []
    if pair:
        rows.append(pair)  # type: ignore[arg-type]
    if back_data:
        rows.append([{"text": t("settings.btn.back", lang), "data": back_data}])
    return rows


def build_voice_buttons(
    locked: bool,
    lang: str = DEFAULT_LOCALE,
    *,
    reply_mode: str = DEFAULT_VOICE_REPLY_MODE,
) -> ButtonRows:
    """Build inline lock/enable and voice-reply mode buttons for `/voice` status replies."""
    if locked:
        if is_voice_env_disabled():
            return []
        return [[{"text": t("voice.btn.enable", lang), "data": "voice:on", "style": "success"}]]
    eff = normalize_voice_reply_mode(reply_mode)
    mode_row: list[InlineButton] = [
        {
            "text": ("✅ " if eff == m else "") + t(f"voice.btn.reply_{m}", lang),
            "data": f"voice:reply:{m}",
        }
        for m in VOICE_REPLY_MODES
    ]
    return [
        [{"text": t("voice.btn.disable", lang), "data": "voice:off", "style": "danger"}],
        mode_row,
    ]


def build_voice_reply_picker_buttons(
    current_mode: str,
    lang: str = DEFAULT_LOCALE,
    *,
    back_data: str | None = "set:sec:conversation",
) -> ButtonRows:
    """Build picker keyboard for default voice reply mode inside `/settings`."""
    cur = normalize_voice_reply_mode(current_mode)
    rows: ButtonRows = [
        [
            {
                "text": ("✅ " if cur == m else "") + t(f"voice.reply_mode.{m}", lang),
                "data": f"set:val:voice_reply_mode:{m}",
            }
        ]
        for m in VOICE_REPLY_MODES
    ]
    if back_data:
        rows.append([{"text": t("settings.btn.back", lang), "data": back_data}])
    return rows


# Backward-compatible Persian defaults for callers importing constants directly.
MENU_BUTTONS: ButtonRows = build_menu_buttons(DEFAULT_LOCALE)
HELP_FA: str = render_help(DEFAULT_LOCALE)


def build_keyboard(
    spec: Sequence[Sequence[Mapping[str, Any]]] | None,
    *,
    limits: TelegramLimits = _LIMITS,
    strip_optional_styles: bool = False,
) -> dict[str, Any]:
    """Validate and convert a button row specification into Telegram `InlineKeyboardMarkup`.

    Raises ValidationError (subclass of ValueError) if callback_data exceeds 64 UTF-8 bytes
    or if a copy_text button payload is empty.
    """
    rows: list[list[dict[str, Any]]] = []
    for row in spec or []:
        out_row: list[dict[str, Any]] = []
        for button in row:
            btn: dict[str, Any] = {"text": str(button["text"])}
            if "data" in button:
                data = str(button["data"])
                if not data:
                    raise ValidationError("callback data must be non-empty")
                if len(data.encode("utf-8")) > limits.callback_data_limit:
                    msg = f"callback data >{limits.callback_data_limit} bytes: {data[:40]}"
                    raise ValidationError(msg)
                btn["callback_data"] = data
            elif "url" in button:
                btn["url"] = validate_https_url(str(button["url"]))
            elif "copy" in button:
                copy_val = str(button["copy"])[: limits.copy_text_limit]
                if not copy_val:
                    raise ValidationError("copy_text must be 1-256 characters")
                btn["copy_text"] = {"text": copy_val}
            elif "inline" in button:
                btn["switch_inline_query_current_chat"] = str(button["inline"])
            elif button.get("disabled"):
                if strip_optional_styles:
                    btn["callback_data"] = "noop"
                else:
                    btn["disabled"] = {}
            if not strip_optional_styles:
                style = button.get("style")
                if isinstance(style, str) and style in _ALLOWED_STYLES:
                    btn["style"] = style
                icon_id = button.get("icon_custom_emoji_id")
                if isinstance(icon_id, str) and icon_id:
                    btn["icon_custom_emoji_id"] = icon_id
            out_row.append(btn)
        rows.append(out_row)
    return {"inline_keyboard": rows}


def strip_keyboard_styles(reply_markup: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of an InlineKeyboardMarkup with optional (may vary) fields removed."""
    keyboard = reply_markup.get("inline_keyboard")
    if not isinstance(keyboard, list):
        return dict(reply_markup)
    cleaned_rows: list[list[dict[str, Any]]] = []
    for row in keyboard:
        if not isinstance(row, list):
            continue
        cleaned_row: list[dict[str, Any]] = []
        for btn in row:
            if not isinstance(btn, Mapping):
                continue
            had_disabled = "disabled" in btn
            cleaned = {
                k: v
                for k, v in btn.items()
                if k not in ("style", "icon_custom_emoji_id", "disabled")
            }
            if had_disabled and not any(
                k in cleaned
                for k in (
                    "callback_data",
                    "url",
                    "copy_text",
                    "switch_inline_query_current_chat",
                )
            ):
                cleaned["callback_data"] = "noop"
            cleaned_row.append(cleaned)
        cleaned_rows.append(cleaned_row)
    return {"inline_keyboard": cleaned_rows}


def render_settings_text(
    settings: Mapping[str, Any],
    lang: str = DEFAULT_LOCALE,
    *,
    section: str = "main",
    detected_lang: str | None = None,
) -> str:
    """Render concise localized header text for the settings hub or a specific section."""
    ui_lang = normalize_locale(lang)
    sec = section if section in SETTINGS_SECTIONS else "main"
    if sec != "main":
        return t(f"settings.sec.{sec}.body", ui_lang)
    lang_mode = normalize_language_mode(settings.get("language", "auto"))
    det = normalize_locale(detected_lang) if detected_lang is not None else None
    lang_label = format_language_mode_label(lang_mode, ui_lang, det)
    verb_val = normalize_status_verbosity(
        settings.get("status_verbosity", DEFAULT_STATUS_VERBOSITY)
    )
    verb_label = t(f"settings.verbosity.{verb_val}", ui_lang)
    q_from = str(settings.get("quiet_from") or DEFAULT_QUIET_FROM)
    q_to = str(settings.get("quiet_to") or DEFAULT_QUIET_TO)
    q_state = f"{'✅' if settings.get('quiet') else '⬜️'} {q_from}–{q_to}"
    return t(
        "settings.hub.body",
        ui_lang,
        lang_label=lang_label,
        verbosity=verb_label,
        quiet=q_state,
    )


def build_settings_buttons(
    settings: Mapping[str, Any],
    lang: str = DEFAULT_LOCALE,
    *,
    detected_lang: str | None = None,
    section: str = "main",
) -> ButtonRows:
    """Render the sectioned inline settings panel (4 sections + Advanced, canonical defaults)."""
    ui_lang = normalize_locale(lang)
    sec = section if section in SETTINGS_SECTIONS else "main"

    def _on(val: Any) -> str:
        return "✅" if val else "⬜️"

    if sec == "main":
        return [
            [
                {
                    "text": t("settings.sec.conversation.btn", ui_lang),
                    "data": "set:sec:conversation",
                },
                {"text": t("settings.sec.display.btn", ui_lang), "data": "set:sec:display"},
            ],
            [
                {
                    "text": t("settings.sec.notifications.btn", ui_lang),
                    "data": "set:sec:notifications",
                },
                {"text": t("settings.sec.system.btn", ui_lang), "data": "set:sec:system"},
            ],
            [
                {"text": t("settings.sec.advanced.btn", ui_lang), "data": "set:sec:advanced"},
                {"text": t("settings.close", ui_lang), "data": "set:close"},
            ],
        ]

    if sec == "conversation":
        length_val = str(settings.get("length", "normal"))
        length_label = t(f"settings.length.{length_val}", ui_lang)
        lang_mode = normalize_language_mode(settings.get("language", "auto"))
        det = normalize_locale(detected_lang) if detected_lang is not None else None
        lang_label = format_language_mode_label(lang_mode, ui_lang, det)
        voice_btn_text = (
            t("settings.voice_env_locked", ui_lang)
            if is_voice_env_disabled()
            else t(
                "settings.voice",
                ui_lang,
                on=_on(not bool(settings.get("voice_lock", DEFAULT_VOICE_LOCK))),
            )
        )
        reply_val = normalize_voice_reply_mode(
            settings.get("voice_reply_mode", DEFAULT_VOICE_REPLY_MODE)
        )
        voice_reply_locked = (
            bool(settings.get("voice_lock", DEFAULT_VOICE_LOCK)) or is_voice_env_disabled()
        )
        voice_reply_label = (
            t("voice.reply_mode.locked", ui_lang)
            if voice_reply_locked
            else t(f"voice.reply_mode.{reply_val}", ui_lang)
        )
        return [
            [
                {
                    "text": t("settings.language", ui_lang, value=lang_label),
                    "data": "set:pick:language",
                }
            ],
            [
                {
                    "text": t("settings.length", ui_lang, value=length_label),
                    "data": "set:pick:length",
                }
            ],
            [{"text": voice_btn_text, "data": "set:voice_lock"}],
            [
                {
                    "text": t("settings.voice_reply", ui_lang, value=voice_reply_label),
                    "data": "set:pick:voice_reply_mode",
                }
            ],
            [{"text": t("settings.btn.back", ui_lang), "data": "set:sec:main"}],
        ]

    if sec == "display":
        verb_val = normalize_status_verbosity(
            settings.get("status_verbosity", DEFAULT_STATUS_VERBOSITY)
        )
        verb_label = t(f"settings.verbosity.{verb_val}", ui_lang)
        stream_btn_text = (
            t("settings.stream_locked", ui_lang)
            if is_stream_env_disabled()
            else t("settings.stream", ui_lang, on=_on(settings.get("stream", DEFAULT_STREAM)))
        )
        rich_btn_text = (
            t("settings.rich_locked", ui_lang)
            if is_rich_env_disabled()
            else t("settings.rich", ui_lang, on=_on(settings.get("rich", DEFAULT_RICH)))
        )
        return [
            [
                {
                    "text": t("settings.verbosity", ui_lang, value=verb_label),
                    "data": "set:pick:verbosity",
                }
            ],
            [
                {
                    "text": t("settings.timer", ui_lang, on=_on(settings.get("timer", True))),
                    "data": "set:timer",
                }
            ],
            [{"text": stream_btn_text, "data": "set:stream"}],
            [{"text": rich_btn_text, "data": "set:rich"}],
            [
                {
                    "text": t(
                        "settings.actions",
                        ui_lang,
                        on=_on(settings.get("actions", DEFAULT_ACTIONS)),
                    ),
                    "data": "set:actions",
                },
                {
                    "text": t(
                        "settings.suggest",
                        ui_lang,
                        on=_on(settings.get("suggest", DEFAULT_SUGGEST)),
                    ),
                    "data": "set:suggest",
                },
            ],
            [{"text": t("settings.btn.back", ui_lang), "data": "set:sec:main"}],
        ]

    if sec == "notifications":
        q_from = str(settings.get("quiet_from") or DEFAULT_QUIET_FROM)
        q_to = str(settings.get("quiet_to") or DEFAULT_QUIET_TO)
        return [
            [
                {
                    "text": t(
                        "settings.quiet_range",
                        ui_lang,
                        on=_on(settings.get("quiet", False)),
                        start=q_from,
                        end=q_to,
                    ),
                    "data": "set:quiet",
                }
            ],
            [
                {
                    "text": t("settings.quiet_from.btn", ui_lang, time=q_from),
                    "data": "set:pick:quiet_from",
                },
                {
                    "text": t("settings.quiet_to.btn", ui_lang, time=q_to),
                    "data": "set:pick:quiet_to",
                },
            ],
            [
                {
                    "text": t(
                        "settings.notify_answers",
                        ui_lang,
                        on=_on(settings.get("notify_answers", DEFAULT_NOTIFY_ANSWERS)),
                    ),
                    "data": "set:notify_answers",
                },
                {
                    "text": t(
                        "settings.notify_approvals",
                        ui_lang,
                        on=_on(settings.get("notify_approvals", DEFAULT_NOTIFY_APPROVALS)),
                    ),
                    "data": "set:notify_approvals",
                },
            ],
            [
                {
                    "text": t(
                        "settings.notify_reminders",
                        ui_lang,
                        on=_on(settings.get("notify_reminders", DEFAULT_NOTIFY_REMINDERS)),
                    ),
                    "data": "set:notify_reminders",
                },
                {
                    "text": t(
                        "settings.reminder_quiet_hours",
                        ui_lang,
                        on=_on(settings.get("reminder_quiet_hours", DEFAULT_REMINDER_QUIET_HOURS)),
                    ),
                    "data": "set:reminder_quiet_hours",
                },
            ],
            [
                {
                    "text": t(
                        "settings.notify_bg_tasks",
                        ui_lang,
                        on=_on(settings.get("notify_bg_tasks", DEFAULT_NOTIFY_BG_TASKS)),
                    ),
                    "data": "set:notify_bg_tasks",
                },
                {
                    "text": t(
                        "settings.notify_digest",
                        ui_lang,
                        on=_on(settings.get("notify_digest", DEFAULT_NOTIFY_DIGEST)),
                    ),
                    "data": "set:notify_digest",
                },
            ],
            [
                {
                    "text": t("settings.effects", ui_lang, on=_on(settings.get("effects", True))),
                    "data": "set:effects",
                }
            ],
            [{"text": t("settings.btn.back", ui_lang), "data": "set:sec:main"}],
        ]

    if sec == "system":
        tz_val = str(settings.get("timezone") or "UTC")
        return [
            [
                {
                    "text": t(
                        "settings.auto_update",
                        ui_lang,
                        on=_on(normalize_bool_setting(settings.get("auto_update"), False)),
                    ),
                    "data": "set:auto_update",
                },
                {
                    "text": t(
                        "settings.auto_apply",
                        ui_lang,
                        on=_on(normalize_bool_setting(settings.get("auto_apply"), False)),
                    ),
                    "data": "set:auto_apply",
                },
            ],
            [
                {
                    "text": t(
                        "settings.update_interval",
                        ui_lang,
                        hours=normalize_update_check_interval_hours(
                            settings.get("update_check_interval_hours")
                        ),
                    ),
                    "data": "set:pick:interval",
                }
            ],
            [
                {
                    "text": t("settings.timezone", ui_lang, tz=tz_val),
                    "data": "set:pick:timezone",
                }
            ],
            [
                {
                    "text": t(
                        "settings.auto_topic", ui_lang, on=_on(settings.get("auto_topic", False))
                    ),
                    "data": "set:auto_topic",
                }
            ],
            [
                {
                    "text": (
                        t("settings.backup_locked", ui_lang)
                        if is_backup_env_disabled()
                        else t(
                            "settings.backup",
                            ui_lang,
                            on=_on(is_backup_enabled(settings)),
                        )
                    ),
                    "data": "set:backup_enabled",
                },
                {
                    "text": t("panel.btn.backup", ui_lang),
                    "data": "bkp:sch:view",
                },
            ],
            [{"text": t("settings.btn.back", ui_lang), "data": "set:sec:main"}],
        ]

    # section == "advanced"
    ephem_text = (
        t("settings.ephemeral_locked", ui_lang)
        if is_ephemeral_env_disabled()
        else t("settings.ephemeral", ui_lang, on=_on(settings.get("ephemeral", DEFAULT_EPHEMERAL)))
    )
    return [
        [
            {
                "text": t(
                    "settings.wake_notice", ui_lang, on=_on(settings.get("wake_notice", False))
                ),
                "data": "set:wake_notice",
            },
            {"text": ephem_text, "data": "set:ephemeral"},
        ],
        [{"text": t("settings.btn.back", ui_lang), "data": "set:sec:main"}],
    ]


def build_update_buttons(
    tag: str,
    lang: str = DEFAULT_LOCALE,
    *,
    confirm_step: bool = False,
    confirm_token: str = "",
) -> ButtonRows:
    """Build inline confirmation buttons for `/update` notifications and prompts."""
    ui_lang = normalize_locale(lang)
    safe_tag = tag.strip()[:40]
    if confirm_step:
        if confirm_token.strip():
            return [
                [
                    {
                        "text": t("update.btn.confirm", ui_lang, tag=safe_tag),
                        "data": f"upd:c:{confirm_token.strip()}",
                    },
                    {
                        "text": t("update.btn.cancel", ui_lang),
                        "data": "upd:cancel",
                    },
                ]
            ]
        return [[{"text": t("update.btn.cancel", ui_lang), "data": "upd:cancel"}]]
    return [
        [
            {
                "text": t("update.btn.apply", ui_lang, tag=safe_tag),
                "data": f"upd:apply:{safe_tag}",
            },
            {
                "text": t("update.btn.later", ui_lang),
                "data": f"upd:dismiss:{safe_tag}",
            },
        ]
    ]
