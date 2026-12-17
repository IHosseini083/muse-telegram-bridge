"""Stdlib-only script-based language detection and mode resolution (fa / en / auto)."""

from __future__ import annotations

import re

from telegram_bridge.presentation.i18n import (
    DEFAULT_LOCALE,
    LanguageMode,
    Locale,
    normalize_language_mode,
    normalize_locale,
)
from telegram_bridge.state.store import StateStore

MIN_DETECT_LETTERS = 10
ARABIC_SCRIPT_THRESHOLD = 0.35

_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_HTML_CODE_RE = re.compile(r"<(?:pre|code)\b[^>]*>[\s\S]*?</(?:pre|code)>", re.I)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_URL_RE = re.compile(r"(?:https?://\S+|www\.\S+)", re.I)
_MENTION_RE = re.compile(r"@[A-Za-z0-9_]+")
_ARABIC_LETTER_RE = re.compile(
    r"[\u0620-\u064A\u066E-\u06D5\u06EE-\u06EF\u06FA-\u06FC\u06FF"
    r"\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]"
)
_LATIN_LETTER_RE = re.compile(r"[A-Za-z\u00C0-\u024F]")


def detect_language(
    text: str | None,
    *,
    min_letters: int = MIN_DETECT_LETTERS,
    ignore_commands: bool = True,
) -> Locale | None:
    """Detect Persian (`fa`) vs English (`en`) via Arabic-script vs Latin letter ratio.

    Strips fenced/inline code blocks, HTML `<code>`/`<pre>` blocks, URLs, and `@mentions`.
    Returns `None` for slash commands (when `ignore_commands=True`), code/URL-only text,
    or messages with fewer than `min_letters` meaningful script letters so callers keep
    the previously detected language.
    """
    if not text:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    if ignore_commands and stripped.startswith("/"):
        return None

    cleaned = _FENCED_CODE_RE.sub(" ", stripped)
    cleaned = _HTML_CODE_RE.sub(" ", cleaned)
    cleaned = _INLINE_CODE_RE.sub(" ", cleaned)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _MENTION_RE.sub(" ", cleaned)

    arabic_count = len(_ARABIC_LETTER_RE.findall(cleaned))
    latin_count = len(_LATIN_LETTER_RE.findall(cleaned))
    total = arabic_count + latin_count
    if total < min_letters:
        return None

    arabic_ratio = arabic_count / total
    if arabic_ratio >= ARABIC_SCRIPT_THRESHOLD:
        return "fa"
    return "en"


class LanguageService:
    """Resolves UI/worker language and updates persisted auto-detection state."""

    def __init__(self, store: StateStore, default_locale: Locale = DEFAULT_LOCALE) -> None:
        self.store = store
        self.default_locale: Locale = default_locale

    def mode(self) -> LanguageMode:
        """Return configured language mode (`auto` | `fa` | `en`)."""
        return normalize_language_mode(self.store.get_settings().get("language", "auto"))

    def detected(self) -> Locale:
        """Return persisted auto-detected language (`fa` | `en`)."""
        return normalize_locale(
            self.store.get_detected_language(default=self.default_locale),
            fallback=self.default_locale,
        )

    def resolve(self) -> Locale:
        """Return effective language: manual override if set, else detected language."""
        current_mode = self.mode()
        if current_mode == "fa":
            return "fa"
        if current_mode == "en":
            return "en"
        return self.detected()

    def observe_owner_text(self, text: str | None) -> Locale:
        """Update `detected_language` in auto mode and return the resolved language.

        Manual selection (`fa` or `en`) overrides detection until switched back to `auto`.
        """
        current_mode = self.mode()
        if current_mode in ("fa", "en"):
            return current_mode
        detected = detect_language(text)
        if detected is not None:
            self.store.set_detected_language(detected)
            return detected
        return self.detected()

    def set_mode(self, new_mode: str) -> tuple[LanguageMode, Locale]:
        """Persist a new language mode (`auto` | `fa` | `en`) and return `(mode, resolved)`."""
        norm = normalize_language_mode(new_mode)
        self.store.update_settings({"language": norm})
        return norm, self.resolve()

    def cycle_mode(self) -> tuple[LanguageMode, Locale]:
        """Cycle language setting through `auto -> fa -> en -> auto`."""
        order: tuple[LanguageMode, ...] = ("auto", "fa", "en")
        current = self.mode()
        next_mode = order[(order.index(current) + 1) % len(order)]
        return self.set_mode(next_mode)
