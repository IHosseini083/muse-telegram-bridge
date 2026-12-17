"""Centralized typed configuration, paths, limits, and constants for the Telegram bridge."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Default owner/bot parameters matching the deployed Muse bridge.
# Override via TG_OWNER_ID, TG_BOT_USERNAME, TG_BOT_ID, TG_TIMEZONE, TG_STATE, TG_HOST, TG_CRED.
DEFAULT_OWNER_ID: int = 0
DEFAULT_BOT_USERNAME: str = "<YOUR_BOT>"
DEFAULT_BOT_ID: int = 0
DEFAULT_TIMEZONE: str = "Asia/Tehran"
DEFAULT_API_HOST: str = "api.telegram.org"
DEFAULT_CREDENTIAL_ID: str = "custom.telegram-bot"
DEFAULT_STATE_DIR: str = "~/hooks/state/telegram"
DEFAULT_CONNECTOR_BIN_DIR: str = "/opt/muse/skills/custom-connector-setup/bin"

ALLOWED_UPDATES: tuple[str, ...] = (
    "message",
    "edited_message",
    "callback_query",
    "inline_query",
    "chosen_inline_result",
    "message_reaction",
    "stopped_message_generation",
)

SEND_METHODS: frozenset[str] = frozenset(
    {
        "sendMessage",
        "sendPhoto",
        "sendVideo",
        "sendAnimation",
        "sendDocument",
        "sendMediaGroup",
        "sendPoll",
        "copyMessage",
        "forwardMessage",
    }
)

MESSAGE_EFFECTS: dict[str, str] = {
    "celebrate": "5046509860389126442",
    "fire": "5104841245755180586",
    "like": "5107584321108051014",
    "heart": "5159385139981059251",
}

ROTATION_CAPS: dict[str, int] = {
    "history.jsonl": 4000,
    "inbox.archive.jsonl": 3000,
    "sent_msgs.jsonl": 3000,
    "progress.jsonl": 400,
    "dropped.log": 2000,
    "threads.jsonl": 6000,
    "sent_files.jsonl": 500,
}

GZIP_ARCHIVE_LOGS: frozenset[str] = frozenset({"history.jsonl", "inbox.archive.jsonl"})

COMMANDS_FA: tuple[tuple[str, str], ...] = (
    ("menu", "📋 منوی اصلی"),
    ("help", "❓ راهنما"),
    ("status", "📡 وضعیت پل"),
    ("new", "🆕 گفت‌وگوی تازه"),
    ("image", "🎨 ساخت عکس"),
    ("video", "🎬 ساخت ویدیو"),
    ("code", "💻 کدنویسی"),
    ("search", "🔎 جستجو"),
    ("cancel", "⏹ توقف کار جاری"),
    ("retry", "🔄 تلاش دوباره"),
    ("files", "📁 فایل‌های اخیر"),
    ("history", "🕘 تاریخچه"),
    ("settings", "⚙️ تنظیمات"),
    ("language", "🌐 تغییر زبان"),
    ("topic", "🗂 موضوع تازه"),
    ("export", "📤 خروجی گفت‌وگو"),
    ("find", "🔍 جستجو در تاریخچه"),
    ("saved", "⭐ ذخیره‌شده‌ها"),
    ("prompts", "📝 قالب‌های آماده"),
    ("undo", "↩️ حذف آخرین پاسخ"),
    ("later", "⏰ یادآوری"),
    ("reminders", "⏰ یادآوری‌ها"),
    ("summary", "📝 خلاصه"),
    ("panel", "🎛 پنل وضعیت"),
    ("diag", "🩺 عیب‌یابی"),
    ("test", "🧪 خودآزمایی"),
)


@dataclass(frozen=True, slots=True)
class TelegramLimits:
    """Protocol limits enforced by Telegram Bot API."""

    text_limit: int = 3900  # Safe cap below Telegram's 4096 UTF-16 code-unit limit
    telegram_text_max: int = 4096
    caption_limit: int = 1024
    callback_data_limit: int = 64  # UTF-8 bytes
    copy_text_limit: int = 256
    quote_limit: int = 1024
    album_max_items: int = 10
    upload_max_bytes: int = 50 * 1024 * 1024
    download_max_bytes: int = 20 * 1024 * 1024
    max_auto_chunks: int = 3
    code_inline_limit: int = 3000
    saved_max_items: int = 100
    nudged_max_items: int = 100


@dataclass(frozen=True, slots=True)
class BridgeTiming:
    """Timeouts, intervals, TTLs, and hysteresis thresholds."""

    poll_timeout_s: int = 50
    poll_album_timeout_s: int = 1
    http_timeout_s: int = 40
    poll_http_timeout_s: int = 65
    upload_timeout_s: int = 120
    download_timeout_s: int = 60
    retry_429_max_attempts: int = 2
    retry_429_cap_s: int = 30
    backoff_initial_s: float = 1.0
    backoff_max_s: float = 30.0
    auth_error_sleep_s: float = 30.0
    conflict_error_sleep_s: float = 5.0
    album_buffer_s: float = 1.2
    thinking_edit_interval_s: float = 3.5
    thinking_draft_interval_s: float = 1.6
    thinking_tick_s: float = 1.5
    thinking_timeout_s: float = 600.0
    thinking_done_retention_s: float = 3600.0
    health_tick_s: float = 3.0
    loop_hb_stale_s: float = 90.0
    wake_sleep_gap_s: float = 600.0
    wake_resume_window_s: float = 900.0
    pending_fresh_s: float = 600.0
    pending_stale_prune_s: float = 3600.0
    nudge_min_age_s: float = 60.0
    nudge_max_age_s: float = 900.0
    typing_interval_s: float = 4.0
    rotate_interval_s: float = 600.0
    rotate_hysteresis: float = 1.2
    cancel_ttl_s: float = 3600.0
    approval_default_ttl_s: int = 300
    session_grant_ttl_s: float = 86400.0
    suggestion_ttl_s: float = 7 * 86400.0
    mode_prompt_ttl_s: float = 600.0
    photo_menu_ttl_s: float = 600.0
    reminder_late_s: float = 300.0
    reminder_retry_s: float = 30.0
    reminder_snooze_s: float = 600.0
    timer_threshold_s: float = 45.0
    export_retention_s: float = 7 * 86400.0
    tmp_file_retention_s: float = 86400.0


@dataclass(frozen=True, slots=True)
class BridgePaths:
    """Resolved file paths inside the bridge state directory."""

    state_dir: Path

    @property
    def inbox(self) -> Path:
        return self.state_dir / "inbox.jsonl"

    @property
    def inbox_lock(self) -> Path:
        # Shared lock name with hooks/telegram-inbox.sh
        return self.state_dir / "inbox.lock"

    @property
    def inbox_archive(self) -> Path:
        return self.state_dir / "inbox.archive.jsonl"

    @property
    def history(self) -> Path:
        return self.state_dir / "history.jsonl"

    @property
    def offset(self) -> Path:
        return self.state_dir / "offset"

    @property
    def loop_heartbeat(self) -> Path:
        return self.state_dir / "loop.heartbeat"

    @property
    def listener_heartbeat(self) -> Path:
        return self.state_dir / "listener.heartbeat"

    @property
    def pending(self) -> Path:
        return self.state_dir / "pending.json"

    @property
    def last_send(self) -> Path:
        return self.state_dir / "last_send"

    @property
    def nudged(self) -> Path:
        return self.state_dir / "nudged.json"

    @property
    def dropped(self) -> Path:
        return self.state_dir / "dropped.log"

    @property
    def approvals(self) -> Path:
        return self.state_dir / "approvals.json"

    @property
    def grants(self) -> Path:
        return self.state_dir / "grants.json"

    @property
    def cancel(self) -> Path:
        return self.state_dir / "cancel.json"

    @property
    def progress(self) -> Path:
        return self.state_dir / "progress.jsonl"

    @property
    def thinking(self) -> Path:
        return self.state_dir / "thinking.json"

    @property
    def settings(self) -> Path:
        return self.state_dir / "settings.json"

    @property
    def suggestions(self) -> Path:
        return self.state_dir / "suggestions.json"

    @property
    def modes(self) -> Path:
        return self.state_dir / "modes.json"

    @property
    def threads(self) -> Path:
        return self.state_dir / "threads.jsonl"

    @property
    def topics(self) -> Path:
        return self.state_dir / "topics.jsonl"

    @property
    def sent_msgs(self) -> Path:
        return self.state_dir / "sent_msgs.jsonl"

    @property
    def sent_files(self) -> Path:
        return self.state_dir / "sent_files.jsonl"

    @property
    def saved(self) -> Path:
        return self.state_dir / "saved.json"

    @property
    def prompts(self) -> Path:
        return self.state_dir / "prompts.json"

    @property
    def photo_menu(self) -> Path:
        return self.state_dir / "photo_menu.json"

    @property
    def reminders(self) -> Path:
        return self.state_dir / "reminders.json"

    @property
    def allowed_chats(self) -> Path:
        return self.state_dir / "allowed_chats.json"

    @property
    def language_state(self) -> Path:
        return self.state_dir / "language.json"

    @property
    def exports_dir(self) -> Path:
        return self.state_dir / "exports"


@dataclass(frozen=True, slots=True)
class BridgeConfig:
    """Immutable runtime configuration for the Telegram bridge."""

    owner_id: int = DEFAULT_OWNER_ID
    bot_username: str = DEFAULT_BOT_USERNAME
    bot_id: int = DEFAULT_BOT_ID
    timezone: str = DEFAULT_TIMEZONE
    api_host: str = DEFAULT_API_HOST
    credential_id: str = DEFAULT_CREDENTIAL_ID
    state_dir: Path = field(default_factory=lambda: Path(os.path.expanduser(DEFAULT_STATE_DIR)))
    sync_bg: bool = False
    cli_mode: bool = False
    limits: TelegramLimits = field(default_factory=TelegramLimits)
    timing: BridgeTiming = field(default_factory=BridgeTiming)

    @property
    def paths(self) -> BridgePaths:
        return BridgePaths(self.state_dir)

    def default_settings(self) -> dict[str, Any]:
        """Return a fresh copy of the default user settings dictionary."""
        return {
            "length": "normal",
            "language": "auto",
            "anim": True,
            "actions": True,
            "effects": True,
            "suggest": True,
            "timer": True,
            "stream": True,
            "quiet": False,
            "quiet_from": "23:00",
            "quiet_to": "07:30",
            "timezone": self.timezone,
            "auto_topic": False,
            "voice_lock": True,
        }

    @classmethod
    def from_env(
        cls,
        *,
        state_dir: str | Path | None = None,
        cli_mode: bool = False,
    ) -> BridgeConfig:
        """Build a BridgeConfig from environment variables with safe defaults."""
        raw_state = (
            str(state_dir)
            if state_dir is not None
            else os.environ.get("TG_STATE", DEFAULT_STATE_DIR)
        )
        owner_id = _env_int("TG_OWNER_ID", DEFAULT_OWNER_ID)
        bot_id = _env_int("TG_BOT_ID", DEFAULT_BOT_ID)
        bot_username = os.environ.get("TG_BOT_USERNAME", DEFAULT_BOT_USERNAME).lstrip("@")
        timezone = os.environ.get("TG_TIMEZONE", DEFAULT_TIMEZONE)
        api_host = os.environ.get("TG_HOST", DEFAULT_API_HOST)
        credential_id = os.environ.get("TG_CRED", DEFAULT_CREDENTIAL_ID)
        sync_bg = os.environ.get("TG_SYNC_BG", "") == "1"
        return cls(
            owner_id=owner_id,
            bot_username=bot_username,
            bot_id=bot_id,
            timezone=timezone,
            api_host=api_host,
            credential_id=credential_id,
            state_dir=Path(os.path.expanduser(raw_state)),
            sync_bg=sync_bg,
            cli_mode=cli_mode,
        )


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def task_key(chat_id: int | str, message_id: int | str) -> str:
    """Return canonical per-chat message key (message_id is only unique per chat)."""
    return f"{chat_id}:{message_id}"
