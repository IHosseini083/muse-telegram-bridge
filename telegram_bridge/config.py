"""Centralized typed configuration, paths, limits, and constants for the Telegram bridge."""

from __future__ import annotations

import json
import os
import re
import stat
import urllib.parse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, cast

from telegram_bridge.errors import SecurityError, ValidationError
from telegram_bridge.models import UserSettings
from telegram_bridge.tz import validate_timezone

# Placeholder defaults — the bridge FAILS CLOSED until real values are configured via
# environment variables (TG_OWNER_ID, TG_BOT_USERNAME, TG_BOT_ID, TG_TIMEZONE) or a
# gitignored local config file (`config.local.json` in repo root or state dir).
DEFAULT_OWNER_ID: int = 0
DEFAULT_BOT_USERNAME: str = "<YOUR_BOT>"
DEFAULT_BOT_ID: int = 0
DEFAULT_TIMEZONE: str = ""
DEFAULT_API_HOST: str = "api.telegram.org"
DEFAULT_ALLOWED_API_HOSTS: tuple[str, ...] = (DEFAULT_API_HOST,)
DEFAULT_CREDENTIAL_ID: str = "custom.telegram-bot"
DEFAULT_STATE_DIR: str = "~/hooks/state/telegram"
DEFAULT_LOCAL_CONFIG_FILENAME: str = "config.local.json"
DEFAULT_CONNECTOR_BIN_DIR: str = "/opt/muse/skills/custom-connector-setup/bin"
DEFAULT_MAX_DISPATCH_ATTEMPTS: int = 5
MIN_DISPATCH_ATTEMPTS: int = 1
MAX_DISPATCH_ATTEMPTS_BOUND: int = 20
DEFAULT_UPDATE_REPO: str = "IHosseini083/muse-telegram-bridge"
PINNED_UPDATE_SIGNER: str = "IHosseini083"
PINNED_UPDATE_WORKFLOW_PREFIX: str = f"https://github.com/{DEFAULT_UPDATE_REPO}/.github/workflows/"
DEFAULT_UPDATE_CHECK_INTERVAL_HOURS: int = 24
MIN_UPDATE_CHECK_INTERVAL_HOURS: int = 1
MAX_UPDATE_CHECK_INTERVAL_HOURS: int = 168
UPDATE_CHECK_INTERVAL_CHOICES: tuple[int, ...] = (6, 12, 24, 72, 168)
UPDATE_HEALTH_CHECK_TIMEOUT_S: float = 30.0
UPDATE_TARBALL_MAX_BYTES: int = 25 * 1024 * 1024
UPDATE_MAX_UNCOMPRESSED_BYTES: int = 100 * 1024 * 1024
UPDATE_MAX_FILE_BYTES: int = 10 * 1024 * 1024
UPDATE_MAX_FILES: int = 2000
DEFAULT_PROBE_MIN_INTERVAL_MIN: int = 15
MIN_PROBE_INTERVAL_MIN: int = 5
DEFAULT_HISTORY_RETENTION_DAYS: int = 90
DEFAULT_ARCHIVE_RETENTION_DAYS: int = 30
DEFAULT_DEAD_LETTER_RETENTION_DAYS: int = 30
RETENTION_DAY_CHOICES: tuple[int, ...] = (7, 30, 90, 365)
MIN_RETENTION_DAYS: int = 1
MAX_RETENTION_DAYS: int = 3650
DEFAULT_STREAM: bool = False
DEFAULT_RICH: bool = True
DEFAULT_EPHEMERAL: bool = True
DEFAULT_VOICE_LOCK: bool = True
VOICE_REPLY_MODES: tuple[str, ...] = ("off", "auto", "always")
DEFAULT_VOICE_REPLY_MODE: str = "off"
DEFAULT_ACTIONS: bool = True
DEFAULT_SUGGEST: bool = False
DEFAULT_NOTIFY_ANSWERS: bool = True
DEFAULT_NOTIFY_APPROVALS: bool = True
DEFAULT_NOTIFY_REMINDERS: bool = True
DEFAULT_REMINDER_QUIET_HOURS: bool = False
DEFAULT_NOTIFY_BG_TASKS: bool = True
DEFAULT_NOTIFY_DIGEST: bool = True
DEFAULT_DIGEST_ENABLED: bool = False
DEFAULT_DIGEST_TIME: str = "08:00"
DEFAULT_DIGEST_QUIET_HOURS: bool = True
DEFAULT_DIGEST_NUDGE_MIN: int = 30
DEFAULT_DIGEST_MAX_PER_DAY: int = 4
DIGEST_TIME_CHOICES: tuple[str, ...] = (
    "07:00",
    "08:00",
    "09:00",
    "10:00",
    "12:00",
    "18:00",
    "20:00",
)
DIGEST_NUDGE_CHOICES: tuple[int, ...] = (0, 15, 30, 60, 120)
DIGEST_MAX_PER_DAY_CHOICES: tuple[int, ...] = (2, 4, 6, 10)
DEFAULT_STATUS_VERBOSITY: Literal["quiet", "normal", "verbose", "log"] = "normal"
DEFAULT_QUIET_FROM: str = "23:00"
DEFAULT_QUIET_TO: str = "07:30"
COMMON_TIMEZONES: tuple[tuple[str, str], ...] = (
    ("Asia/Tehran", "Tehran"),
    ("Europe/Istanbul", "Istanbul"),
    ("Asia/Dubai", "Dubai"),
    ("Europe/London", "London"),
    ("Europe/Berlin", "Berlin"),
    ("America/New_York", "New York"),
    ("America/Los_Angeles", "Los Angeles"),
    ("Asia/Tokyo", "Tokyo"),
    ("Australia/Sydney", "Sydney"),
    ("UTC", "UTC"),
)
QUIET_HOUR_CHOICES: tuple[str, ...] = (
    "21:00",
    "22:00",
    "23:00",
    "00:00",
    "06:00",
    "07:00",
    "07:30",
    "08:00",
    "09:00",
)
LENGTH_CHOICES: tuple[str, ...] = ("short", "normal", "detailed")

