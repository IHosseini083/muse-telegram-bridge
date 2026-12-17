"""Telegram inline keyboard builders, validation, and static Persian menu layouts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from telegram_bridge.config import TelegramLimits
from telegram_bridge.errors import ValidationError

_LIMITS = TelegramLimits()
_ALLOWED_STYLES: frozenset[str] = frozenset({"success", "danger", "primary"})

MENU_BUTTONS: list[list[dict[str, Any]]] = [
    [
        {"text": "🎨 عکس", "data": "cmd:image"},
        {"text": "🎬 ویدیو", "data": "cmd:video"},
        {"text": "💻 کد", "data": "cmd:code"},
        {"text": "🔎 جستجو", "data": "cmd:search"},
    ],
    [
        {"text": "📁 فایل‌ها", "data": "cmd:files"},
        {"text": "⭐ ذخیره‌شده‌ها", "data": "cmd:saved"},
        {"text": "⚙️ تنظیمات", "data": "cmd:settings"},
    ],
    [
        {"text": "📡 وضعیت", "data": "cmd:status"},
        {"text": "🩺 عیب‌یابی", "data": "cmd:diag"},
        {"text": "❓ راهنما", "data": "cmd:help"},
    ],
]

HELP_FA: str = (
    "<b>راهنما</b>\n"
    "پیام بفرست تا Muse با همه ابزارهایش جوابت را بدهد.\n\n"
    "/menu منو · /new گفت‌وگوی تازه · /image /video /code /search حالت‌های ویژه\n"
    "/later 10m متن — یادآوری · /reminders یادآوری‌ها · /settings تنظیمات\n"
    "/files فایل‌های اخیر · /saved ذخیره‌شده‌ها · /find متن — جستجو در تاریخچه\n"
    "/export خروجی HTML · /diag عیب‌یابی · /test خودآزمایی · /cancel توقف"
)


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
                btn["url"] = str(button["url"])
            elif "copy" in button:
                copy_val = str(button["copy"])[: limits.copy_text_limit]
                if not copy_val:
                    raise ValidationError("copy_text must be 1-256 characters")
                btn["copy_text"] = {"text": copy_val}
            elif "inline" in button:
                btn["switch_inline_query_current_chat"] = str(button["inline"])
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
            cleaned_row.append(
                {k: v for k, v in btn.items() if k not in ("style", "icon_custom_emoji_id")}
            )
        cleaned_rows.append(cleaned_row)
    return {"inline_keyboard": cleaned_rows}


def build_settings_buttons(settings: Mapping[str, Any]) -> list[list[dict[str, Any]]]:
    """Render the interactive inline settings toggle panel."""

    def _on(val: Any) -> str:
        return "✅" if val else "⬜️"

    return [
        [{"text": f"📏 طول پاسخ: {settings.get('length', 'normal')}", "data": "set:length"}],
        [
            {"text": f"{_on(settings.get('actions'))} دکمه‌های پاسخ", "data": "set:actions"},
            {"text": f"{_on(settings.get('suggest'))} پیشنهادها", "data": "set:suggest"},
        ],
        [
            {"text": f"{_on(settings.get('effects'))} افکت پیام", "data": "set:effects"},
            {"text": f"{_on(settings.get('timer'))} ⏱ تایمر", "data": "set:timer"},
        ],
        [
            {"text": f"{_on(settings.get('stream'))} ⌨️ تایپ‌نما", "data": "set:stream"},
            {"text": f"{_on(settings.get('quiet'))} 🌙 سکوت شبانه", "data": "set:quiet"},
        ],
        [
            {"text": f"{_on(settings.get('anim'))} ایموجی متحرک", "data": "set:anim"},
            {"text": f"{_on(settings.get('auto_topic'))} 🗂 موضوع خودکار", "data": "set:auto_topic"},
        ],
        [{"text": "✔️ بستن", "data": "set:close"}],
    ]
