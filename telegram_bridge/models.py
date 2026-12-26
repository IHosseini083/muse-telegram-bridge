"""Typed boundary dataclasses and TypedDicts for Telegram updates, state, and results."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, TypedDict


class DocumentMeta(TypedDict, total=False):
    """Normalized Telegram document metadata."""

    file_id: str
    file_name: str | None
    mime_type: str | None


class VideoMeta(TypedDict, total=False):
    """Normalized Telegram video metadata."""

    file_id: str


class VoiceMeta(TypedDict, total=False):
    """Normalized Telegram voice, audio, or video_note metadata."""

    kind: str
    file_id: str
    file_unique_id: str | None
    mime_type: str | None
    duration: int | None
    file_size: int | None
    file_name: str | None
    title: str | None
    performer: str | None
    local_path: str | None
    download_error: str | None


class MusePresenceState(TypedDict, total=False):
    """Persisted verified Muse-side presence and global short-description sync state."""

    last_verified_muse_ts: float
    last_verified_source: str
    last_short_desc_state: str
    last_short_desc_ts: float
    busy_tip_shown: bool
    pending_wake_batch: dict[str, Any]
    last_asleep_ack_ts: float


class WorkerPrefs(TypedDict, total=False):
    """Resolved user preferences embedded into queued inbox items."""

    length: str
    voice_lock: bool
    voice_reply_mode: str
    reply_with_voice: bool
    status_verbosity: str
    actions: bool
    suggest: bool
    timer: bool
    stream: bool
    rich: bool
    language: str
    language_mode: str


class InboxItem(TypedDict, total=False):
    """Normalized work item written to `inbox.jsonl` and consumed by Muse workers."""

    type: str | None
    update_id: int | None
    idempotency_key: str
    correlation_id: str
    queued_at: float
    queued_during_dormancy: bool
    require_confirmation_for_sensitive: bool
    message_id: int | str | None
    chat_id: int | str
    text: str
    message_thread_id: int | None
    thinking: str
    group_title: str | None
    photo_file_id: str | None
    document: DocumentMeta
    video: VideoMeta
    voice: VoiceMeta
    audio: VoiceMeta
    video_note: VoiceMeta
    voice_media: VoiceMeta
    reply_voice: VoiceMeta
    forwarded_voice: bool
    animation_file_id: str | None
    sticker_emoji: str | None
    location: dict[str, Any]
    venue: dict[str, Any]
    contact: dict[str, Any]
    poll: dict[str, Any]
    reply_to_text: str
    reply_to_message_id: int | None
    reply_photo_file_id: str | None
    reply_document: DocumentMeta
    quoted_part: str
    forwarded_from: str
    media_group_id: str
    photos: list[str]
    documents: list[DocumentMeta]
    videos: list[VideoMeta]
    mode: str | None
    mode_options: dict[str, Any]
    action: str
    answer_text: str
    progress: list[dict[str, Any]]
    decision: str
    title: str
    plan: str
    category: str
    target: str
    action_digest: str
    amount: float | None
    inline_message_id: str | None
    inline_kind: str | None
    inline_task: str | None
    button_data: str
    button_label: str
    buttons_message_text: str
    suggested: bool
    image_action: str
    photo_attached: bool
    quick_action: str
    quick_menu_attached: bool
    attached_forward_text: str
    transcript_action: str
    queued_while_asleep: bool
    template: str
    concurrent: bool
    active_task_id: str
    active_task_text: str
    prefs: WorkerPrefs
    probe_action: dict[str, Any]
    topic_project: dict[str, Any]
    handoff_source: dict[str, Any]
    muse_action: dict[str, Any]
    scheduled_job: dict[str, Any]


class ThinkingRecord(TypedDict, total=False):
    """Per-task entry persisted in `thinking.json`."""

    chat_id: int | str
    mode: Literal["draft", "bubble", "silent"] | str
    draft_id: int | None
    bubble_id: int | None
    thread_id: int | None
    start: float
    done: bool
    last_edit: float
    last_phase: str
    phase: str
    stage: str
    tool: str
    steps: list[str]
    verbosity: str
    worker_active: bool
    busy_ack_shown: bool
    retry_until: float
    lang: str
    context_note: str


class ReminderRecord(TypedDict, total=False):
    """Persisted reminder item in `reminders.json`."""

    id: str
    ts: float
    text: str
    reply_to: int | None
    done: bool
    delivered: float
    created_tz: str
    delivering_token: str
    delivering_since: float
    claim_ts: float
    attempts: int
    failed: bool
    failed_at: float
    recurrence: str | None
    recur_hour: int
    recur_minute: int
    recur_weekday: int | None
    last_delivered: float


class ApprovalRecord(TypedDict, total=False):
    """Persisted approval request in `approvals.json`."""

    id: str
    title: str
    details: str
    plan: str
    category: str
    target: str
    amount: float | None
    action_digest: str
    scope_label: str
    risk: str
    expires: float
    ttl_s: int
    allow_session: bool
    reply_to: int | str | None
    chat_id: int | str
    card_message_id: int | None
    notified: bool
    notified_at: float


class BackupSettings(TypedDict, total=False):
    """Persisted memory backup configuration and scheduling state under `settings.backup`."""

    enabled: bool
    schedule_mode: str
    interval_hours: int
    daily_time: str
    weekly_day: int
    weekly_time: str
    keep_n: int
    send_zip: bool
    tier: str
    timezone: str
    timezone_source: str
    last_success_ts: float
    last_scheduled_ts: float
    schedule_armed_ts: float
    last_abort_ts: float
    last_abort_due_ts: float


class UserSettings(TypedDict, total=False):
    """Merged user settings stored in `settings.json`."""

    length: str
    language: str
    actions: bool
    effects: bool
    suggest: bool
    timer: bool
    stream: bool
    rich: bool
    ephemeral: bool
    quiet: bool
    quiet_from: str
    quiet_to: str
    notify_answers: bool
    notify_approvals: bool
    notify_reminders: bool
    reminder_quiet_hours: bool
    notify_bg_tasks: bool
    notify_digest: bool
    digest_enabled: bool
    digest_time: str
    digest_quiet_hours: bool
    digest_nudge_min: int
    digest_max_per_day: int
    timezone: str
    auto_topic: bool
    max_dispatch_attempts: int
    voice_lock: bool
    voice_reply_mode: str
    voice_reply_chats: dict[str, str]
    status_verbosity: str
    busy_ack: bool
    presence_short_desc: bool
    wake_notice: bool
    heartbeat_enabled: bool
    lease_duration_min: int
    inactivity_cutoff_hours: int
    sleep_quiet_from: str
    sleep_quiet_to: str
    idle_threshold_day_min: int
    idle_threshold_night_min: int
    probe_min_interval_min: int
    max_wakes_per_day: int | None
    task_no_progress_s: int
    learned_routine_enabled: bool
    auto_update: bool
    auto_apply: bool
    update_check_interval_hours: int
    history_retention_days: int
    archive_retention_days: int
    dead_letter_retention_days: int
    detected_timezone: str
    backup: BackupSettings


class ApiResult(TypedDict, total=False):
    """Typed boundary result returned by Telegram transport and gateway methods."""

    ok: bool
    result: Any
    error_code: int
    description: str
    parameters: dict[str, Any]
    error_class: str
    fallback_plain: bool
    thread_fallback: bool
    cancelled: bool
    deduplicated: bool
    in_flight: bool
    rate_limited: bool
    rate_limit_429: bool
    skipped: bool
    secret_blocked: bool


@dataclass(frozen=True, slots=True)
class UpdateEnvelope:
    """Normalized firewall classification for an incoming Telegram Update."""

    update_id: int | None
    sender_id: int | None
    kind: str | None
    chat_id: int | str | None
    raw: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class CallbackContext:
    """Typed parsed context for an incoming Telegram callback_query."""

    callback_id: Any
    data: str
    chat_id: int | str
    chat_type: str
    message_id: int | None
    thread_id: int | None
    message_text: str
    label: str
    keyboard_rows: tuple[tuple[Mapping[str, Any], ...], ...]


@dataclass(frozen=True, slots=True)
class PendingEntry:
    """Active worker task entry keyed by `f"{chat_id}:{message_id}"`."""

    task_key: str
    start_ts: float


class InlineButton(TypedDict, total=False):
    """Telegram inline keyboard button payload."""

    text: str
    data: str
    url: str
    style: str
    icon_custom_emoji_id: str
    copy_text: dict[str, str]


ButtonRows = list[list[InlineButton]]


class LatencyStats(TypedDict):
    """Rolling percentile summary for a metric series."""

    count: int
    p50: float
    p95: float
    max: float


class MetricsSnapshot(TypedDict):
    """Aggregated local counters, labeled counters, and latencies."""

    since_ts: float
    counters: dict[str, int]
    labeled: dict[str, dict[str, int]]
    latencies: dict[str, LatencyStats]


class HeartbeatWakeRecord(TypedDict):
    """Recorded wake or scheduled-probe outcome entry."""

    ts: float
    reason: str
    gap_s: float
    processed: int


class HeartbeatState(TypedDict, total=False):
    """Persisted state machine record stored in `heartbeat.json`."""

    state: str
    state_reason: str
    state_since_ts: float
    last_owner_interaction_ts: float
    last_owner_interaction_mono: float
    last_owner_boot_id: str
    lease_duration_s: float
    lease_expires_ts: float
    explicit_awake_until: float
    explicit_awake_mono_until: float
    dormant: bool
    sleep_allowed_latched: bool
    last_probe_ts: float
    consecutive_empty_probes: int
    consecutive_failed_probes: int
    last_sleep_gap_s: float
    last_sleep_gap_ts: float
    last_wake_processed: int
    last_error_class: str
    wakes: list[HeartbeatWakeRecord]
    wake_counts_by_day: dict[str, int]
    probe_counts_by_day: dict[str, int]
    last_probe_cron_ts: float
    last_probe_skip_reason: str
    last_probe_skip_ts: float
    consecutive_skipped_probes: int
    owner_hour_histogram: dict[str, int]
    learned_quiet_from: str
    learned_quiet_to: str
    learned_idle_day_min: int
    learned_idle_night_min: int
    last_watchdog_restart_ts: float
    last_watchdog_reason: str
    live_verified: bool
    probe_provisioning_state: str
    probe_id: str
    probe_schedule: str
    probe_last_verified_ts: float
    probe_requested_at: float
    probe_stale_notified_ts: float
    probe_reprovision_requested: bool


class HeartbeatSnapshot(TypedDict):
    """Structured heartbeat diagnostics snapshot for `/heartbeat`, `/diag`, and CLI."""

    enabled: bool
    state: str
    reason: str
    threshold_min: int
    timezone: str
    timezone_error: str | None
    local_time: str
    lease_expires_ts: float
    last_owner_interaction_ts: float
    cutoff_remaining_s: float
    last_sleep_gap_s: float
    wakes_24h: int
    wakes_24h_reasons: dict[str, int]
    last_wake_processed: int
    last_error_class: str
    next_probe_at: float | None
    learned_routine_enabled: bool
    owner_hour_histogram: dict[str, int]
    inbox_overflow_count: int
    probe_schedule_state: str
    last_probe_check_ts: float
    probes_today: int
    max_probes_per_day: int
    probe_cron_alive: bool
    last_probe_cron_ts: float
    last_probe_ts: float
    probe_skip_reason: str
    last_probe_skip_reason: str
    last_probe_skip_ts: float
    consecutive_skipped_probes: int
    live_verified: bool
    probe_provisioning_state: str
    probe_id: str
    probe_schedule: str
    probe_last_verified_ts: float
    pending_probe_action: dict[str, Any] | None


class ProbeResult(TypedDict, total=False):
    """JSON output returned by `bin/tg.py heartbeat-probe`."""

    ok: bool
    allowed: bool
    probed: bool
    action: str
    state: str
    reason: str
    threshold_min: int
    inbox_depth: int
    loop_hb_age_s: int
    messages: list[InboxItem]


class UpdateState(TypedDict, total=False):
    """Persisted self-update check, apply, rollback, and backup-retention state."""

    last_check: dict[str, Any]
    last_update: dict[str, Any]
    last_rollback: dict[str, Any]
    last_notified_tag: str
    retained_backup_path: str
    backup_owner_confirmed: bool


class DigestItem(TypedDict, total=False):
    """Worker-supplied brief entry stored inside `digest.json`."""

    id: str
    kind: str
    title: str
    date: str
    detail: str
    created_at: float


class DigestState(TypedDict, total=False):
    """Persisted proactive digest, deadline-nudge, and background-task counter state."""

    last_morning_date: str
    last_morning_ts: float
    muted_date: str
    proactive_day: str
    proactive_count: int
    last_proactive_ts: float
    nudge_sent: dict[str, float]
    brief_items: list[DigestItem]
    bg_notified_count: int


class TopicProjectRecord(TypedDict, total=False):
    """Per-topic pinned context, summary, and close-handoff state in `topic_projects.json`."""

    chat_id: int | str
    thread_id: int
    context: str
    summary: str
    pinned_message_id: int | None
    pin_ok: bool
    closed_summary: str
    closed_at: float | None
    updated_at: float
    handoff_message_id: int | None


class MuseSpaceRecord(TypedDict, total=False):
    """Synced Muse app space summary stored in `muse_continuity.json`."""

    id: str
    title: str
    summary: str
    url: str
    updated_at: float


class MuseGoalRecord(TypedDict, total=False):
    """Synced Muse app goal summary stored in `muse_continuity.json`."""

    id: str
    title: str
    status: str
    progress: str
    due: str
    space: str
    url: str
    updated_at: float


class MuseArtifactRecord(TypedDict, total=False):
    """Synced Muse app artifact metadata stored in `muse_continuity.json`."""

    id: str
    title: str
    kind: str
    space: str
    path: str
    file_id: str
    url: str
    summary: str
    updated_at: float


class MuseThreadLinkRecord(TypedDict, total=False):
    """Optional Telegram-topic to Muse-app thread link."""

    url: str
    space: str
    label: str
    updated_at: float


class MuseContinuityState(TypedDict, total=False):
    """Persisted worker-synced Muse app continuity snapshot."""

    spaces: list[MuseSpaceRecord]
    goals: list[MuseGoalRecord]
    artifacts: list[MuseArtifactRecord]
    thread_links: dict[str, MuseThreadLinkRecord]
    last_synced_at: float


class FileProvenanceRecord(TypedDict, total=False):
    """Provenance metadata for a file sent to Telegram, keyed by `file_id`."""

    file_id: str
    source: str
    workspace_path: str
    thread_id: int | None
    space: str
    app_url: str
    name: str
    ts: float


class PromptRecord(TypedDict, total=False):
    """Saved prompt template with optional folder, tags, and private shortcut."""

    name: str
    text: str
    folder: str
    tags: list[str]
    shortcut: str
    updated_at: float


class ScheduledJobRecord(TypedDict, total=False):
    """Persisted scheduled agent-work job stored in `schedules.json`."""

    id: str
    prompt: str
    next_ts: float
    created_at: float
    created_tz: str
    recurrence: str | None
    recur_hour: int
    recur_minute: int
    recur_weekday: int | None
    paused: bool
    done: bool
    thread_id: int | None
    last_run_ts: float
    run_count: int