DEFAULT_BACKUP_ENABLED: bool = True
DEFAULT_BACKUP_TIMEZONE: str = "UTC"
DEFAULT_BACKUP_SCHEDULE_MODE: Literal["off", "interval", "daily", "weekly"] = "off"
DEFAULT_BACKUP_INTERVAL_HOURS: int = 24
MIN_BACKUP_INTERVAL_HOURS: int = 1
MAX_BACKUP_INTERVAL_HOURS: int = 720
BACKUP_INTERVAL_CHOICES: tuple[int, ...] = (6, 12, 24, 48)
DEFAULT_BACKUP_DAILY_TIME: str = "03:00"
BACKUP_DAILY_TIME_CHOICES: tuple[str, ...] = (
    "00:00",
    "03:00",
    "06:00",
    "09:00",
    "12:00",
    "18:00",
    "21:00",
    "23:00",
)
DEFAULT_BACKUP_WEEKLY_DAY: int = 4  # Python weekday: 0=Mon..6=Sun; 4=Friday
DEFAULT_BACKUP_WEEKLY_TIME: str = "03:00"
DEFAULT_BACKUP_KEEP_N: int = 7
MIN_BACKUP_KEEP_N: int = 1
MAX_BACKUP_KEEP_N: int = 100
BACKUP_KEEP_N_CHOICES: tuple[int, ...] = (3, 5, 7, 14, 30)
DEFAULT_BACKUP_SEND_ZIP: bool = True
DEFAULT_BACKUP_TIER: Literal["vital", "full"] = "vital"
BACKUP_LATE_THRESHOLD_S: float = 300.0
BACKUP_SCHEDULE_MODES: tuple[str, ...] = ("off", "interval", "daily", "weekly")
BACKUP_TIERS: tuple[str, ...] = ("vital", "full")

_HOSTNAME_RE = re.compile(r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
_CREDENTIAL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_UPDATE_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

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
        "sendRichMessage",
        "sendPhoto",
        "sendVideo",
        "sendAnimation",
        "sendDocument",
        "sendAudio",
        "sendVoice",
        "sendVideoNote",
        "sendSticker",
        "sendLocation",
        "sendMediaGroup",
        "sendPoll",
        "copyMessage",
        "forwardMessage",
    }
)

