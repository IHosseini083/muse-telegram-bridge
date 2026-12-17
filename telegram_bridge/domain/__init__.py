"""Domain layer: firewall, secrets, reminders, approvals, thinking, commands, callbacks, router."""

from __future__ import annotations

from telegram_bridge.domain.approvals import ApprovalService
from telegram_bridge.domain.bot_settings import (
    BLOCKED_BOT_SETTINGS_KEYS,
    SAFE_BOT_SETTINGS_KEYS,
    BotFullInfo,
    diff_bot_settings,
    sync_bot_settings,
    validate_desired_bot_settings,
)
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
    "BLOCKED_BOT_SETTINGS_KEYS",
    "MAX_DRAFT_ID",
    "SAFE_BOT_SETTINGS_KEYS",
    "SECRET_RE",
    "AlbumCollector",
    "ApprovalService",
    "BotFullInfo",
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
    "diff_bot_settings",
    "parse_when",
    "sanitize_code_lang",
    "sanitize_temp_filename",
    "sync_bot_settings",
    "validate_desired_bot_settings",
    "validate_https_url",
]
