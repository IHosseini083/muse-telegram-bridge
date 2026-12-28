# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.1.3] - 2026-12-28

### Fixed
- **Hook-supervised listener replacing `systemd` (`bin/ensure-listener.sh`, `tests/test_updater_restart.py`, `tests/test_v201_baseline_integrity.py`, `tests/test_phase4b_reliability.py`, `README.md`, `docs/FA-TUTORIAL.md`):**
  - Root cause (proven live): the Muse egress proxy credential is bound to the agent process tree rather than a portable secret. Running `bin/listener.py` under `systemd` triggers `407 Proxy Authentication Required` and tunnel timeouts within minutes even with a fresh env copy, whereas spawning the listener as a detached child of the `telegram-inbox` hook/agent environment stays connected with zero proxy errors.
  - Rewrote `bin/ensure-listener.sh` as a pure bash process supervisor (`setsid nohup`, closed lock FD `exec 9>&-`, `0600` `listener.pid` with `/proc/<pid>/cmdline` pid-reuse guard, healthy manual-listener adoption, `/proc/<pid>/exe` python-only stray cleanup, best-effort `systemctl stop telegram-listener` to block legacy `409` conflicts, unchanged `restart-request.json` grace/throttle/verify contract, and zero credentials written to disk).
- **`/muse` partial-sync completeness guard (`telegram_bridge/domain/muse_continuity.py`, `telegram_bridge/logging_utils.py`, `tests/test_phase6b4_muse_continuity.py`):**
  - Guarded `MuseContinuityService.sync_snapshot()` so that if a previously populated section (`spaces`, `goals`, or `artifacts`) arrives empty (`[]`) while other sections in the payload are non-empty, the previous items are preserved and `muse_sync_partial` is logged instead of overwriting the section with empty.

## [2.1.2] - 2026-12-27

### Added
- **Owner-only Muse memory backup, schedule, & restore (`telegram_bridge/domain/backup.py`, `domain/commands_backup.py`):**
  - Zero-token private commands `/backup` (instant vital tier), `/backup full`, `/backup schedule` (interval 6/12/24/48 h or custom N hours, daily, weekly, retention `keep-N`, notify-only toggle, tier toggle, off), and `/backup list` (paginated re-send and confirmed delete), plus natural-language schedule requests (e.g. «هر ۱۲ ساعت بکاپ بفرست») behind an explicit confirm button.
  - Jalali + Gregorian dated filenames and captions (e.g. `muse-backup-1405-10-05_2026-12-26-1430.zip`), stdlib-only Solar Hijri conversion, strict timezone precedence (`user-set` → `detected` → honest `UTC` fallback), active timezone `(IANA, UTC±HH:MM)` offset labels, and `SCHEDULES.md` manifest with recreation commands.
  - In-listener scheduler persisted under `settings.backup` (inherits owner timezone or falls back honestly to `UTC` if unset, never a hardcoded regional zone; syncs on `/timezone` changes; kill-switch `TG_NO_BACKUP=1`): interval counts from last successful backup, survives restarts, runs once on wake if overdue (marked late, never stacked), prunes older zips to `keep-N` (never deleting newest), and records secret-scan aborts without looping.
  - Safe restore flow: sending a backup zip to the bot verifies zip limits (5000 entries, 10 MB/file, 200 MB total, duplicate rejection, zip-symlink rejection, compression-ratio check), exact allowlist + hard denylist, `MANIFEST.sha256` (covering `EXPORT.json`, `README.md`, `SCHEDULES.md`, and all data files), and `SecretGuard` named-pattern scanning (`NAMED_SECRET_PATTERNS`) before showing summary + confirm/cancel. Executable code files (`.py`, `.sh`, `.js`, etc.) require a second explicit confirmation listing them. Pre-import backup goes to `workspace/backup/pre-import-<timestamp>/`; writes are atomic with automatic rollback on failure.
  - Per-chat flood-safety rate limiting (including 429 cooldown persistence and restore requests), concurrent backup coalescing (without consuming a rate-limit slot), and oversized (> 50 MB) vital-tier / split-zip delivery options.
- **Live `/backup` progress edits & `/backup status` (`telegram_bridge/domain/backup.py`, `domain/commands_backup.py`, `entrypoints/gateway_media.py`, `presentation/i18n.py`):**
  - Manual `/backup` / `/backup full` runs now send an immediate silent acknowledgement before scanning starts, edit that same message in place at real stage boundaries (`scanning` → `compressing` with file count → `uploading` with size → `done`, with elapsed time and zero invented percentages), show start time + active stage on coalesced duplicate requests, explicitly report whether any partial file remains on export failure, propagate quiet-hours `disable_notification=True` into `send_media` uploads, and dispatch asynchronously when `sync_bg=False`.
  - New `/backup status` subcommand (and `bkp:status` refresh callback) reports idle/running stage (+ file count and elapsed), last successful backup timestamp/size/tier, active schedule + next run, and honest listener/Bot API reachability.
- **Transparent plain-language error explanations (`telegram_bridge/presentation/error_explain.py`, `presentation/i18n.py`, `domain/updater.py`, `domain/commands_update.py`, `domain/callbacks.py`, `domain/backup.py`, `domain/commands_backup.py`, `domain/router.py`, `domain/commands_history.py`):**
  - Added `explain_error(raw, lang, service="", tz_name=None)` and `clean_error_detail(raw)` covering GitHub rate limits (with local `HH:MM` reset time from `X-RateLimit-Reset` without leaking internal tokens), generic rate limits, connection closed mid-flight, timeout, DNS, proxy 407, SSL/TLS, 409 conflict, 404, 401/403, 5xx, disk full, permission denied, 20 MB download / 50 MB upload limits, generic network, and honest unknown classification.
  - Added `_describe_fetch_error()` in `updater.py` preserving `X-RateLimit-Reset` and `Retry-After` HTTP header metadata for both `check_for_update` and apply fetch paths.
  - Wired `{explanation}` and cleaned technical detail across `update.check_failed`, `update.aborted`, `update.rolled_back`, `update.auto_rolled_back`, `update.rollback_failed`, `backup.failed`, `backup.send_failed`, `backup.restore.{download_failed,rolled_back,failed}`, `voice.{download_failed,forwarded_unavailable}`, and `topic.{failed_reason,action_failed}` with full `fa`/`en` placeholder parity.
