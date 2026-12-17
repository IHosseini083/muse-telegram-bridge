"""Structured logging utilities with mandatory secret and URL surrogate scrubbing."""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from typing import Any

# Matches Telegram bot token paths (including credential surrogates) and common API keys.
_SCRUB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(/file)?/bot[^/\s\"'<>]+/"), r"\1/bot[REDACTED]/"),
    (re.compile(r"\bbot\d{6,15}:[A-Za-z0-9_-]{20,}"), "bot[REDACTED]"),
    (re.compile(r"\b\d{6,15}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bASIA[0-9A-Z]{16}\b"), "[REDACTED_KEY]"),
)


def scrub_secrets(text: str) -> str:
    """Remove bot URLs, credential surrogates, and token-like substrings from text."""
    cleaned = text
    for pattern, replacement in _SCRUB_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


class _SecretScrubbingFormatter(logging.Formatter):
    """Emit compact single-line JSON log records with secrets scrubbed."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": round(time.time(), 3),
            "level": record.levelname,
            "logger": record.name,
            "msg": scrub_secrets(record.getMessage()),
        }
        extra = getattr(record, "bridge_fields", None)
        if isinstance(extra, dict):
            for key, value in extra.items():
                if isinstance(value, str):
                    payload[key] = scrub_secrets(value)
                else:
                    payload[key] = value
        return json.dumps(payload, ensure_ascii=False, default=str)


def get_logger(name: str = "telegram_bridge") -> logging.Logger:
    """Return a structured stderr logger that never leaks URLs or secrets."""
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(_SecretScrubbingFormatter())
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger


def log_event(
    logger: logging.Logger,
    level: int,
    event: str,
    **fields: Any,
) -> None:
    """Log a structured event without ever logging raw user content or secrets."""
    logger.log(level, event, extra={"bridge_fields": fields})
