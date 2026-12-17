"""HTML rendering, tag-safe splitting, and inline keyboard builders."""

from __future__ import annotations

from telegram_bridge.presentation.html_render import (
    detect_code_extension,
    html_split,
    is_primarily_code_block,
    render_export_html,
    rich_to_basic,
    strip_html,
    utf16_len,
    visible_len,
)
from telegram_bridge.presentation.keyboards import (
    HELP_FA,
    MENU_BUTTONS,
    build_keyboard,
    build_settings_buttons,
    strip_keyboard_styles,
)

__all__ = [
    "HELP_FA",
    "MENU_BUTTONS",
    "build_keyboard",
    "build_settings_buttons",
    "detect_code_extension",
    "html_split",
    "is_primarily_code_block",
    "render_export_html",
    "rich_to_basic",
    "strip_html",
    "strip_keyboard_styles",
    "utf16_len",
    "visible_len",
]
