"""Domain layer: firewall, secrets, reminders, approvals, thinking, commands, callbacks, router."""

from __future__ import annotations

from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.callbacks import CallbackHandler
from telegram_bridge.domain.commands import CommandHandler
from telegram_bridge.domain.language import LanguageService, detect_language
from telegram_bridge.domain.reminders import ReminderService, parse_when
from telegram_bridge.domain.router import AlbumCollector, UpdateRouter
from telegram_bridge.domain.security import (
    SECRET_RE,
    OwnerFirewall,
    SecretGuard,
    sanitize_code_lang,
    sanitize_temp_filename,
    validate_https_url,
)
from telegram_bridge.domain.thinking import ThinkingManager

__all__ = [
    "SECRET_RE",
    "AlbumCollector",
    "ApprovalService",
    "CallbackHandler",
    "CommandHandler",
    "LanguageService",
    "OwnerFirewall",
    "ReminderService",
    "SecretGuard",
    "ThinkingManager",
    "UpdateRouter",
    "detect_language",
    "parse_when",
    "sanitize_code_lang",
    "sanitize_temp_filename",
    "validate_https_url",
]
