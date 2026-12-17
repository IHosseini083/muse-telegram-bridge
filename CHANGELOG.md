# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Security
- Session approval grants capped at 2 hours (was 24h), listed with remaining time in `/panel`, and revocable there; grants never replace Muse app approval/payment/login cards for sensitive actions.
- Group/inline data fence in the worker prompt: public answers only, no personal memory/files/connector data without explicit in-the-moment confirmation.

### Changed
- Availability wording corrected to match Muse docs (computer stays on; temporary unavailability only during VM replacement/maintenance or outages).
- Install-time `~/AGENTS.md`/memory changes now require explicit user opt-in.
- Documented state-directory export/reset coverage limits, manual cleanup, and listener health-check guidance; refreshed stale `CONNECTOR.md` verification notes.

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