- **Persian zero-to-hundred tutorial (`docs/FA-TUTORIAL.md`, `README.md`):**
  - Added a placeholder-only Persian setup, usage, update, troubleshooting (`409`/`407`/GitHub `403`/connection-closed), voice-lock, stop/delete, and security guide linked from `README.md`.

### Fixed
- **External fresh-environment updater restart (`telegram_bridge/config.py`, `logging_utils.py`, `domain/updater.py`, `domain/commands_update.py`, `presentation/i18n.py`, `bin/ensure-listener.sh`):**
  - Replaced `systemctl --user restart` and the no-op plain `ensure-listener.sh` fallback in `LocalUpdateRuntimeOps.restart_listener()` with an atomic `0600` `restart-request.json` marker (`listener_restart_requested`), preventing false success and stale egress-proxy credential inheritance (407 root cause).
  - Updated `apply_update()` to skip premature health checks on `restart requested` outcomes, record `health_check_passed: false` and `restart_pending: true`, and return `applied_restart_pending` with localized `update.applied_restart_pending` prompting the owner to verify with `/status`.
  - Added `--restart` (unknown arguments exit `2` with usage), marker consumption with 5 s grace and 60 s `.restart-attempt` throttle, and 25 s verification (new `MainPID != OLD_PID`, unit active, heartbeat `< 45 s`) to `bin/ensure-listener.sh`, clearing marker + stamp only on verified success.
- **Smart context-aware backup secret scan & panel fixes (`telegram_bridge/domain/security.py`, `logging_utils.py`, `domain/backup.py`, `domain/commands_backup.py`, `presentation/i18n.py`):** Precision-tuned `NAMED_SECRET_PATTERNS`, magic-byte content classification (zero path allowlisting), definite secret hits aborting with zero value leakage, ambiguous shape-only binary hits excluding only that file with reported metadata, PDF internal-reference false-positive prevention, and backup panel state/stale-callback fixes.

### Known Limits
- Live Telegram Bot API backup document upload/download/progress-edit delivery requires live-gate verification before release/deploy.
- Secret scanning routes through `SecretGuard` (`NAMED_SECRET_PATTERNS`) and checks known patterns only (not a guarantee against unrecognized secrets).
- `MANIFEST.sha256` detects corruption, not tampering (no cryptographic signature); only restore trusted zips.
- External marker-based restart (`bin/ensure-listener.sh --restart` and marker consumption) was verified locally with repeated PID-change tests; the next real in-bot `/update` after release is the end-to-end proof.

## [2.1.1] - 2026-12-26

