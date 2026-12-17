"""Domain layer: firewall, secrets, reminders, approvals, thinking, commands, callbacks, router."""

from __future__ import annotations

from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.callbacks import CallbackHandler
from telegram_bridge.domain.commands import CommandHandler
from telegram_bridge.domain.ephemeral import EphemeralMessenger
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
from telegram_bridge.domain.streaming import (
    MAX_DRAFT_ID,
    DraftRateLimiter,
    DraftStreamer,
    derive_draft_id,
)
from telegram_bridge.domain.thinking import ThinkingManager, ThinkingState

__all__ = [
    "MAX_DRAFT_ID",
    "SECRET_RE",
    "AlbumCollector",
    "ApprovalService",
    "CallbackHandler",
    "CommandHandler",
    "DraftRateLimiter",
    "DraftStreamer",
    "EphemeralMessenger",
    "LanguageService",
    "OwnerFirewall",
    "ReminderService",
    "SecretGuard",
    "ThinkingManager",
    "ThinkingState",
    "UpdateRouter",
    "derive_draft_id",
    "detect_language",
    "parse_when",
    "sanitize_code_lang",
    "sanitize_temp_filename",
    "validate_https_url",
]