HIGH_RISK_APPROVAL_CATEGORIES: frozenset[str] = frozenset(
    {
        "fs_delete",
        "delete",
        "payments",
        "payment",
        "purchase",
        "auth",
        "credentials",
        "secrets",
        "system_exec",
        "deploy_prod",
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
    "topics.jsonl": 500,
    "sent_files.jsonl": 500,
    "tool_progress.jsonl": 1000,
}

GZIP_ARCHIVE_LOGS: frozenset[str] = frozenset({"history.jsonl", "inbox.archive.jsonl"})

StatusVerbosity = Literal["quiet", "normal", "verbose", "log"]
STATUS_VERBOSITY_LEVELS: tuple[StatusVerbosity, ...] = ("quiet", "normal", "verbose", "log")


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
    typewriter_min_chars: int = 60
    typewriter_max_chars: int = 3600
    # Bot API 10.5 Rich Messages limits
    rich_max_chars: int = 32_768
    rich_max_blocks: int = 500
    rich_max_nesting: int = 16
    rich_max_media: int = 50
    rich_max_table_cols: int = 20
    inbox_max_items: int = 200
    inbox_overflow_max_items: int = 500  # Max backlog in inbox.overflow.jsonl (700 total w/ inbox)
    voice_max_duration_s: int = 1800  # 30 min pre-check cap before queuing async voice download
    pending_max_items: int = 100
    processed_updates_max: int = 2000
    sent_idempotency_max: int = 500
    dead_letter_max_items: int = 200
    old_gz_max_bytes: int = 5 * 1024 * 1024
    poll_batch_limit: int = 100
    topic_name_max: int = 128
    log_max_bytes: int = 512 * 1024
    log_backup_count: int = 3


@dataclass(frozen=True, slots=True)
class BridgeTiming:
    """Timeouts, intervals, TTLs, and hysteresis thresholds.

    Watchdog budget (single aligned hierarchy):
    - getUpdates long-poll: poll_timeout_s=50s < poll_http_timeout_s=65s (+15s transport slack)
    - Poll thread freshness: loop_hb_stale_s=90s (+25s above poll_http_timeout_s)
    - Internal poll-wedge exit(75): poll_wedge_threshold_s=95s, probe every 30s, 3 strikes (~155s)
    - Systemd liveness: dedicated trivial watchdog thread pings sd_notify every 10s
      (1/3 of systemd WatchdogSec=30s; ensure-listener.sh treats listener.heartbeat < 45s as alive)
    - Non-critical health API calls: bounded to health_api_timeout_s=8s
    """

    poll_timeout_s: int = 50
    poll_album_timeout_s: int = 1
    http_timeout_s: int = 40
    poll_http_timeout_s: int = 65
    health_api_timeout_s: int = 8
    upload_timeout_s: int = 120
    download_timeout_s: int = 60
    retry_429_max_attempts: int = 2
    retry_429_cap_s: int = 30
    backoff_initial_s: float = 1.0
    backoff_max_s: float = 30.0
    auth_error_sleep_s: float = 30.0
    conflict_error_sleep_s: float = 5.0
    album_buffer_s: float = 1.2
    album_max_wait_s: float = 10.0
    thinking_edit_interval_s: float = 3.5
    thinking_draft_interval_s: float = 1.6
    draft_min_interval_s: float = 0.5  # Hard ceiling: max 2 draft calls/sec per chat
    draft_keepalive_interval_s: float = 10.0  # Keepalive refresh well under ~30s draft expiry
    typewriter_frame_interval_s: float = 0.50  # Matches 0.5s per-chat draft ceiling
    typewriter_max_total_s: float = 1.1  # Hard cap on total typewriter reveal latency
    typewriter_fractions: tuple[float, ...] = (0.30, 0.65, 0.90)
    profile_sync_ttl_s: float = 86400.0  # Re-sync unchanged bot profile at most once per 24h
    thinking_tick_s: float = 1.5
    thinking_timeout_s: float = 600.0
    thinking_done_retention_s: float = 3600.0
    health_tick_s: float = 3.0
    watchdog_notify_interval_s: float = 10.0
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
    approval_min_ttl_s: int = 30
    approval_max_ttl_s: int = 900  # 15 min hard cap on approval cards
    session_grant_ttl_s: float = 7200.0  # 2h max; visible/revocable in /panel
    suggestion_ttl_s: float = 86400.0  # 24h TTL for reply suggestion buttons
    mode_prompt_ttl_s: float = 600.0
    photo_menu_ttl_s: float = 120.0  # Short 2 min implicit follow-up photo attach window
    photo_menu_reply_ttl_s: float = 600.0  # 10 min window for explicit reply-to-photo attach
    reminder_late_s: float = 300.0
    reminder_retry_s: float = 30.0
    reminder_retry_cap_s: float = 1800.0
    reminder_claim_lease_s: float = 120.0
    reminder_max_attempts: int = 5
    reminder_snooze_s: float = 600.0
    timer_threshold_s: float = 45.0
    export_retention_s: float = 7 * 86400.0
    tmp_file_retention_s: float = 86400.0
    muse_online_fresh_s: float = 300.0
    wake_grace_s: float = 20.0
    short_desc_cooldown_s: float = 60.0
    stale_tmp_age_s: float = 300.0
    stale_lock_age_s: float = 300.0
    poll_wedge_threshold_s: float = 95.0
    watchdog_probe_interval_s: float = 30.0
    watchdog_max_strikes: int = 3
    dlq_replay_lease_s: float = 120.0
    send_claim_lease_s: float = 120.0
    group_allowance_ttl_s: float = 1800.0  # 30 min expiring owner-invoked group window
    update_confirm_ttl_s: float = 600.0  # 10 min TTL for digest-bound update confirm tokens
    transcript_ttl_s: float = 86400.0  # 24h TTL for voice transcript echo action records
    asleep_ack_cooldown_s: float = 300.0  # Rate-limit quiet-mode asleep queued acks (1/5 min)
    dashboard_refresh_interval_s: float = 30.0  # Min seconds between pinned dashboard edits
    backup_min_interval_s: float = 1.0  # Per-chat backup flood-safety spacing
    backup_restore_ttl_s: float = 600.0  # 10 min TTL for staged restore confirmations
    backup_nl_confirm_ttl_s: float = 600.0  # 10 min TTL for NL schedule confirmations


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
    def drain_lock(self) -> Path:
        # Shared lock name with hooks/telegram-inbox.sh and heartbeat probe drain
        return self.state_dir / "drain.lock"

    @property
    def inbox_overflow(self) -> Path:
        return self.state_dir / "inbox.overflow.jsonl"

    @property
    def inbox_drained(self) -> Path:
        return self.state_dir / "inbox_drained.json"

    @property
    def inbox_archive(self) -> Path:
        return self.state_dir / "inbox.archive.jsonl"

    @property
    def dispatch_journal(self) -> Path:
        return self.state_dir / "dispatch_journal.json"

    @property
    def pending_updates(self) -> Path:
        return self.state_dir / "pending_updates.json"

    @property
    def voice_pending(self) -> Path:
        return self.state_dir / "voice_pending.json"

    @property
    def digest(self) -> Path:
        return self.state_dir / "digest.json"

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
    def topic_projects(self) -> Path:
        return self.state_dir / "topic_projects.json"

    @property
    def muse_continuity(self) -> Path:
        return self.state_dir / "muse_continuity.json"

    @property
    def file_provenance(self) -> Path:
        return self.state_dir / "file_provenance.json"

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
    def quick_menu(self) -> Path:
        return self.state_dir / "quick_menu.json"

    @property
    def transcripts(self) -> Path:
        return self.state_dir / "transcripts.json"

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
    def draft_rate(self) -> Path:
        return self.state_dir / "draft_rate.json"

    @property
    def heartbeat(self) -> Path:
        return self.state_dir / "heartbeat.json"

    @property
    def metrics(self) -> Path:
        return self.state_dir / "metrics.json"

    @property
    def profile_sync(self) -> Path:
        return self.state_dir / "profile_sync.json"

    @property
    def processed_updates(self) -> Path:
        return self.state_dir / "processed_updates.json"

    @property
    def dispatch_attempts(self) -> Path:
        return self.state_dir / "dispatch_attempts.json"

    @property
    def dead_letter(self) -> Path:
        return self.state_dir / "dead_letter.json"

    @property
    def sent_idempotency(self) -> Path:
        return self.state_dir / "sent_idempotency.json"

    @property
    def albums_pending(self) -> Path:
        return self.state_dir / "albums_pending.json"

    @property
    def bridge_log(self) -> Path:
        return self.state_dir / "bridge.log"

    @property
    def exports_dir(self) -> Path:
        return self.state_dir / "exports"

    @property
    def muse_presence(self) -> Path:
        return self.state_dir / "muse_presence.json"

    @property
    def muse_heartbeat(self) -> Path:
        return self.state_dir / "muse.heartbeat"

    @property
    def probe_heartbeat(self) -> Path:
        return self.state_dir / "probe.heartbeat"

    @property
    def probe_cron_heartbeat(self) -> Path:
        return self.state_dir / "probe.cron.heartbeat"

    @property
    def tool_progress(self) -> Path:
        return self.state_dir / "tool_progress.jsonl"

    @property
    def voice_dir(self) -> Path:
        return self.state_dir / "voice"

    @property
    def update_state(self) -> Path:
        return self.state_dir / "update_state.json"

    @property
    def update_backups_dir(self) -> Path:
        return self.state_dir / "update_backups"

    @property
    def restart_request(self) -> Path:
        return self.state_dir / "restart-request.json"

    @property
    def onboarding(self) -> Path:
        return self.state_dir / "onboarding.json"

    @property
    def dashboard(self) -> Path:
        return self.state_dir / "dashboard.json"

    @property
    def schedules(self) -> Path:
        return self.state_dir / "schedules.json"

    @property
    def semantic_index(self) -> Path:
        return self.state_dir / "semantic_index.json"

    @property
    def probe105_status(self) -> Path:
        return self.state_dir / "probe105_status.json"

    @property
    def backup_state(self) -> Path:
        return self.state_dir / "backup_state.json"

    @property
    def backup_staging_dir(self) -> Path:
        return self.state_dir / "backup_staging"

    @property
    def backup_run_lock(self) -> Path:
        return self.state_dir / "backup_run.lock"


def validate_api_host(
    host: str,
    allowed_hosts: Sequence[str] | frozenset[str] = DEFAULT_ALLOWED_API_HOSTS,
) -> str:
    """Validate Telegram API hostname syntax and enforce explicit host allowlist."""
    if not host or any(ord(ch) < 32 or ch.isspace() for ch in host):
        raise SecurityError("invalid api_host: empty or contains whitespace/control characters")
    if any(tok in host for tok in ("://", "/", "\\", "?", "#", "@", ":")):
        raise SecurityError("invalid api_host: scheme, port, path, or userinfo forbidden")
    clean = host.lower()
    if not _HOSTNAME_RE.match(clean):
        raise SecurityError(f"invalid api_host hostname syntax: {clean[:80]}")
    allowed_norm = {str(h).strip().lower() for h in allowed_hosts if str(h).strip()}
    if not allowed_norm or clean not in allowed_norm:
        raise SecurityError(f"api_host is not in allowed_api_hosts: {clean}")
    return clean


def validate_update_repo(repo: str, *, allow_custom: bool = False) -> str:
    """Validate GitHub update repository slug and require explicit opt-in for non-default repos."""
    clean = (repo or "").strip()
    if not clean or any(ord(ch) < 32 or ch.isspace() for ch in clean):
        raise SecurityError("invalid update_repo: empty or contains whitespace/control characters")
    if not _UPDATE_REPO_RE.match(clean):
        raise SecurityError(f"invalid update_repo slug: {clean[:80]}")
    owner, name = clean.split("/", 1)
    if owner in (".", "..") or name in (".", "..") or ".." in clean:
        raise SecurityError(f"invalid update_repo traversal segment: {clean[:80]}")
    if not allow_custom and clean != DEFAULT_UPDATE_REPO:
        raise SecurityError(
            f"update_repo override '{clean}' refused (pin '{DEFAULT_UPDATE_REPO}' "
            "or set allow_custom_update_repo: true in config.local.json)"
        )
    return clean


def _validate_runtime_dir(path: Path, *, name: str, require_private: bool) -> None:
    """Reject symlinked, foreign-owned, or overly permissive runtime directories."""
    if path.is_symlink():
        raise SecurityError(f"{name} must not be a symlink: {path}")
    if not path.exists():
        return
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise SecurityError(f"cannot stat {name} ({path}): {exc}") from exc
    if not stat.S_ISDIR(st.st_mode):
        raise SecurityError(f"{name} must be a directory: {path}")
    if os.name == "posix":
        if st.st_uid != os.getuid():
            raise SecurityError(f"{name} must be owned by the current user: {path}")
        mode = stat.S_IMODE(st.st_mode)
        if require_private and (mode & 0o077) != 0:
            raise SecurityError(
                f"{name} must have private permissions (mode 0700, got {oct(mode)}): {path}"
            )
        if not require_private and (mode & 0o022) != 0:
            raise SecurityError(
                f"{name} must not be group- or world-writable (got {oct(mode)}): {path}"
            )


def validate_https_url(url: str) -> str:
    """Validate that a URL is strict HTTPS with a valid hostname and no credentials/whitespace."""
    raw = url or ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise SecurityError("url must not contain control characters")
    candidate = raw.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        raise SecurityError("url must be a valid https URL without whitespace")
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme != "https" or not parsed.hostname:
        raise SecurityError("url must be https with a valid hostname")
    if "@" in parsed.netloc or parsed.username is not None or parsed.password is not None:
        raise SecurityError("url must not embed credentials")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise SecurityError("url has invalid port") from exc
    return candidate


@dataclass(frozen=True, slots=True)
class BridgeConfig:
    """Immutable runtime configuration for the Telegram bridge."""

    owner_id: int = DEFAULT_OWNER_ID
    bot_username: str = DEFAULT_BOT_USERNAME
    bot_id: int = DEFAULT_BOT_ID
    timezone: str = DEFAULT_TIMEZONE
    api_host: str = DEFAULT_API_HOST
    allowed_api_hosts: tuple[str, ...] = DEFAULT_ALLOWED_API_HOSTS
    allowed_cli_roots: tuple[Path, ...] = ()
    credential_id: str = DEFAULT_CREDENTIAL_ID
    muse_app_url: str = ""
    update_repo: str = DEFAULT_UPDATE_REPO
    allow_custom_update_repo: bool = False
    install_dir: Path = field(default_factory=lambda: Path(__file__).resolve().parent.parent)
    state_dir: Path = field(default_factory=lambda: Path(os.path.expanduser(DEFAULT_STATE_DIR)))
    muse_home: Path = field(default_factory=Path.home)
    sync_bg: bool = False
    cli_mode: bool = False
    limits: TelegramLimits = field(default_factory=TelegramLimits)
    timing: BridgeTiming = field(default_factory=BridgeTiming)

    @property
    def paths(self) -> BridgePaths:
        return BridgePaths(self.state_dir)

    @property
    def is_owner_configured(self) -> bool:
        """Return True only when owner_id is a valid positive Telegram user ID."""
        return (
            isinstance(self.owner_id, int)
            and not isinstance(self.owner_id, bool)
            and self.owner_id > 0
        )

    @property
    def is_bot_username_configured(self) -> bool:
        """Return True only when bot_username is non-empty and not a placeholder."""
        name = self.bot_username.strip()
        return bool(name) and not name.startswith("<") and not name.endswith(">")

    @property
    def is_timezone_configured(self) -> bool:
        """Return True only when timezone is explicitly configured with a valid IANA name."""
        name = self.timezone.strip()
        if not name or (name.startswith("<") and name.endswith(">")):
            return False
        try:
            validate_timezone(name)
        except ValidationError:
            return False
        return True

    def validate_runtime(self) -> None:
        """Fail closed if identity, timezone, host/repo pins, or runtime dirs are unsafe."""
        if not self.is_owner_configured:
            raise SecurityError(
                "TG_OWNER_ID / config.local.json owner_id is not configured "
                "(must be a positive numeric Telegram user ID; refusing to start)."
            )
        if not self.is_bot_username_configured:
            raise SecurityError(
                "TG_BOT_USERNAME / config.local.json bot_username is not configured "
                "(replace <YOUR_BOT> placeholder before starting)."
            )
        if not self.timezone.strip():
            raise ValidationError(
                "TG_TIMEZONE / config.local.json timezone is not configured "
                "(must be a valid IANA timezone such as Asia/Tehran or UTC; refusing to start)."
            )
        validate_timezone(self.timezone)
        validate_api_host(self.api_host, self.allowed_api_hosts)
        cred_clean = self.credential_id.strip()
        if not _CREDENTIAL_ID_RE.match(cred_clean):
            raise SecurityError(f"invalid credential_id syntax: {cred_clean[:64]}")
        validate_update_repo(self.update_repo, allow_custom=self.allow_custom_update_repo)
        _validate_runtime_dir(self.state_dir, name="state_dir", require_private=True)
        _validate_runtime_dir(self.install_dir, name="install_dir", require_private=False)

    def default_user_settings(self) -> UserSettings:
        """Return a typed UserSettings snapshot with bridge defaults."""
        return {
            "length": "normal",
            "language": "auto",
            "actions": DEFAULT_ACTIONS,
            "effects": True,
            "suggest": DEFAULT_SUGGEST,
            "timer": True,
            "stream": DEFAULT_STREAM,
            "rich": DEFAULT_RICH,
            "ephemeral": DEFAULT_EPHEMERAL,
            "quiet": False,
            "quiet_from": DEFAULT_QUIET_FROM,
            "quiet_to": DEFAULT_QUIET_TO,
            "notify_answers": DEFAULT_NOTIFY_ANSWERS,
            "notify_approvals": DEFAULT_NOTIFY_APPROVALS,
            "notify_reminders": DEFAULT_NOTIFY_REMINDERS,
            "reminder_quiet_hours": DEFAULT_REMINDER_QUIET_HOURS,
            "notify_bg_tasks": DEFAULT_NOTIFY_BG_TASKS,
            "notify_digest": DEFAULT_NOTIFY_DIGEST,
            "digest_enabled": DEFAULT_DIGEST_ENABLED,
            "digest_time": DEFAULT_DIGEST_TIME,
            "digest_quiet_hours": DEFAULT_DIGEST_QUIET_HOURS,
            "digest_nudge_min": DEFAULT_DIGEST_NUDGE_MIN,
            "digest_max_per_day": DEFAULT_DIGEST_MAX_PER_DAY,
            "timezone": self.timezone,
            "auto_topic": False,
            "max_dispatch_attempts": DEFAULT_MAX_DISPATCH_ATTEMPTS,
            "voice_lock": DEFAULT_VOICE_LOCK,
            "voice_reply_mode": DEFAULT_VOICE_REPLY_MODE,
            "voice_reply_chats": {},
            "status_verbosity": DEFAULT_STATUS_VERBOSITY,
            "busy_ack": True,
            "presence_short_desc": True,
            "wake_notice": False,
            "heartbeat_enabled": False,
            "lease_duration_min": 120,
            "inactivity_cutoff_hours": 12,
            "sleep_quiet_from": "00:00",
            "sleep_quiet_to": "07:00",
            "idle_threshold_day_min": 240,
            "idle_threshold_night_min": 90,
            "probe_min_interval_min": DEFAULT_PROBE_MIN_INTERVAL_MIN,
            "max_wakes_per_day": None,
            "task_no_progress_s": 900,
            "learned_routine_enabled": False,
            "auto_update": False,
            "auto_apply": False,
            "update_check_interval_hours": DEFAULT_UPDATE_CHECK_INTERVAL_HOURS,
            "history_retention_days": DEFAULT_HISTORY_RETENTION_DAYS,
            "archive_retention_days": DEFAULT_ARCHIVE_RETENTION_DAYS,
            "dead_letter_retention_days": DEFAULT_DEAD_LETTER_RETENTION_DAYS,
            "backup": cast(
                Any,
                default_backup_settings(
                    self.timezone or DEFAULT_BACKUP_TIMEZONE,
                    timezone_source="detected" if self.timezone else "fallback",
                ),
            ),
        }

    def default_settings(self) -> dict[str, Any]:
        """Return a fresh copy of the default user settings dictionary."""
        return cast(dict[str, Any], dict(self.default_user_settings()))

    @classmethod
    def from_env(
        cls,
        *,
        state_dir: str | Path | None = None,
        config_file: str | Path | None = None,
        cli_mode: bool = False,
    ) -> BridgeConfig:
        """Build a BridgeConfig from env vars > config.local.json > placeholder defaults."""
        initial_state = (
            Path(os.path.expanduser(str(state_dir)))
            if state_dir is not None
            else Path(os.path.expanduser(os.environ.get("TG_STATE", DEFAULT_STATE_DIR)))
        )
        local = load_local_config(config_file=config_file, state_dir=initial_state)

        final_state_raw = (
            str(state_dir)
            if state_dir is not None
            else os.environ.get("TG_STATE") or str(local.get("state_dir") or DEFAULT_STATE_DIR)
        )
        owner_id = _env_int("TG_OWNER_ID", _as_int(local.get("owner_id"), DEFAULT_OWNER_ID))
        bot_id = _env_int("TG_BOT_ID", _as_int(local.get("bot_id"), DEFAULT_BOT_ID))
        bot_username = (
            (
                os.environ.get("TG_BOT_USERNAME")
                or str(local.get("bot_username") or DEFAULT_BOT_USERNAME)
            )
            .strip()
            .lstrip("@")
        )
        timezone = (
            os.environ.get("TG_TIMEZONE") or str(local.get("timezone") or DEFAULT_TIMEZONE)
        ).strip()
        api_host = (
            os.environ.get("TG_HOST") or str(local.get("api_host") or DEFAULT_API_HOST)
        ).strip()
        raw_allowed_hosts = local.get("allowed_api_hosts")
        if isinstance(raw_allowed_hosts, (list, tuple)):
            parsed_hosts = tuple(
                str(item).strip().lower() for item in raw_allowed_hosts if str(item).strip()
            )
            allowed_api_hosts = parsed_hosts or DEFAULT_ALLOWED_API_HOSTS
        else:
            allowed_api_hosts = DEFAULT_ALLOWED_API_HOSTS
        credential_id = (
            os.environ.get("TG_CRED") or str(local.get("credential_id") or DEFAULT_CREDENTIAL_ID)
        ).strip()
        muse_app_url = (
            os.environ.get("TG_MUSE_APP_URL") or str(local.get("muse_app_url") or "")
        ).strip()
        update_repo = (
            os.environ.get("TG_UPDATE_REPO") or str(local.get("update_repo") or DEFAULT_UPDATE_REPO)
        ).strip()
        allow_custom_update_repo = local.get("allow_custom_update_repo") is True
        raw_install_dir = (
            os.environ.get("TG_INSTALL_DIR") or str(local.get("install_dir") or "")
        ).strip()
        install_dir = (
            Path(os.path.expanduser(raw_install_dir))
            if raw_install_dir
            else Path(__file__).resolve().parent.parent
        )
        raw_muse_home = (
            os.environ.get("TG_MUSE_HOME") or str(local.get("muse_home") or "")
        ).strip()
        muse_home = Path(os.path.expanduser(raw_muse_home)) if raw_muse_home else Path.home()
        raw_cli_roots_env = os.environ.get("TG_ALLOWED_CLI_ROOTS", "").strip()
        if raw_cli_roots_env:
            allowed_cli_roots = tuple(
                Path(os.path.expanduser(part.strip()))
                for part in raw_cli_roots_env.split(os.pathsep)
                if part.strip()
            )
        else:
            raw_cli_roots = local.get("allowed_cli_roots")
            if isinstance(raw_cli_roots, (list, tuple)):
                allowed_cli_roots = tuple(
                    Path(os.path.expanduser(str(item).strip()))
                    for item in raw_cli_roots
                    if str(item).strip()
                )
            else:
                allowed_cli_roots = ()
        sync_bg = os.environ.get("TG_SYNC_BG", "") == "1"
        return cls(
            owner_id=owner_id,
            bot_username=bot_username,
            bot_id=bot_id,
            timezone=timezone,
            api_host=api_host,
            allowed_api_hosts=allowed_api_hosts,
            allowed_cli_roots=allowed_cli_roots,
            credential_id=credential_id,
            muse_app_url=muse_app_url,
            update_repo=update_repo,
            allow_custom_update_repo=allow_custom_update_repo,
            install_dir=install_dir,
            state_dir=Path(os.path.expanduser(final_state_raw)),
            muse_home=muse_home,
            sync_bg=sync_bg,
            cli_mode=cli_mode,
        )


def load_local_config(
    *,
    config_file: str | Path | None = None,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Load optional gitignored `config.local.json` overrides if present.

    Search order: explicit `config_file` > `TG_CONFIG` env var >
    `<repo_root>/config.local.json` > `<state_dir>/config.local.json`.
    """
    candidates: list[Path] = []
    if config_file is not None:
        candidates.append(Path(os.path.expanduser(str(config_file))))
    else:
        env_cfg = os.environ.get("TG_CONFIG")
        if env_cfg:
            candidates.append(Path(os.path.expanduser(env_cfg)))
        repo_root = Path(__file__).resolve().parent.parent
        candidates.append(repo_root / DEFAULT_LOCAL_CONFIG_FILENAME)
        if state_dir is not None:
            candidates.append(state_dir / DEFAULT_LOCAL_CONFIG_FILENAME)

    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if isinstance(raw, dict):
            return raw
    return {}


def _as_int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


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


def is_stream_env_disabled() -> bool:
    """Return True when TG_NO_STREAM=1 hard-overrides settings.stream."""
    return os.environ.get("TG_NO_STREAM", "").strip() == "1"


def is_streaming_enabled(settings: Mapping[str, Any]) -> bool:
    """Return True when draft streaming is allowed by both env and user settings."""
    if is_stream_env_disabled():
        return False
    return bool(settings.get("stream", DEFAULT_STREAM))


def is_rich_env_disabled() -> bool:
    """Return True when TG_NO_RICH=1 hard-overrides settings.rich."""
    return os.environ.get("TG_NO_RICH", "").strip() == "1"


def is_rich_enabled(settings: Mapping[str, Any]) -> bool:
    """Return True when Bot API 10.5 Rich Messages are allowed by env and user settings."""
    if is_rich_env_disabled():
        return False
    return bool(settings.get("rich", DEFAULT_RICH))


def is_ephemeral_env_disabled() -> bool:
    """Return True when TG_NO_EPHEMERAL=1 hard-overrides settings.ephemeral."""
    return os.environ.get("TG_NO_EPHEMERAL", "").strip() == "1"


def is_ephemeral_enabled(settings: Mapping[str, Any]) -> bool:
    """Return True when Bot API 10.5 ephemeral messages are allowed by env and user settings."""
    if is_ephemeral_env_disabled():
        return False
    return bool(settings.get("ephemeral", DEFAULT_EPHEMERAL))


def is_voice_env_disabled() -> bool:
    """Return True when TG_NO_VOICE=1 hard-overrides unlocking voice input."""
    return os.environ.get("TG_NO_VOICE", "").strip() == "1"


def normalize_voice_reply_mode(value: Any) -> str:
    """Normalize per-chat/default voice reply mode (`off|auto|always`)."""
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("off", "none", "false"):
            return "off"
        if low in ("auto", "voice", "mirror"):
            return "auto"
        if low in ("always", "on", "true"):
            return "always"
    return DEFAULT_VOICE_REPLY_MODE


def normalize_status_verbosity(value: Any) -> StatusVerbosity:
    """Normalize status verbosity; unrecognized values fail safe to 'quiet'."""
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("quiet", "off"):
            return "quiet"
        if low == "normal":
            return "normal"
        if low == "verbose":
            return "verbose"
        if low == "log":
            return "log"
    return "quiet"


def resolve_max_dispatch_attempts(settings: Mapping[str, Any]) -> int:
    """Return the validated, bounded retry cap for failing owner update dispatches."""
    raw = settings.get("max_dispatch_attempts", DEFAULT_MAX_DISPATCH_ATTEMPTS)
    if isinstance(raw, bool):
        return DEFAULT_MAX_DISPATCH_ATTEMPTS
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            val = int(raw.strip())
        except ValueError:
            return DEFAULT_MAX_DISPATCH_ATTEMPTS
    else:
        return DEFAULT_MAX_DISPATCH_ATTEMPTS
    return max(MIN_DISPATCH_ATTEMPTS, min(MAX_DISPATCH_ATTEMPTS_BOUND, val))


def normalize_bool_setting(value: Any, default: bool = False) -> bool:
    """Return True only when value is literally True; unrecognized values fail safe to default."""
    if value is True:
        return True
    if value is False:
        return False
    return default


def normalize_update_check_interval_hours(value: Any) -> int:
    """Normalize auto-update check interval hours; invalid values fall back to default."""
    if isinstance(value, bool):
        return DEFAULT_UPDATE_CHECK_INTERVAL_HOURS
    if isinstance(value, int):
        val = value
    elif isinstance(value, str) and value.strip():
        try:
            val = int(value.strip())
        except ValueError:
            return DEFAULT_UPDATE_CHECK_INTERVAL_HOURS
    else:
        return DEFAULT_UPDATE_CHECK_INTERVAL_HOURS
    return max(MIN_UPDATE_CHECK_INTERVAL_HOURS, min(MAX_UPDATE_CHECK_INTERVAL_HOURS, val))


def normalize_probe_min_interval_min(value: Any) -> int:
    """Normalize probe minimum interval in minutes; invalid values fall back to default."""
    if isinstance(value, bool):
        return DEFAULT_PROBE_MIN_INTERVAL_MIN
    if isinstance(value, int):
        val = value
    elif isinstance(value, str) and value.strip():
        try:
            val = int(value.strip())
        except ValueError:
            return DEFAULT_PROBE_MIN_INTERVAL_MIN
    else:
        return DEFAULT_PROBE_MIN_INTERVAL_MIN
    if val <= 0:
        return DEFAULT_PROBE_MIN_INTERVAL_MIN
    return max(MIN_PROBE_INTERVAL_MIN, val)


def derive_max_probes_per_day(
    probe_min_interval_min: Any = DEFAULT_PROBE_MIN_INTERVAL_MIN,
) -> int:
    """Derive maximum daily probes from probe interval (e.g. 15m -> 96/day, 30m -> 48/day)."""
    interval_min = normalize_probe_min_interval_min(probe_min_interval_min)
    return max(1, (24 * 60) // interval_min)


def resolve_max_probes_per_day(settings: Mapping[str, Any]) -> int:
    """Return explicit positive override for `max_wakes_per_day`, else interval-derived cap."""
    raw = settings.get("max_wakes_per_day")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = int(raw.strip())
        except ValueError:
            parsed = 0
        if parsed > 0:
            return parsed
    return derive_max_probes_per_day(settings.get("probe_min_interval_min"))


def normalize_retention_days(value: Any, fallback: int) -> int:
    """Normalize a retention-days setting; invalid values fall back to `fallback`."""
    if isinstance(value, bool):
        return fallback
    if isinstance(value, int):
        val = value
    elif isinstance(value, str) and value.strip():
        try:
            val = int(value.strip())
        except ValueError:
            return fallback
    else:
        return fallback
    if val <= 0:
        return fallback
    return max(MIN_RETENTION_DAYS, min(MAX_RETENTION_DAYS, val))


_PERSIAN_ARABIC_DIGITS_CFG = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def normalize_digest_time(value: Any) -> str:
    """Normalize digest local clock `HH:MM` (accepts Persian/Arabic digits)."""
    if not isinstance(value, str):
        return DEFAULT_DIGEST_TIME
    cleaned = value.strip().translate(_PERSIAN_ARABIC_DIGITS_CFG)
    parts = cleaned.split(":", 1)
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return DEFAULT_DIGEST_TIME
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return DEFAULT_DIGEST_TIME
    return f"{hour:02d}:{minute:02d}"


def normalize_digest_nudge_min(value: Any) -> int:
    """Normalize deadline-nudge lead window in minutes (`0` off or `5..720`)."""
    if isinstance(value, bool):
        return DEFAULT_DIGEST_NUDGE_MIN
    if isinstance(value, int):
        val = value
    elif isinstance(value, str) and value.strip():
        cleaned = value.strip().translate(_PERSIAN_ARABIC_DIGITS_CFG)
        if not cleaned.isdigit():
            return DEFAULT_DIGEST_NUDGE_MIN
        val = int(cleaned)
    else:
        return DEFAULT_DIGEST_NUDGE_MIN
    if val == 0:
        return 0
    return max(5, min(720, val))


def normalize_digest_max_per_day(value: Any) -> int:
    """Normalize daily proactive digest/nudge frequency cap (`1..20`)."""
    if isinstance(value, bool):
        return DEFAULT_DIGEST_MAX_PER_DAY
    if isinstance(value, int):
        val = value
    elif isinstance(value, str) and value.strip():
        cleaned = value.strip().translate(_PERSIAN_ARABIC_DIGITS_CFG)
        if not cleaned.isdigit():
            return DEFAULT_DIGEST_MAX_PER_DAY
        val = int(cleaned)
    else:
        return DEFAULT_DIGEST_MAX_PER_DAY
    return max(1, min(20, val))


BACKUP_TIMEZONE_SOURCES: tuple[str, ...] = ("user_set", "detected", "fallback")


def default_backup_settings(
    timezone: str = DEFAULT_BACKUP_TIMEZONE,
    *,
    timezone_source: str = "fallback",
) -> dict[str, Any]:
    """Return a fresh copy of the default `settings.backup` dictionary."""
    tz_clean = (timezone or "").strip()
    source = timezone_source if timezone_source in BACKUP_TIMEZONE_SOURCES else "fallback"
    if not tz_clean:
        tz_clean = DEFAULT_BACKUP_TIMEZONE
        source = "fallback"
    else:
        try:
            validate_timezone(tz_clean)
        except ValidationError:
            tz_clean = DEFAULT_BACKUP_TIMEZONE
            source = "fallback"
    return {
        "enabled": DEFAULT_BACKUP_ENABLED,
        "schedule_mode": DEFAULT_BACKUP_SCHEDULE_MODE,
        "interval_hours": DEFAULT_BACKUP_INTERVAL_HOURS,
        "daily_time": DEFAULT_BACKUP_DAILY_TIME,
        "weekly_day": DEFAULT_BACKUP_WEEKLY_DAY,
        "weekly_time": DEFAULT_BACKUP_WEEKLY_TIME,
        "keep_n": DEFAULT_BACKUP_KEEP_N,
        "send_zip": DEFAULT_BACKUP_SEND_ZIP,
        "tier": DEFAULT_BACKUP_TIER,
        "timezone": tz_clean,
        "timezone_source": source,
        "last_success_ts": 0.0,
        "last_scheduled_ts": 0.0,
        "schedule_armed_ts": 0.0,
        "last_abort_ts": 0.0,
        "last_abort_due_ts": 0.0,
    }


def is_backup_env_disabled() -> bool:
    """Return True when TG_NO_BACKUP=1 hard-overrides settings.backup.enabled."""
    return os.environ.get("TG_NO_BACKUP", "").strip() == "1"


def _normalize_bounded_int(value: Any, fallback: int, *, low: int, high: int) -> int:
    if isinstance(value, bool):
        return fallback
    if isinstance(value, int):
        val = value
    elif isinstance(value, str) and value.strip():
        cleaned = value.strip().translate(_PERSIAN_ARABIC_DIGITS_CFG)
        if not cleaned.isdigit():
            return fallback
        val = int(cleaned)
    else:
        return fallback
    return max(low, min(high, val))


def _normalize_backup_hhmm(value: Any, fallback: str) -> str:
    if not isinstance(value, str):
        return fallback
    cleaned = value.strip().translate(_PERSIAN_ARABIC_DIGITS_CFG)
    parts = cleaned.split(":", 1)
    if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
        return fallback
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return fallback
    return f"{hour:02d}:{minute:02d}"


def _normalize_non_negative_float(value: Any, fallback: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return fallback
    val = float(value)
    return val if val >= 0.0 else fallback


def normalize_backup_settings(
    raw: Any,
    *,
    fallback_tz: str = DEFAULT_BACKUP_TIMEZONE,
    fallback_source: str = "fallback",
) -> dict[str, Any]:
    """Normalize and safely default a persisted `settings.backup` dictionary."""
    base = default_backup_settings(fallback_tz, timezone_source=fallback_source)
    if not isinstance(raw, Mapping):
        return base

    enabled = normalize_bool_setting(raw.get("enabled"), DEFAULT_BACKUP_ENABLED)
    raw_mode = str(raw.get("schedule_mode") or DEFAULT_BACKUP_SCHEDULE_MODE).strip().lower()
    schedule_mode = raw_mode if raw_mode in BACKUP_SCHEDULE_MODES else DEFAULT_BACKUP_SCHEDULE_MODE
    interval_hours = _normalize_bounded_int(
        raw.get("interval_hours"),
        DEFAULT_BACKUP_INTERVAL_HOURS,
        low=MIN_BACKUP_INTERVAL_HOURS,
        high=MAX_BACKUP_INTERVAL_HOURS,
    )
    daily_time = _normalize_backup_hhmm(raw.get("daily_time"), DEFAULT_BACKUP_DAILY_TIME)
    weekly_day = _normalize_bounded_int(
        raw.get("weekly_day"),
        DEFAULT_BACKUP_WEEKLY_DAY,
        low=0,
        high=6,
    )
    weekly_time = _normalize_backup_hhmm(raw.get("weekly_time"), DEFAULT_BACKUP_WEEKLY_TIME)
    keep_n = _normalize_bounded_int(
        raw.get("keep_n"),
        DEFAULT_BACKUP_KEEP_N,
        low=MIN_BACKUP_KEEP_N,
        high=MAX_BACKUP_KEEP_N,
    )
    send_zip = normalize_bool_setting(raw.get("send_zip"), DEFAULT_BACKUP_SEND_ZIP)
    raw_tier = str(raw.get("tier") or DEFAULT_BACKUP_TIER).strip().lower()
    tier = raw_tier if raw_tier in BACKUP_TIERS else DEFAULT_BACKUP_TIER

    raw_src = str(raw.get("timezone_source") or "").strip().lower()
    tz_raw = raw.get("timezone")
    if isinstance(tz_raw, str) and tz_raw.strip():
        candidate_tz = tz_raw.strip()
        try:
            validate_timezone(candidate_tz)
            tz_val = candidate_tz
            tz_src = raw_src if raw_src in BACKUP_TIMEZONE_SOURCES else base["timezone_source"]
        except ValidationError:
            tz_val = base["timezone"]
            tz_src = base["timezone_source"]
    else:
        tz_val = base["timezone"]
        tz_src = base["timezone_source"]

    return {
        "enabled": enabled,
        "schedule_mode": schedule_mode,
        "interval_hours": interval_hours,
        "daily_time": daily_time,
        "weekly_day": weekly_day,
        "weekly_time": weekly_time,
        "keep_n": keep_n,
        "send_zip": send_zip,
        "tier": tier,
        "timezone": tz_val,
        "timezone_source": tz_src,
        "last_success_ts": _normalize_non_negative_float(raw.get("last_success_ts"), 0.0),
        "last_scheduled_ts": _normalize_non_negative_float(raw.get("last_scheduled_ts"), 0.0),
        "schedule_armed_ts": _normalize_non_negative_float(raw.get("schedule_armed_ts"), 0.0),
        "last_abort_ts": _normalize_non_negative_float(raw.get("last_abort_ts"), 0.0),
        "last_abort_due_ts": _normalize_non_negative_float(raw.get("last_abort_due_ts"), 0.0),
    }


def is_backup_enabled(settings: Mapping[str, Any]) -> bool:
    """Return True when backup is allowed by both env kill-switch and settings.backup.enabled."""
    if is_backup_env_disabled():
        return False
    cfg = normalize_backup_settings(settings.get("backup"))
    return bool(cfg["enabled"])