### Fixed
- Version parity: `telegram_bridge/__init__.py` synced with `pyproject.toml` so the in-bot updater accepts the release.
- GitHub Release workflow with SHA256SUMS and build provenance attestation (PR #35).

## [2.1.0] - 2026-12-26

### Added
- Mature memory backup on the v2.0.1 baseline: `/backup`, `/backup full`, `/backup status`, `/backup schedule`, `/backup list`, restore, smart context-aware secret scan, dated Jalali+Gregorian filenames with timezone captions.
- Profiled performance optimizations: faster startup, settings cache, locking and state-write improvements.

### Changed
- Post-v2.0.1 listener/proxy experiments (PRs #32-#33) discarded; tree reset cleanly to the v2.0.1 baseline before re-adding backup (PR #34).

## [2.0.1] - 2026-12-25

### Removed
- **Mini App panel removed entirely** (owner dropped the idea): the `miniapp/` frontend and Cloudflare Pages Functions API, the bridge Mini App service and KV live sync, the `/panel` Mini App tab and `web_app` button, `web_app_data` action handling, the `miniapp-{state,export,action,verify-init}` CLI subcommands, and the `miniapp_url` / `cf_*` config keys (`TG_MINIAPP_URL`, `TG_CF_*`) are gone. Bot API 10.5 HTML widgets remain strictly probe-gated via `probe-105`.

## [2.0.0] - 2026-12-25

Full 6-phase overhaul across **20 merged PRs (#10–#29)** covering heartbeat honesty, single-path delivery reliability, security hardening, performance/retention, UX honesty, and assistant features. Classified as a **major** release (`1.5.0` → `2.0.0`) because of security-driven state-format migrations and fail-closed legacy handling (safe self-updater requires explicit owner confirmation and never auto-applies major jumps).

### Breaking & Security Hardening (Phases 3A–3B, PRs #12–#15)
- **Group isolation & private-chat hard fences (PR #12):** Expiring (30 min), invocation-bound group allowances revocable under `/panel` → **Allowed groups**. Legacy v1.5.0 `allowed_chats.json` plain list files fail closed without quarantine. Explicit chat-type allowlist (`private`, invoked `group`/`supergroup`; channels/unknown fail closed), **35** commands in `PRIVATE_ONLY_COMMANDS`, and private-only callback namespaces (returning alerts with zero mutation).
- **Hardened self-updater (PR #13):** Pinned to `IHosseini083/muse-telegram-bridge`, immutable 40-hex commit SHA downloads, mandatory SHA-256 checksum manifest plus verified commit/tag signature or DSSE in-toto attestation (refusing unsigned releases), token-bound update confirmation, tar extraction quotas/mode checks, symlink-safe backup/swap, and root-safe `_tree_snapshot()` mutation verification inside the isolated sandbox subprocess (passing both as root and non-root).
- **Central secret policy & action-bound session grants (PR #14):** Single `SecretGuard` policy covering ingress, replies, quotes, forwards, and every outbound send path. Session grants bind to the specific action scope with amount ceilings and bounded TTL; legacy v1.5.0 float-only category grants are ignored (fail closed). Rejects group/world-writable `install_dir` (`mode & 0o022`).
- **PII guard, CLI fencing, transport schemas, & CI pinning (PR #15):** `scripts/check_no_pii.py` scans staged git blobs (`--staged`), filenames, binary printable strings, negative group IDs, emails, phones, Persian-digit forms, private denylists, and commit history (`--history`). Added sensitive-path CLI denylist with symlink resolution, `download --out` guard, strict HTTPS validation on keyboard URLs, `ffprobe --` option-injection guard, transport method allowlist + per-method payload schema validation, `0600` creation mode for `inbox.archive.jsonl`, and SHA-pinned GitHub Actions / exact dev tool pins.

### Reliability, Delivery & Performance (Phases 1–2, 4A–4B & PR #19 — PRs #10, #11, #16, #17, #19)
- **Honest heartbeat probes (PR #10):** Separated cron liveness (`probe.cron.heartbeat`) from real executed probes (`last_probe_ts` / `probe.heartbeat`). One-time migration for legacy v1.5.0 seeded `max_wakes_per_day: 32` to `null` (interval-derived cap, 96/day at 15 min) with explicit-choice marker.
- **Single delivery path & crash safety (PR #11):** Unified Python `tg.py drain-inbox` delivery path, FIFO overflow queue, dispatch journal + idempotency deduplication, decoupled poll/dispatch/watchdog threads, background `tg-voice` download worker, and crash-safe album/send/DLQ windows.
- **I/O hygiene, proxy CONNECT pool & retention (PRs #16, #17, #19):** Skip idle no-op fsync/writes, caching, startup profile-sync gate, deferred startup, HTTPS keep-alive pool **honoring `https_proxy` CONNECT tunnels with `Proxy-Authorization`** (PR #19 hotfix, preserved), configurable retention & `/privacy`, flood/poison handling, locking polish, and streaming multipart uploads.

### UX Honesty & Ergonomics (Phases 5A–5B, PRs #18, #20)
- First-run onboarding explaining limits honestly, sectioned `/settings` (test-enforced consumer + defaults agreement for every toggle), clean `/status` & `/menu`, honest elapsed-only status phases (no timer-invented activity labels), dead `anim` control removed, timezone city picker, relative timestamps & numbered jump pagination, 3 configurable notification tiers + reminder quiet-hours toggle, and clear active-mode / photo quick-menu UX.

### Assistant Features (Phases 6A–6B, PRs #21–#29)
- **Quick wins (PRs #21–#23):** Voice transcript echo with action buttons; document & forwarded-message quick menus; `/queue` with per-item cancel & wake batching notice; recurring reminders (`daily`/`weekdays`/`weekly`) with edit & snooze; pinned live `/dashboard`; `/find` & `/history` date/topic/role filters + full-hit view; topic list/close/reopen lifecycle.
- **Voice replies & rich media (PR #24):** Outbound `sendVoice`, per-chat voice reply mode (`off|auto|always`), and CLI `audio`, `video-note`, `sticker`, and `location` sends.
- **Proactive digest & notifications (PR #25):** Opt-in `/digest` morning brief, deadline nudges, quiet-hours deferral, daily frequency caps, and first-class background-task completion notifications.
- **Topics as projects (PR #26):** Per-topic pinned context & summary, cross-topic search, close-with-summary handoff, and continue-in-private (`/topic private`, `/private`, `act:priv:`).
- **Muse app continuity & files library (PR #27):** Worker-synced `/muse` read surface for spaces, goals, and artifacts; searchable, type-filtered `/files` library with provenance (`file_provenance.json`) and detail cards; promote saved answers to Muse notes/spaces.
- **Modes as experiences & prompt library (PR #28):** `/image` style/size picker & inline options, `/search` source cards & `search-result` CLI, `/code --pin`, `/summary` target clarity, `/save` & `/prompts` folders/tags/search/edit, and private-only `/<shortcut>` commands.
- **Scheduling, local semantic search & Mini App panel (PR #29):** Persistent `/schedule` agent jobs (`schedules.json`, pause/resume/snooze/cancel, `schedule-*` CLI, honest wake notice); stdlib-only local semantic search (`semantic_index.json`, bilingual EN/FA concepts + stemming + char 3-grams, secret exclusion, `/find ~query`, `semantic-search`); opt-in owner-only Mini App panel (`TG_MINIAPP_URL`, HTTPS-validated `web_app` buttons, HMAC-SHA256 `initData` verification via `--token-env`, allowlisted `web_app_data` actions, `miniapp-{state,export,action,verify-init}`, and probe-gated Bot API 10.5 HTML widget).

### Unproven Live / Known Boundaries
- Automatic wake from deep VM sleep remains **unproven live** (heartbeat/digest/schedule notices state this explicitly).
- Live `/update` check/apply round-trip remains **unproven live**.
- Live voice / forwarded-voice download + transcription and outbound `sendVoice` round-trip remain **unproven live**.
- Bot API 10.5 `sendRichMessage` / `sendRichMessageDraft` / `sendWidget` (kept strictly probe-gated) and private-chat `createForumTopic` live probes remain **unproven live**.
- Live `setMyShortDescription` online/offline transitions remain **unproven live**.
- Muse app Allow, payment, login, and secure-entry cards can **only** be approved inside the Muse app — never from Telegram.

## [1.5.0] - 2026-12-20

### Added
- **Heartbeat probe provisioning lifecycle (`telegram_bridge/domain/heartbeat.py`, `domain/router.py`, `domain/commands_status.py`, `entrypoints/daemon.py`, `entrypoints/gateway_cli.py`, `models.py`, `logging_utils.py`, `presentation/i18n.py`):**
  - Enabling `/heartbeat` or re-arming after 12 h dormancy records durable `pending_provision` state in `heartbeat.json`; disabling records `pending_removal`. Pending directives are surfaced to workers via `probe_action` in `inbox.jsonl` and `bin/tg.py probe-status`.
  - Added `bin/tg.py probe-provisioned --probe-id ID --schedule SCHEDULE`, `probe-removed [--probe-id ID]`, and `probe-status` so workers record verified probe state (`probe_id`, `probe_schedule`, `probe_last_verified_ts`) without resetting the 12 h owner clock.
  - Updated `/heartbeat` and `/doctor` to plainly distinguish (a) on + probe verified active, (b) on + provisioning pending, and (c) on + probe stale/stopped — broken (never presenting lease as working wake coverage while stale or pending).
  - Added single-fire stale-probe owner alert and automatic re-provisioning request in `ListenerDaemon.health_tick()`, keeping the unproven-live-wake honesty notice intact.
- **Safe self-update service & `/update` command (`telegram_bridge/domain/updater.py`, `domain/commands_update.py`, `domain/callbacks.py`, `domain/commands_status.py`, `domain/diag_bundle.py`, `entrypoints/daemon.py`, `presentation/keyboards.py`, `presentation/i18n.py`, `config.py`, `models.py`, `logging_utils.py`):**
  - Added `/update` (`[apply]`) to the single `COMMAND_CATALOG` (auto-synced to Telegram menu and `/help`) with owner-only firewall enforcement and inline confirmation buttons (`upd:` namespace).
  - Added opt-in settings (`auto_update: false`, `auto_apply: false`, `update_check_interval_hours: 24`) with fail-safe normalizers in `/settings`, `/panel`, and diagnostic bundles.
  - Isolated release fetching/downloading behind `ReleaseProvider` (stdlib `GitHubReleaseProvider` with allowlisted HTTPS GitHub hosts, zero credentials, size cap, safe tarball extraction, and tag commit dereferencing) and runtime steps behind `UpdateRuntimeOps` (`LocalUpdateRuntimeOps` preferring `pytest` with explicit `compile_import` fallback).
  - Enforced the 6-step apply sequence (download → verify SHA, versions, and tests → timestamped backup → swap excluding local config/runtime state → restart → bounded health check), automatic rollback on post-swap failure, backup retention until health check plus one owner interaction, major-version confirmation gate, downgrade refusal, quiet auto-check network failures, and offline `/doctor` state reporting (`last_check`, `last_update`, `last_rollback`, retained backup).

## [1.4.0] - 2026-12-20

### Fixed
- **Command discoverability & menu sync (`telegram_bridge/presentation/i18n.py`, `presentation/keyboards.py`, `domain/commands_status.py`, `entrypoints/daemon.py`, `logging_utils.py`):**
  - Unified all 33 canonical commands (including `/save`) into a single `COMMAND_CATALOG` source of truth grouped into conversation, modes, files/history, settings, and diagnostics with `fa`/`en` descriptions, argument hints, and aliases.
  - Replaced the hand-maintained `help.body` with `render_help(lang)` generated from `COMMAND_CATALOG` and derived `COMMANDS_FA` / `COMMANDS_EN` / `COMMANDS_BY_LOCALE` from the same catalog (zero duplicate lists; slash commands remain clickable outside `<code>` tags).
  - Added best-effort `ListenerDaemon.sync_profile_on_startup()` in `run_forever()` so `set_profile()` refreshes Telegram's command menu after deploys/restarts, and added a live `getMyCommands` count & name check per locale (`fa`, `en`, `default`) in `/doctor`.
- **Accumulating status bubble sequence & verbosity-tier finalization (`telegram_bridge/domain/thinking.py`, `domain/commands_modes.py`, `entrypoints/gateway_send.py`, `entrypoints/gateway_media.py`, `entrypoints/gateway.py`, `entrypoints/gateway_cli.py`, `presentation/i18n.py`):**
  - Replaced replace-in-place bubble edits with accumulate-in-place sequences: each reported phase appends a line, completed steps get `✅`, the active step shows `⏳` with elapsed `MM:SS`, and timer ticks update elapsed time only (never overwriting or downgrading a reported specific phase).
  - Enforced strict priority: `waiting_approval` (highlighted line with remaining TTL, cleared when resolved/expired) > specific reported phase/tool > queued/asleep-queued > generic `worker_running` / elapsed thinking phases (shown only while no specific phase has been reported).
  - Capped visible lines at the last 6 phases, collapsing earlier ones into `+{count} earlier steps` / `+{count} مرحله‌ی قبلی` with full `fa`/`en` parity.
  - Preserved English contractions in `sanitize_status_detail` while continuing to strip CLI flags, quoted shell arguments, shell tails, and secrets.
  - Finalized turn-end bubbles strictly by `status_verbosity`: `quiet` (no bubble, reply only), `normal` (delete bubble and send reply; if delete fails, edit into a short completed line), `verbose` (include tool names and keep all-checked sequence with total elapsed time before the reply), `log` (rotating `tool_progress.jsonl` only). Failure (`send --failed --fail-reason`), timeout, and cancellation preserve and edit the sequence bubble (except `quiet`) instead of silently deleting it.
  - Updated worker prompt (`MUSE_TELEGRAM_BRIDGE_PROMPT.md` §3.8 & §7) and usage skill (`.agents/skills/telegram-bridge-usage/SKILL.md`); substantive interim messages via `tg.py send --keep-typing` update the active phase label directly.
- **Precise Muse approval-card notifications (`telegram_bridge/domain/approvals.py`, `domain/thinking.py`, `domain/callbacks.py`, `entrypoints/daemon.py`, `entrypoints/gateway_cli.py`, `config.py`, `models.py`, `logging_utils.py`, `presentation/i18n.py`):**
  - Added single-fire ringing notification (`disable_notification=False`) whenever a genuine approval is pending (unexpired `approvals.json` record without an already-sent card, or worker-reported `tg.py phase --waiting-approval --site ... --reason ...`), naming the site/action, reason, and stating clearly that approval happens in the Muse app (never inside Telegram).
  - Added optional `TG_MUSE_APP_URL` / `muse_app_url` HTTPS deep-link button (omitted when unset; never fabricated).
  - Updated the accumulating status bubble to highlight pending approvals with remaining TTL, automatically clear and record `Approved` / `Denied` / `Expired unanswered` lines on resolve or expiry (with zero extra ringing messages on expiry), and continue the sequence seamlessly. Fires once even in `quiet`/`log` verbosity tiers while creating zero status bubbles.
  - Updated worker prompt (`MUSE_TELEGRAM_BRIDGE_PROMPT.md`), usage skill, and `README.md` to document the Muse app approval security boundary honestly.

## [1.3.0] - 2026-12-20

### Fixed
- **Status verbosity & real-stage single-bubble updates (`telegram_bridge/domain/thinking.py`, `domain/approvals.py`, `domain/commands_settings.py`, `domain/callbacks.py`, `presentation/keyboards.py`, `presentation/i18n.py`, `config.py`):**
  - Added persisted `status_verbosity` setting with 4 tiers (`quiet | normal | verbose | log`; `off` aliases `quiet`; unrecognized values fail quiet), exposed via `/verbose`, `/settings`, and `/panel` with 100% `fa`/`en` parity.
  - Replaced timer-based `"still working / Allow card"` nudge spam (deleted the blind 60 s `nudge.allow` loop) with a single silent (`disable_notification=True`) status bubble edited in place via Hermes-style `send_or_update_status` (with `(chat_id, status_key) -> message_id` cache and drop-on-permanent-edit-failure).
  - Grounded `"Allow"` / approval wording strictly in unexpired records inside `approvals.json`, showing remaining TTL and auto-clearing expired approval cards and status bubbles.
  - Stripped raw tool arguments, CLI flags, quoted arguments, shell tails, and secrets before interpolating into status text (`sanitize_status_detail`); `log` mode writes scrubbed entries to rotating `tool_progress.jsonl` with zero chat bubbles.
  - Changed default `stream` setting to `false` (single edited status bubble default; draft streaming remains opt-in). Added configurable busy-ack with one-time tip latch and per-chat typing indicator that stops when done, waiting on approval, or asleep-queued past wake grace.
- **Honest presence & global bot short description (`telegram_bridge/domain/presence.py`, `domain/commands_status.py`, `domain/heartbeat.py`, `entrypoints/daemon.py`, `hooks/telegram-inbox.sh`):**
  - Separated listener liveness (`loop.heartbeat`) from verified Muse-side activity (`muse_presence.json`, `last_send`, `muse.heartbeat`). Listener-up alone never claims Muse is awake, and neither listener nor probes emit `"I'm awake"` announcements.
  - Added global `setMyShortDescription` online/offline sync on verified state transitions and graceful shutdown (with cooldown deduplication and documented as global, not per-chat).
  - Updated `/status` and `/doctor` to plainly report listener state, last verified Muse activity, heartbeat state, probe schedule state (`active | stale | inactive`), queue depth, last owner interaction, plus telemetry metrics (sleep gaps, wake latency, dropped reasons, API errors, watchdog restarts) and unproven-live heartbeat notice.
- **End-to-end voice delivery (`telegram_bridge/domain/voice.py`, `domain/commands_registry.py`, `domain/router.py`, `bin/ensure-listener.sh`):**
  - Extracted `file_id`, `file_unique_id`, `mime_type`, `duration`, `file_size` (and audio metadata / reply voice / forwarded origin) for `voice`, `audio`, and `video_note` messages when building inbox items.
  - Downloaded unlocked owner voice/audio/video_note files (≤ 20 MB cap) into `state/voice/` via `transport.download_file()` for worker transcription, reporting clearly on protected/unfetchable forwarded messages instead of queuing empty items.
  - Added `/voice [status|on|off]` and readiness check (`check_voice_delivery_ready`, honoring `TG_NO_VOICE=1`) so unlocking fails closed when delivery isn't ready. Preserved strict zero-call owner-only firewall for stranger voice messages even when unlocked.
- **VM reliability edge cases (`telegram_bridge/state/store.py`, `transport/client.py`, `entrypoints/daemon.py`, `entrypoints/gateway_send.py`, `entrypoints/gateway_cli.py`):**
  - Added startup/periodic cleanup (`cleanup_stale_state_files`) removing orphaned `.tmp.*` files (dead PID or aged past `stale_tmp_age_s`) and stale `bubble_*.lock` files while preserving live ones, plus `/doctor` visibility.
  - Added `ThinkingManager.reconcile_on_startup()` to hydrate active bubbles and clean up stale/cancelled/replied `⏹` buttons across listener restarts.
  - Deduplicated `getUpdates` `network_timeout` logging (single `DEBUG` record in transport, no repeated `WARNING` spam, transient recovery clears `_last_error`) and tightened `bridge.log` rotation cap to 512 KB.
  - Added process-lifetime `sendRichMessage` capability latch and transient-vs-permanent error handling (no duplicate `sendMessage` fallback on transient failures for both rich messages and single-chunk bubble edits).
  - Added lightweight poll-loop watchdog stamping `heartbeat.json` and exiting `75` for supervisor restart after 3 consecutive wedged monotonic probes.
  - Updated `heartbeat-probe` to touch `probe.heartbeat` (without counting `--check-only` toward `max_wakes_per_day` or resetting the 12 h owner clock) so `/status`, `/heartbeat`, and `/doctor` detect deleted/inactive cron schedules.
  - Added `tg.py phase --tool <name>` and `tg.py muse-ping --source <name>`.

### Unproven / Pending Live Verification on Muse VM
- Controlled heartbeat wake test (heartbeat ON, Muse app closed, wait, send message, confirm reply).
- Live voice and forwarded voice download + transcription round-trip.
- Live long-task single edited status bubble across verbosity tiers and real approval-card transition.
- Live `setMyShortDescription` online/offline indicator sync and `/status` while VM sleeps.

## [1.2.1] - 2026-12-18

### Fixed
- **Auto topic on `/new` (`telegram_bridge/domain/commands_history.py`, `commands.py`, `state/store.py`):**
  - Made the `auto_topic` toggle real (official Telegram Bot API docs for Bot API 9.3/9.4 confirm `createForumTopic` works in private chats when `has_topics_enabled` is enabled; live probe not performed in this session — no test bot credentials touched).
  - When `auto_topic` is `true` and the owner runs `/new` in the main private chat, creates a dated topic named in the owner's timezone and UI language (clamped to Telegram's 128-character limit), records it in `topics.jsonl`, logs the `[new conversation]` marker under the new thread ID, and sends the confirmation directly inside the new topic (plus `threads.jsonl` mapping).
  - `/new` inside an existing topic keeps the current conversation reset behavior inside that same topic without spawning another topic. Groups, inline queries, callbacks (`_from_callback`), reminders, heartbeat probes, and non-owners never create topics.
  - Failures degrade gracefully in the current chat with one localized note, zero retry loops, and full uncapped `429 retry_after` cooldown honoring via monotonic time.
  - Manual `/topic [name]` also clamps to 128 characters and records created topics in `topics.jsonl`.
- **Poison-update dead-letter queue (`telegram_bridge/state/store.py`, `entrypoints/daemon.py`, `entrypoints/gateway_cli.py`, `config.py`):**
  - Added schema-versioned `dispatch_attempts.json` and `dead_letter.json` in the atomic locked store to track real dispatch failures per owner `update_id` (strangers/dropped updates never enter this path; success clears the counter).
  - Added configurable `max_dispatch_attempts` setting (default `5`, clamped to `1..20`, allowlisted in redacted diag bundles). Once reached, the scrubbed update is persisted once to `dead_letter.json` (secrets scrubbed with the same patterns as logs), cleared from `dispatch_attempts.json`, marked processed, and the offset advances past it so 100+ later updates are never hidden behind a poison update.
  - Sends a single localized owner alert (update ID, attempt count, `dead_letter.json`, replay CLI command — no message content). Surfaces unresolved dead-letter count in `/diag`, `/doctor`, and the redacted diag bundle (count only, never content).
  - Added `bin/tg.py dead-letter-list [--include-replayed]` and `bin/tg.py dead-letter-replay --update-id <ID>` for safe single-execution replay through `UpdateRouter.dispatch` with atomic replay claiming to prevent double processing.
- **Readable mobile Telegram inline keyboards (`telegram_bridge/presentation/keyboards.py`, `entrypoints/gateway_send.py`, `entrypoints/gateway_cli.py`, `domain/commands_status.py`, `domain/commands_history.py`, `domain/commands_reminders.py`, `presentation/i18n.py`):**
  - Enforced max 2 buttons per row in `/menu` (5 balanced rows instead of 4/3/3), `/status` (2+1 instead of 3), approval cards (2+1 instead of 3), and answer actions (rows of 2 instead of 5–6 in a single row).
  - Moved `stream` and `rich` toggles (and locked env-override labels) in `/settings`, the `/heartbeat` enable/disable toggle, and each follow-up `--suggest` question button onto dedicated full-width rows with clean word-boundary label shortening (`<= 32` chars).
  - Shortened cramped narrow-phone labels across `fa`/`en` catalogs with 100% parity, moved reminder/saved details into message bodies with concise button labels, and added an explicit worker-facing button-layout rule in `MUSE_TELEGRAM_BRIDGE_PROMPT.md` §7. (Applies only to bot inline keyboards and worker prompt; Muse app's own cards are rendered by the app.)

## [1.2.0] - 2026-12-18

### Security
- Session approval grants capped at 2 hours (was 24h), listed with remaining time in `/panel`, and revocable there or via `/new`; grants never replace Muse app approval/payment/login cards for sensitive actions.
- Group/inline data fence in the worker prompt: public answers only, no personal memory/files/connector data without explicit in-the-moment confirmation.

### Added
- **Unified Error Taxonomy & Strict Owner Timezone Clock (`telegram_bridge/errors.py`, `telegram_bridge/tz.py`, `telegram_bridge/models.py`):**
  - Classified all failures (`auth`, `forbidden`, `conflict`, `rate_limit`, `telegram_5xx`, `network_timeout`, `malformed_update`, `state_corruption`, `user_input`, `cancelled`) with explicit retry/backoff+jitter (never clamping Telegram's `retry_after`), 3-state half-open `CircuitBreaker` (with `getUpdates` exempt), and quarantine policies.
  - Enforced strict owner IANA timezone evaluation across quiet hours, sleep thresholds, reminders, scheduled probes, `/status`, `/diag`, `/heartbeat`, `/doctor`, and `/timezone`: unset timezones fail closed at startup (`validate_runtime`) and surface errors in `/doctor`/`/diag`/`/heartbeat`; invalid stored values fail visibly and fall back loudly to configured zone.
- **State Robustness & Crash Idempotency (`telegram_bridge/state/store.py`, `telegram_bridge/state/metrics.py`):**
  - Schema-versioned JSON state files (`_schema_version: 1`) with transparent v0→v1 migration, hard refusal (`FutureSchemaError`) on unsupported future schemas instead of wiping/quarantining, corruption quarantine (`*.corrupt.*`) for malformed JSON/types, zero-loss inbox overflow spill (`inbox.overflow.jsonl`) + owner alert + `/diag`/`/heartbeat` visibility, bounded `pending.json` cap, exception-safe `poll_once` offset/dedup commit (holding offset and skipping processed-mark on dispatch failures), `update_id` deduplication (`processed_updates.json`), multi-chunk send idempotency (`sent_idempotency.json`), batched type-safe `MetricsStore`, and crash-resilient album persistence (`albums_pending.json`).
- **UX & Diagnostics (`telegram_bridge/presentation/error_ui.py`, `telegram_bridge/domain/commands_status.py`, `telegram_bridge/domain/callbacks.py`):**
  - Unified `/panel` hub for status, settings, 2h session grants (listed and revocable in `/panel` or `/status`), heartbeat, diagnostics, and `/doctor` (zero-token, zero-spam health checks with fix hints).
  - Plain-language verdicts on `/status` and `/diag` with root-cause fault distinction (`vm_sleep`, `listener_crash`, `telegram_outage`, `hook_stall`) and production error paths routed through the localized 3-part `format_user_error` contract.
- **Structured Logging & Redacted Diagnostic Bundle (`telegram_bridge/logging_utils.py`, `telegram_bridge/domain/diag_bundle.py`):**
  - Strict `EVENT_TAXONOMY` enforcement in `log_event` with `chat_id:message_id` correlation IDs (`cid`) preserved across background feedback threads, scrubbed exception tracebacks, bounded `RotatingFileHandler`, empty-poll suppression, local-only `MetricsStore`, and `export-diag` / `diag:bundle` export (secrets and message content excluded).
- **Silent Heartbeat & Adaptive Sleep Policy (`telegram_bridge/domain/heartbeat.py`, `hooks/heartbeat-probe.sh`):**
  - Explicit presence state machine (`AWAKE`, `LEASE_ACTIVE`, `IDLE`, `SLEEP_ALLOWED`, `DEGRADED`, `DORMANT_MANUAL_WAKE`) using monotonic/boottime elapsed tracking (immune to wall-clock NTP jumps) for leases/cutoffs and owner timezone for clock windows.
  - Full-rate lease window (default 2h) stepping down to `IDLE` progressive backoff (15→30→60m) until `SLEEP_ALLOWED` (90m inside `00:00`–`07:00` owner-timezone quiet hours, 4h daytime; no active-hours cutoff), blocked by progressing tasks/queued items/approvals/imminent reminders/explicit `/awake` leases, with hysteresis, degraded no-progress detection, opt-in-only routine histogram (`learned_routine_enabled`), `/heartbeat` + `/awake` commands (with disabled guard on `/awake`), immediate `/heartbeat off` kill switch, hard 12h inactivity cutoff unaffected by reactions/group non-mentions, silent wake by default (`wake_notice: false`), and no auto-resume in dormancy or for sensitive unfinished work.
  - Complete end-to-end probe contract (`bin/tg.py heartbeat-probe --check-only|--drain`, `hooks/heartbeat-probe.sh`) coordinated via shared `drain.lock` + `inbox.lock` and counting empty probes toward `max_wakes_per_day`, shipped **disabled by default** (**NOT YET VERIFIED LIVE**).

### Changed
- Availability wording aligned with Muse docs (computer stays on; temporary unavailability only during sleep/inactive state, VM replacement/maintenance, or outages).
- Install-time `~/AGENTS.md`/memory changes now require explicit user opt-in.
- Documented state-directory export/reset coverage limits, manual cleanup, and listener health-check guidance; refreshed `CONNECTOR.md` verification notes.
- Split `telegram_bridge/entrypoints/gateway.py` into `gateway_send.py`, `gateway_media.py`, `gateway_cli.py`, and `gateway.py` facade.
- Split `telegram_bridge/domain/commands.py` into `commands_registry.py` plus cohesive group modules (`commands_status.py`, `commands_history.py`, `commands_settings.py`, `commands_reminders.py`, `commands_modes.py`, and `commands.py` facade).

## [1.1.0] - 2026-12-17

### Added
- Selective Bot API 10.5 Rich Messages (`telegram_bridge/presentation/rich_render.py`, `sendRichMessage`, `editMessageText` with `rich_message`):
  - Local stdlib-only limit validation enforcing 32,768 UTF-8 chars (including formula source & `alt`), 500 blocks, 16 nesting levels, 50 media, 20 table columns, inline-only table cells, Bot API 10.5 `expandable_block_quotation` `blocks` (rejecting deprecated `text`), and raw unescaped LaTeX formulas.
  - Automatic Persian/RTL detection (`is_rtl: true`), top-level block chunking, pre-conversion `SecretGuard` checks (with block-tag boundary spacing), `settings.rich` toggle + `TG_NO_RICH=1` hard override (indicated in `/settings`), and automatic silent fallback to `rich_to_basic()` + plain HTML splitting.
- Bot API 10.5 Rich Draft Streaming (`DraftStreamer.send_rich_draft`, `build_rich_typewriter_frames`): streams up to 3 structurally valid `InputRichMessage` frames via `sendRichMessageDraft` in private chat reusing the exact shared `DraftRateLimiter` (`<= 2`/s), 32-bit `draft_id`, `can_stop`/`stopped_message_generation` cancel path, secret/quiet-hours pre-checks, and silent fallback.
- Bot API 10.5 Ephemeral Messages (`telegram_bridge/domain/ephemeral.py`, CLI `ephemeral-send`/`ephemeral-edit`/`ephemeral-delete`): callback-query ephemeral replies (`callback_query_id`, `replace_callback_query_message`) and group owner-only notices (`receiver_user_id`), gated by `settings.ephemeral` / `TG_NO_EPHEMERAL=1`, owner-only receiver check, `SecretGuard`, and automatic normal-message fallback (standalone private-chat notices remain standard).
- Bot API 10.5 `BotFullInfo` parser & safe `setMySettings` sync CLI (`telegram_bridge/domain/bot_settings.py`, `bin/tg.py bot-settings`): read-only dry-run diff by default, explicit `--apply` required to mutate safe settings, `callback_query_mode` blocked by default.
- Conservative Bot API 10.5 UI polish (`DisabledButton` support in `build_keyboard` with automatic `noop` fallback in `strip_keyboard_styles` / `TelegramClient`) and safe outbound-only live capability probe (`bin/tg.py probe-105 [--keep]`, including local 32 KB / 4 KB zlib-9 / 1 KB UTF-8 HTML Widget limit validation). Phase 3 HTML Widgets remain deferred pending live probe confirmation.
- Unit test suites (`tests/test_rich_messages.py`, `tests/test_rich_streaming.py`, `tests/test_ephemeral.py`, `tests/test_bot_settings.py`, `tests/test_ui_polish_and_probe.py`).
- Live private-chat draft & typewriter streaming via Telegram's official `sendMessageDraft` API (`telegram_bridge/domain/streaming.py`, `build_typewriter_frames()` in `html_render.py`):
  - Thinking phase drafts in the owner's private chat with deterministic positive 32-bit `draft_id` per `chat_id:message_id`, `can_stop: true`, 10 s keepalive refresh, and immediate rate-limited `tg.py phase` pushes.
  - 3-frame tag-balanced HTML typewriter reveal (30/65/90% + `▍` cursor, ~0.55 s spacing, capped at ~1.7 s total budget) for single-part replies (60–3600 visible UTF-16 chars) before the byte-identical final `sendMessage` replaces the draft.
  - Cross-process per-chat flood limiter (`DraftRateLimiter`, `state/draft_rate.json`) enforcing `<= 2` draft calls/sec (`min_interval >= 0.5 s`), coalescing excess frames, honoring `429 retry_after`, and falling back silently to the thinking bubble on any rejection or `429`.
  - Pre-slice `SecretGuard` and quiet-hours checks before any draft emission, plus cooperative `stopped_message_generation` cancel routing matching by `draft_id`/`message_id` with most-recent-draft tie-breaker.
  - `TG_NO_STREAM=1` hard override (forwarded by `bin/ensure-listener.sh` and visibly indicated in `/settings` in `fa`/`en`) alongside the existing `settings.stream` toggle (ON by default for private chat).
  - Unit & non-interference test suite (`tests/test_streaming.py`) covering tag balance, 32-bit `draft_id` isolation, 2/s rate limiting, 429/rejection fallback, `stopped_message_generation` cancel, keepalive/phase updates, secret/quiet-hours blocking, long/media/multi-part skips, group/inline exclusion, clean timeout/media finish, and byte-identical final `sendMessage` payloads.
- Bilingual localization layer (`telegram_bridge/presentation/i18n.py`) with complete `fa` and `en` catalogs, missing-key fallback to `fa` (logged once), and Unicode BiDi isolate helpers (`LRI`/`PDI`) for mixed RTL/LTR strings.
- Stdlib-only script-based language auto-detection (`telegram_bridge/domain/language.py`) ignoring slash commands, code blocks, URLs, `@mentions`, and short (<10 letter) messages, persisting `detected_language` in `state/language.json`.
- `language` setting (`"auto" | "fa" | "en"`, default `"auto"`) in `settings.json`, exposed as an inline cycle button in `/settings` (`set:language`) and via the new `/language` command + picker (`lang:auto|fa|en`).
- Telegram-native per-`language_code` (`fa`, `en`, and default) registration in `set-profile` (`setMyCommands`, `setMyDescription`, `setMyShortDescription`) with `getMyCommands` verification and new CLI subcommand `bin/tg.py get-commands [--lang fa|en]`.
- Automatic `🌐 Translate` (`act:tr:<id>`) answer-action button whenever outgoing answer language differs from the active UI language.
- Resolved `prefs.language` and `prefs.language_mode` fields on queued `inbox.jsonl` items for Muse workers.
- Comprehensive language & i18n test suite (`tests/test_i18n_language.py`) enforcing 100% key and placeholder parity between `fa` and `en` catalogs.
- Repository agent rules (`AGENTS.md`) and workspace skills under `.agents/skills/` (`telegram-bridge-dev`, `telegram-bridge-usage`, `telegram-bridge-ops`) for development, CLI usage, and VM operations.
- Fail-closed placeholder defaults (`owner_id=0`, `bot_username="<YOUR_BOT>"`) with gitignored `config.local.json` loader (`config.local.example.json` template) so zero personal identifiers live in the repository.
- Pre-commit and GitHub Actions CI PII/secret guardrail (`scripts/check_no_pii.py`, `.githooks/pre-commit`, `.github/workflows/ci.yml`).

### Changed
- Extracted all remaining user-facing strings from domain, gateway, daemon, and presentation modules into `i18n.py`.
- Updated `render_export_html()` to emit locale-matched `dir='rtl'|'ltr'`, `dir='auto'`, and `unicode-bidi: plaintext`.

## [1.0.0] - 2026-12-17

### Added
- Clean layered Python 3.11+ package `telegram_bridge/` (stdlib-only at runtime) with strict separation into `config`, `errors`, `logging_utils`, `state`, `presentation`, `transport`, `domain`, and `entrypoints`.
- Protocol-based `TelegramTransport` and `CredentialProvider` interfaces for dependency injection and isolated offline testing.
- Centralized frozen configuration (`BridgeConfig`, `BridgePaths`, `TelegramLimits`, `BridgeTiming`) with environment variable overrides.
- Cross-platform exclusive file locking (`fcntl.flock` + in-process `RLock` on POSIX; `msvcrt` + `RLock` on Windows) and `0700`/`0600` private state permissions.
- Structured stderr JSON logger with automatic secret and credential-surrogate scrubbing (`scrub_secrets`).
- Hardened platform hook script `hooks/telegram-inbox.sh` with orphan recovery, malformed JSONL poison-pill quarantine, and locked archive appends.
- Comprehensive pytest test suites (`tests/test_firewall_security.py`, `tests/test_presentation.py`, `tests/test_reminders_approvals.py`, `tests/test_state_concurrency.py`, `tests/test_flows_and_cli.py`) alongside the standalone `tests/test_listener.py`.
- `pyproject.toml` configuring `ruff` (lint + format), `mypy --strict`, and `pytest`, plus `.gitignore`, `.gitattributes`, `README.md`, `CHANGELOG.md`, and `LICENSE`.
- Critically reviewed and hardened build specification `MUSE_TELEGRAM_BRIDGE_PROMPT.md` (v1.1) with inline changelog.

### Changed
- Refactored `bin/tg.py` and `bin/listener.py` into thin, backward-compatible facades over `telegram_bridge.entrypoints`.
- Upgraded `bin/ensure-listener.sh` with numeric heartbeat validation, atomic heartbeat writes, `--user` systemd bus fallback, and env-override passthrough.
- Updated `/saved` bookmarks to use stable random IDs (preserving backward compatibility with numeric callbacks) so lists > 10 items always target the right bookmark.

### Security
- Removed the `method != "getChat"` bypass in the outbound `chat_ok` guard so every method carrying `chat_id` or `from_chat_id` enforces the owner-only firewall.
- Extended `SecretGuard` to scan `message.caption` and `edited_message` text/caption, fixed the trailing-`-` bot token regex bug, and added Persian ZWNJ (`رمز‌عبور`), `کلمه عبور`, `گذرواژه`, AWS `ASIA`, and Stripe `sk_live_`/`rk_live_` patterns.
- Hardened group invocation detection with case-insensitive word-boundary regex and UTF-16 entity matching to prevent `@<bot>_fake` prefix spoofing.
- Added strict `https://` URL validation for `secure-link`, path-traversal validation for `getFile` downloads and temp files, multipart filename sanitization, HTML `language-*` attribute sanitization, and 50 MB upload / 20 MB streaming download enforcement.
- Blocked boolean/string sender ID type confusion in `OwnerFirewall`.

### Fixed
- Eliminated TOCTOU lost-update races across `settings`, `approvals` (single-use atomic consume), `reminders`, `saved`, `prompts`, `suggestions`, and `nudged`.
- Fixed `rotate_state()` data-loss race by acquiring file locks *before* reading and using atomic replacement, plus added `.old.gz` archival for `inbox.archive.jsonl` and cleanup for `/tmp/tg_*` and expired state entries.
- Fixed clean-finish violations by deleting leftover thinking bubbles on multi-chunk sends, `--long file`, media/album uploads, and `/cancel`; auto-closing expired mode prompts after 10 min; and deleting all temporary messages created by `/test` (including the broken-HTML fallback message).
- Fixed per-bubble race between `_thinker` and `consume_thinking` via per-bubble locking, plus added `last_send` stop detection and 429 `retry_after` backoff in `_thinker`.
- Fixed `html_split()` oversized single-word overflow without breaking HTML entities or UTF-16 surrogate pairs.
- Fixed `parse_when()` crashing on invalid clock times (`25:99`), consuming trailing numbers (`1h 30 pushups`), lowercasing reminder text, and false-triggering on bare numeric replies.
- Fixed quiet hours muting reminders (reminders now explicitly set `disable_notification: false`) and equal `quiet_from == quiet_to` muting for 24h.
- Fixed one-shot callback menu checkmarks corrupting `copy_text` / `inline` buttons into `https://t.me`, and guarded all callback parsers against malformed/stale data.
- Fixed `hooks/telegram-inbox.sh` `set -e` subshell failure on empty inbox and unlocked `inbox.archive.jsonl` appends.
