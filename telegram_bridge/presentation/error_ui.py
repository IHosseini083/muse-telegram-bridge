"""Unified user-facing error response contract (what happened -> safety -> next action)."""

from __future__ import annotations

from typing import Any

from telegram_bridge.errors import ErrorClass
from telegram_bridge.presentation.i18n import normalize_locale, t


def format_user_error(
    error_class: ErrorClass | str,
    lang: str = "fa",
    *,
    message_safe: bool = True,
    retry_data: str | None = None,
) -> tuple[str, list[list[dict[str, Any]]] | None]:
    """Render a localized 3-part error message without raw exceptions or bare error codes.

    Structure:
    1. What happened (plain language)
    2. Whether the user's message/task is safe
    3. Concrete next action (plus an optional Retry inline button)
    """
    ui_lang = normalize_locale(lang)
    try:
        cls = error_class if isinstance(error_class, ErrorClass) else ErrorClass(str(error_class))
    except ValueError:
        cls = ErrorClass.UNKNOWN

    what = t(f"err.{cls.value}.what", ui_lang)
    if what == f"err.{cls.value}.what":
        what = t("err.unknown.what", ui_lang)

    safety = t("err.safe.yes" if message_safe else "err.safe.unknown", ui_lang)

    next_act = t(f"err.{cls.value}.next", ui_lang)
    if next_act == f"err.{cls.value}.next":
        next_act = t("err.unknown.next", ui_lang)

    body = t("err.contract", ui_lang, what=what, safety=safety, next=next_act)
    buttons: list[list[dict[str, Any]]] | None = None
    if retry_data:
        buttons = [[{"text": t("err.btn.retry", ui_lang), "data": retry_data}]]
    return body, buttons
