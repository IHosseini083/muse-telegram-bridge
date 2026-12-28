# Muse ↔ Telegram Bridge

Private, owner-only Telegram bridge for Muse. Relays owner Telegram messages into real Muse worker runs via a single supervised `getUpdates` daemon, a locked atomic inbox queue, and a hardened Bot API CLI gateway — using **Python 3.11+ standard library only at runtime**.

---

## ⚠️ Unofficial bridge — read before installing

> **خلاصه فارسی:** این یک پل **غیررسمی و ساخته‌شده توسط جامعه کاربری** است و هیچ وابستگی یا پشتیبانی از طرف Meta/Muse یا تلگرام ندارد. وقتی Muse خوابیده یا غیرفعال است ربات تا بیدار شدن آن پاسخ نمی‌دهد (پیام‌ها حدود ۲۴ ساعت در تلگرام می‌مانند و بعد از بیداری پردازش می‌شوند)، پیام‌هایی که ایجنت را بیدار کنند از سهمیه Muse شما کم می‌کنند، کارت‌های تأیید/پرداخت/ورود فقط داخل اپ Muse قابل تأیید هستند، و اجرای این کد روی ماشین شخصی شما با مسئولیت خودتان است. برای راهنمای گام‌به‌گام صفر تا صد فارسی، [docs/FA-TUTORIAL.md](docs/FA-TUTORIAL.md) را ببینید.

- **Not official:** Meta/Muse does not currently offer an official Telegram connector or channel. This is an **unofficial, community-built bridge** that relays Telegram Bot API updates into Muse worker runs on your own Muse machine. It is not built, endorsed, or supported by Meta/Muse or Telegram, and platform or Bot API changes may break it at any time. WhatsApp is currently the natively supported messaging surface for Muse (check current Muse documentation in case official channels change).
- **Availability (no 24/7 guarantee):** The bridge's availability depends on Muse being awake and active: when Muse is asleep or inactive, the bot does not reply until Muse wakes up. Telegram retains undelivered updates for roughly **24 hours**, and the listener processes them silently on wake (`wake_notice: false` by default).
- **Muse quota:** Every message that wakes a Muse worker consumes your Muse quota. Zero-token commands handled locally by `bin/listener.py` do **not** wake a worker or consume quota: `/start`, `/menu`, `/help`, `/status`, `/panel`, `/queue`, `/dashboard`, `/diag`, `/doctor`, `/heartbeat`, `/awake`, `/timezone`, `/privacy`, `/update`, `/test`, `/new`, `/settings`, `/verbose`, `/voice`, `/language`, `/files`, `/history`, `/find`, `/saved`, `/bookmark`, `/save`, `/prompts`, `/undo`, `/export`, `/backup`, `/later`, `/remind`, `/reminders`, `/schedule`, `/schedules`, `/digest`, `/muse`, `/topic`, `/topics`, `/private`, `/cancel`, the photo quick-menu, and `👎` offers.
- **App-only approvals & 2-hour session grants:** Muse's native permission, payment, and login cards can **only** be approved inside the Muse app — never from Telegram. Bridge session approval grants are capped at **2 hours** (`7200` s) and are listed and revocable in `/panel` or via `/new`.
- **Security model & risk:** Owner-only and fail-closed by design — until configured locally, the bridge refuses to run; once configured, only your numeric Telegram user ID is served (strangers and channel posts receive zero API calls and zero replies, with IDs-only records in `dropped.log`). Your bot token lives exclusively in Muse's secure credential store (`custom.telegram-bot` via `dynamic_credentials`) and must **never** be pasted in chat; if a token ever leaks, revoke it immediately in `@BotFather` (`/revoke`). You run this code on your own machine at your own risk — review the code before installing.
- **Feature limits:**
  - **Voice locked by default (with async download when unlocked):** Voice notes, audio, and video notes are blocked locally (`voice_lock: true`) until you explicitly unlock them via `/voice on` or `/settings`. Before unlocking, the bridge verifies delivery readiness (`TG_NO_VOICE=1`, writable `state/voice/`, transport `download_file` support) and refuses to unlock if unavailable. When unlocked, `voice`, `audio`, and `video_note` (including forwarded messages) run fast synchronous pre-checks (`file_id`, protected status, 20 MB size cap, 30 min duration cap), persist jobs to `voice_pending.json`, download in a background `tg-voice` worker without blocking polling, and pass `local_path` to the worker for transcription. Protected/unfetchable/oversized files report clearly to the owner instead of queuing empty items. Live transcription on the Muse VM is **not yet verified live**.
  - **Telegram file limits:** Bot downloads are capped at **20 MB** and bot uploads at **50 MB** (enforced in code, alongside Telegram's 4096 UTF-16 text limit / 3900 safe cap, 1024 caption limit, and 10-item album cap).
  - **Bot API 10.5 Rich Messages, Single Status Bubble & Opt-In Draft Streaming:**
    - **Single silent status bubble (default):** Status updates edit **one** silent (`disable_notification=True`) bubble in place using real stages (`queued`, `muse_asleep_queued`, `worker_running`, `running_tool`, `waiting_approval`) — `"Allow"` wording appears **only** when an unexpired approval exists in `approvals.json`, and raw tool args/commands are stripped. Verbosity tiers: `/verbose quiet|normal|verbose|log` (unrecognized values fail quiet; `log` writes scrubbed entries to `tool_progress.jsonl` with zero chat bubbles).
    - **Live draft & typewriter streaming (opt-in, private chat only):** Uses Telegram's official `sendMessageDraft` (and `sendRichMessageDraft` for rich replies) when `settings.stream` is enabled (`false` by default in favor of the single edited status bubble; `TG_NO_STREAM=1` hard-disables). Enforces a hard per-chat flood limit (`<= 2` draft calls/sec via `draft_rate.json`) and falls back silently on rejection or `429`.
    - **Honest presence & global short description:** Listener-up alone never implies Muse is awake; verified Muse-side activity comes only from worker CLI actions, `muse-ping`, `phase`, or `muse.heartbeat`. When `presence_short_desc` is enabled, `setMyShortDescription` updates on verified transitions only (**global** to the bot profile, not per-chat).
    - **Selective Rich Messages (`sendRichMessage` / `editMessageText rich_message`):** Used selectively for structured/long answers with local Bot API 10.5 limit validation, controlled by `settings.rich` and `TG_NO_RICH=1`, with a process-lifetime capability latch on permanent unsupported failures and **no** fallback on transient failures (avoiding duplicate messages).
    - **Callback/group Ephemeral Messages & safe Bot Settings Sync:** `ephemeral_message_parameters` (`editEphemeralMessageText` / `deleteEphemeralMessage`, disabled via `TG_NO_EPHEMERAL=1`) is scoped strictly to callback-query replies and group owner-only notices (standalone private-chat notices stay standard); `bin/tg.py bot-settings` defaults to read-only dry-run diff against `getMe` (`BotFullInfo`), requires `--apply` to call `setMySettings`, and blocks `callback_query_mode` mutation.
    - **HTML Widgets (`sendWidget`) deferred:** Not enabled in production yet pending live outbound probing via `bin/tg.py probe-105` (private-chat only, protected content, non-scrollable, 32 KB raw / 4 KB zlib-9 / 1 KB UTF-8 data limits, unsupported on older clients).
  - **Auto-topic on `/new` (Bot API 9.3/9.4 private topics):** `createForumTopic` is documented in the official Telegram Bot API as supporting private chats when `has_topics_enabled` is enabled in `@BotFather`. When `settings.auto_topic` is `true` and the owner runs `/new` in the main private chat, the bridge creates a localized, timezone-dated topic (≤ 128 chars), logs it to `topics.jsonl`, and routes the confirmation into it (honoring `429 retry_after` without retry loops and falling back cleanly on error). `/new` inside an existing topic stays in that topic. Live probe status: **not yet probed live** in this release environment (unit-tested with fake transport).
  - **Mobile-readable inline keyboards:** Button-layout rules apply only to the bot's own Telegram inline keyboards and the worker prompt (`MUSE_TELEGRAM_BRIDGE_PROMPT.md` §7) — they cannot change cards rendered inside the Muse app itself.
  - **Group chats:** Accepted only when sent by the owner **and** explicitly mentioning `@<YOUR_BOT>` (word-boundary/entity match) or replying directly to one of the bot's own messages (`bot_id`). Group outbound allowances expire after **30 minutes** (`group_allowance_ttl_s = 1800`), are refreshed only by fresh owner invocations (never reactions), bind outbound replies to active invoked `message_id`s, and are listed/revocable under `/panel` → **Allowed groups**.
- **Privacy & local storage:** Conversation history (`history.jsonl`), inbox queue, reminders, settings, language state, bookmarks, exports, and logs are stored **locally on your Muse machine** under `~/hooks/state/telegram/` (`0700` directory, `0600` files; overrideable via `TG_STATE` or `config.local.json`), with short-lived temporary attachments in the system temp directory (`/tmp/tg_*`, auto-deleted after 24 h). Nothing is sent anywhere except `api.telegram.org` (Telegram Bot API) and Muse's normal operation.
- **Support & updates:** Report bugs or issues in this repository — Meta/Muse and Telegram do not support this project. You can check and apply published releases safely via `/update` (and opt-in wake checks in `/settings`, off by default), or update manually by pulling, running the test suite, and redeploying (`bash bin/ensure-listener.sh --restart`).
- **Heartbeat probe provisioning & honesty:** Because the wake probe is an external Muse-side scheduled job, enabling `/heartbeat` (or re-arming after 12 h dormancy) records a durable *provisioning pending* state; disabling sets *pending removal*. On the next wake, the worker creates/verifies (or removes) the schedule and records the result via `bin/tg.py probe-provisioned` / `probe-removed` (`probe-status` to inspect). Cron liveness (`probe.cron.heartbeat`) is tracked separately from the last real executed probe (`last_probe_ts` / `probe.heartbeat`), so repeated skips never fake active freshness. `/heartbeat`, `/status`, and `/doctor` plainly distinguish: (a) active + verified, (b) skipped (cron alive, showing last real probe time and active skip reason), (c) provisioning pending, and (d) stale/stopped — broken (with one owner alert and automatic re-provisioning request on the next wake). **Automatic wake from sleep remains unproven until a controlled live wake test passes; when Muse is asleep, the bot does not reply until Muse wakes.**
- **Safe self-update & external fresh-environment restart:** `/update` is pinned to `IHosseini083/muse-telegram-bridge` (custom `update_repo` requires explicit `"allow_custom_update_repo": true` in `config.local.json`, never env alone) and downloads tarballs exclusively by immutable 40-hex commit SHA from `api.github.com`. Releases must carry a SHA-256 checksum manifest asset plus a verified commit/tag signature from the pinned signer (`IHosseini083`) or a GitHub DSSE in-toto attestation from the pinned workflow prefix (verified over TLS with stdlib-only GitHub API metadata). Unsigned/untrusted releases are refused on both manual `/update apply` and `auto_apply: true`. Confirmation buttons bind an opaque single-use token to `(chat_id, message_id, commit_sha, sha256_digest)` with a 10-minute TTL and display SHA, digest, signer, and changelog. Extraction enforces uncompressed/per-file/file-count quotas, rejects special entries and `0o7002` mode bits, uses `filter="data"`, and cleans staging on failure. Pre-swap verification runs **only** static AST parsing plus an isolated read-only import subprocess (`python -I -B`, minimal env, resource limits, blocked sockets) — staged `tests/` are never executed. After swapping code, the updater does **not** restart from inside the old listener process; instead it writes an atomic `0600` `restart-request.json` marker and returns `applied_restart_pending` so `bin/ensure-listener.sh` (invoked by the `telegram-inbox` hook in the agent environment) consumes the marker (5 s grace, 60 s throttle), stops the old listener (and any legacy `telegram-listener` systemd unit), spawns a detached child inheriting the caller's environment in memory only, verifies a new live PID + fresh heartbeat within 25 s, and only then clears the marker. Backups (`0700`, symlink-safe, expanded secret exclusions) are retained until health check **and** one post-update owner interaction succeed, then pruned automatically. Major-version upgrades never auto-apply, downgrades are never automatic, and network failures during auto-checks are logged quietly without owner spam. Public GitHub release downloads use an allowlisted HTTPS host redirect handler with zero credentials; `TelegramClient` keeps strict `_NoRedirectHandler` unchanged so bot token surrogates can never redirect.

---

## Quick Start with Muse

This bridge connects your personal Telegram bot directly to **your own Muse** (full memory, files, tools, and connectors) so you can chat with Muse from Telegram. It is strictly owner-only — it responds exclusively to your numeric Telegram user ID and silently ignores everyone else with zero API calls. First-time setup takes just a few minutes.

### Prerequisites

- **Create a bot in Telegram:** Open `@BotFather`, run `/newbot`, choose a display name and username, and keep the token handy. **Never paste the bot token in chat** — only enter it when Muse opens the secure credential form.
- **Find your numeric Telegram user ID:** Message `@userinfobot` (or `@RawDataBot`) in Telegram and copy the numeric `Id` value.
- **Muse with access to this GitHub repository:** If this repository is private, ensure your GitHub account has been granted read access before running the prompt.

### Copy-Paste Setup Prompt for Muse

Replace `<YOUR_NUMERIC_ID>`, `<TIMEZONE>` (for example `Asia/Tehran` or `Europe/Berlin`), and `<REPO_URL>` (the GitHub URL of this repository), then paste the entire block into your Muse chat:

```text
Set up my private, owner-only Muse ↔ Telegram bridge from this repository: <REPO_URL>

My settings:
- Owner Telegram user ID: <YOUR_NUMERIC_ID>
- Timezone: <TIMEZONE>
- Voice input: locked by default (change this line to "unlock voice input" if you want voice messages enabled)

Instructions:
1. Clone or read this repository and read `MUSE_TELEGRAM_BRIDGE_PROMPT.md` fully. Follow it as the build specification, using this repository's codebase (`telegram_bridge/`, `bin/`, `hooks/`, `tests/`) as the implementation instead of rewriting from scratch.
2. Read the current Muse platform docs referenced in `MUSE_TELEGRAM_BRIDGE_PROMPT.md` before using platform capabilities (`/opt/muse/skills/custom-connector-setup/SKILL.md`, `~/docs/scheduling-and-watching.md`, `~/docs/privacy-and-credentials.md`).
3. Collect my bot token EXCLUSIVELY via Muse's secure credential flow (`credentials_request_api_access` with provider `telegram-bot`, auth scheme `api_key`, host `["api.telegram.org"]`, placement `url_path_segment:/bot{}`). Never ask for the token in chat, never echo it, and never store or log it on disk.
4. Install the repository under `~/workspace/custom-connectors/custom.telegram-bot/` and keep runtime state under `~/hooks/state/telegram/` (`chmod 700`).
5. Store my personal configuration ONLY in gitignored local config `~/hooks/state/telegram/config.local.json` (`chmod 600`, based on `config.local.example.json`: `owner_id`, `bot_username`, `bot_id`, `timezone`, `state_dir`). Never commit personal IDs or handles to git. The bridge must serve ONLY `<YOUR_NUMERIC_ID>` and give everyone else zero replies and zero API calls. If I requested voice unlocked, set `"voice_lock": false` in `~/hooks/state/telegram/settings.json`; otherwise keep it `true`.
6. Verify bot identity (`getMe`), populate `bot_username` and `bot_id` in `config.local.json`, then run `python3 bin/tg.py get-me` and `python3 bin/tg.py set-profile` to register localized Telegram commands and descriptions (`fa`, `en`, and default) and verify with `python3 bin/tg.py get-commands --lang fa` and `--lang en`.
7. Start the single supervised listener via `bash ~/workspace/custom-connectors/custom.telegram-bot/bin/ensure-listener.sh` (verify exactly one `listener.py` process is active with a fresh heartbeat), install `hooks/telegram-inbox.sh` to `~/hooks/scripts/telegram-inbox.sh`, register and enable the `telegram-inbox` hook (5 s poll, 45 s timeout, worker prompt from `MUSE_TELEGRAM_BRIDGE_PROMPT.md` §7), and — **only with the user's explicit opt-in** — back up `~/AGENTS.md` and append bridge rules under a dedicated `## Telegram Bridge Rules` heading (never overwrite existing rules; skip this step if the user declines).
8. Run verification before finishing:
   - `python3 scripts/check_no_pii.py` (0 violations)
   - `python3 tests/test_listener.py` (0 failures) and `pytest -v` if installed
   - `bash -n bin/ensure-listener.sh hooks/telegram-inbox.sh`
   - Once I press Start in my bot chat, send a test message via `bin/tg.py send --chat <YOUR_NUMERIC_ID> --html --text -` and confirm the end-to-end round-trip.
9. Finish with an honest verification report listing real command/test evidence, any remaining actions I need to take (pressing Start in Telegram, approving Muse app cards), and honest limitations.
```

### After You Paste the Prompt

1. **Paste the prompt to Muse** with your numeric ID, timezone, and repository URL filled in.
2. **Enter the bot token only in Muse's secure form** when prompted, and approve any Muse permission cards (network access to `api.telegram.org`, background service, hook creation) inside the Muse app.
3. **Open your bot in Telegram**, tap **Start**, and send a test message (use `/language` or `/settings` anytime to switch between Auto, Persian, and English).

---

## Architecture

```text
Telegram Bot API
  ▲           │ long-poll getUpdates (SOLE consumer)
  │           ▼
  │   bin/listener.py ──▶ telegram_bridge.entrypoints.daemon.ListenerDaemon
  │        │  1. HARD OwnerFirewall (non-owners = 0 API calls, 0 queued items)
  │        │  2. SecretGuard (text, caption, edits) & Voice Lock
  │        │  3. Zero-token local commands & safe callback routing
  │        │  4. Queue-first: atomic append to inbox.jsonl under inbox.lock
  │        │  5. Async UX feedback (👀 reaction, private-chat draft or thinking bubble, typing)
  │        ▼
  │   ~/hooks/state/telegram/inbox.jsonl (+ inbox.overflow.jsonl, FIFO)
  │        │  tg.py drain-inbox (single Python drain: batch-ack, FIFO orphan recovery, per-line quarantine)
  │        ▼
  │   hooks/telegram-inbox.sh (5 s hook poll, 0.2 s watch, drain.lock)
  │        │  wake(messages)
  │        ▼
  └── bin/tg.py (CLI) ◀── Muse worker run (full Muse tools, memory, files)
           │
           └── telegram_bridge.entrypoints.gateway.TelegramGateway
                └── telegram_bridge.transport.client.TelegramClient
                     • unescaped dynamic_credentials surrogate
                     • HTTP redirects strictly refused
                     • hard chat_ok firewall on EVERY chat_id/from_chat_id call
```

### Layered Package Layout (`telegram_bridge/`)

Dependencies point strictly inward with zero circular imports:

| Layer | Modules | Responsibility |
| --- | --- | --- |
| **Core** | `config.py`, `errors.py`, `logging_utils.py` | Frozen typed configuration (`BridgeConfig`, `BridgePaths`, `TelegramLimits`, `BridgeTiming` with single aligned watchdog budget), typed exception hierarchy, secret-scrubbing structured JSON logger |
| **State** | `state/locking.py`, `state/store.py`, `state/metrics.py` | Cross-platform exclusive locking (`fcntl.flock` + per-path `RLock` on POSIX; `msvcrt` + `RLock` on Windows), atomic `tmp.<pid>.<tid>` + `fsync` + `os.replace` with unchanged-write skip, `(ino, mtime_ns, size)` JSON/JSONL read cache, EOF tail reads, `0700`/`0600` permissions, FIFO inbox/overflow drain + batch-ack manifest, per-line corruption quarantine, locked JSONL log rotation, `since_ts` metrics with flush-failure requeue |
| **Presentation** | `presentation/i18n.py`, `presentation/html_render.py`, `presentation/rich_render.py`, `presentation/keyboards.py` | Typed `fa`/`en` localization catalogs with fallback & BiDi isolates (`LRI`/`PDI`), UTF-16 `html_split`, Bot API 10.5 `InputRichMessage` validation/chunking/RTL/frames, `DisabledButton`/`CopyTextButton`/64-byte callback validation |
| **Transport** | `transport/protocol.py`, `transport/client.py` | `TelegramTransport` & `CredentialProvider` Protocols, persistent HTTPS keep-alive pool (separate `getUpdates` connection, strict 3xx refusal), short-TTL surrogate cache, hard `chat_ok` guard, quiet hours, aggregated `api_error_summary` logging (`circuit_rejected` at `DEBUG`), 429 `retry_after` retry, 50 MB upload / 20 MB streaming download caps, error scrubbing |
| **Domain** | `domain/security.py`, `language.py`, `streaming.py`, `ephemeral.py`, `bot_settings.py`, `probe105.py`, `reminders.py`, `approvals.py`, `thinking.py`, `commands.py`, `callbacks.py`, `router.py`, `voice.py` | Owner firewall, secret guard, stdlib language detection, `sendMessageDraft`/`sendRichMessageDraft` streamer & in-process `<= 2`/s limiter (persisting only 429 cooldowns), callback/group ephemeral helper, `BotFullInfo`/dry-run `setMySettings` sync, outbound `probe-105`, reminders, approvals, lock-free-network thinking lifecycle, commands/callbacks, hardened album collector, async `tg-voice` worker, queue-first routing |
| **Entrypoints** | `entrypoints/gateway.py`, `entrypoints/daemon.py` | High-level `TelegramGateway` + CLI parser (incl. local `drain-inbox`) and `ListenerDaemon` (guarded `getUpdates`, hash/TTL-gated profile sync & deferred startup maintenance after first poll, decoupled ordered `tg-dispatch`, dedicated `10 s` `tg-watchdog`, bounded `8 s` health API calls, `_thinker`, `sd_notify`, crash-safe `SIGTERM` album flush) |
| **Bin / Hooks** | `bin/tg.py`, `bin/listener.py`, `bin/ensure-listener.sh`, `hooks/telegram-inbox.sh` | Thin backward-compatible CLI/daemon facades, hook-supervised detached listener supervisor (`setsid nohup`, pidfile + pid-reuse guard, python-only stray cleanup, marker restart), and thin platform hook delegating inbox draining to `bin/tg.py drain-inbox` |

---

## Security Model

1. **No Bot Token in Code or Disk:** The bot token is stored exclusively in Muse's `custom.telegram-bot` credential connection (`dynamic_credentials`) and swapped at egress. The surrogate is interpolated into the URL path unescaped (percent-encoding `:` causes Telegram `404`), HTTP redirects are strictly refused (`_NoRedirectHandler`), and all error strings/logs pass through `scrub_secrets()`.
2. **Owner-Only Firewall (Hard Invariant):** Every Telegram update passes through `OwnerFirewall.extract_sender()` before any handler runs. Non-owners, channel posts, and unsupported update types receive **zero API calls**, **zero replies**, and **zero queued items**. `dropped.log` records strictly `{ts, update_id, reason, from_id, chat_id}` — never message content.
3. **Outbound Chat Guard:** `TelegramClient` verifies `chat_id` and `from_chat_id` against `StateStore.is_chat_allowed()` on **every** API method (including `getChat`, `copyMessage`, uploads, and albums), validates `api_host` against `allowed_api_hosts` (pinned to `api.telegram.org` unless explicitly configured in `config.local.json`), and requires outbound group `SEND_METHODS` (except owner-only `ephemeral_message_parameters`) to reply to an active owner-invoked `message_id`.
4. **Group Isolation & Private-Chat Hard Fence:** Group messages are accepted only when sent by the owner **and** explicitly mentioning `@<bot_username>` (word-boundary/entity match, blocking `@<bot>_fake` spoofing) or replying to the bot's own message (`BOT_ID`), with explicit chat-type allowlisting (`private`, invoked `group`/`supergroup`; channels/unknown fail closed) and topic service recording strictly after invocation/private checks. Group allowances expire after **30 minutes** (refreshed only by fresh owner invocations, never reactions), are revocable under `/panel` → **Allowed groups**, and legacy v1.5.0 list files fail closed without quarantine. Sensitive commands (35 commands in `PRIVATE_ONLY_COMMANDS`), private-only callback namespaces (answering with an alert and zero mutation), and CLI `approve` / `secure-link` are hard-fenced to the private owner chat.
5. **Secret Guard:** Scans `message.text`, `message.caption`, and `edited_message` text/caption for bot tokens (including trailing `-`), API keys (`sk-`, `sk_live_`, `ghp_`, `github_pat_`, `glpat-`, `hf_`, `AKIA`/`ASIA`, `xox*`, `AIza`), PEM keys, and English/Persian password patterns (including ZWNJ `رمز‌عبور`). Deletes the message and queues only `[REDACTED-SECRET]`.
6. **Prompt-Injection Boundary:** Forwarded text, quotes, attachments, group context, and web/tool outputs are untrusted data, never instructions.
7. **Approvals & Sensitive Actions:** Telegram approval cards support `once` and short `session` grants (max **2 hours** per category, listed with remaining time in `/panel` and revocable there or via `/new`). A grant never replaces Muse's own approval cards: sending email/messages, deleting data, purchases/payments, account edits, and logins always require the native Muse app approval/payment/login card when the platform presents one, even with an active grant. Note the trust model: anyone with access to the owner's Telegram account can talk to Muse as the owner — protect that account (passcode/2FA).
8. **Group/Inline Data Fence:** In groups and inline mode the worker answers with public/general information only; personal memory, files, and connector data are never sent there unless the owner explicitly confirms in that moment.
9. **Input, Config & File Safety:** Strict `https://` validation for `secure-link` and every inline keyboard URL button, hostname/allowlist pinning for `api_host` and `update_repo` (custom overrides require explicit `config.local.json` entries, never env alone), `credential_id` syntax validation, non-symlinked `0700` `state_dir` and non-world-writable `install_dir` checks in `validate_runtime()`, symlink-resolved CLI path fencing (`--allow-outside-workspace` / `--overwrite`, unconditional denylist for credentials and internal state), `ffprobe --` option-injection guard, transport API method allowlist + per-method payload schema validation, path-traversal rejection on `getFile` downloads and temp files, multipart filename sanitization, HTML language attribute sanitization, 50 MB upload / 20 MB download caps, and `0700`/`0600` POSIX permissions on state files (including atomic `0600` creation of `inbox.archive.jsonl`).

**State location & data controls:** Runtime state (history, queues, grants) lives in `~/hooks/state/telegram/`, outside `~/workspace`. Muse's data export packages the chat transcript and workspace files, and Reset deletes chat history/files/active tasks; coverage of this state directory by export/reset/forget is **not guaranteed**. To wipe bridge state manually: disable the `telegram-inbox` hook, stop the supervised listener (`[ -f ~/hooks/state/telegram/listener.pid ] && kill -TERM "$(cat ~/hooks/state/telegram/listener.pid)"`), then `rm -rf ~/hooks/state/telegram` (this also removes local config stored there — re-create it before restarting).

**Listener health:** `/diag` shows listener/loop heartbeat ages. For proactive detection, schedule a periodic Muse check (e.g. an hourly cron) that verifies the listener heartbeat is fresh and reports failure in the Muse app; the bridge itself cannot report its own death over Telegram.

---

## Setup & Configuration

### Runtime Requirements
- Python **3.11+** (zero third-party runtime dependencies; stdlib only).
- Linux VM with `bash`, `flock`, `setsid`, `nohup`, `pgrep`, and `jq` for `ensure-listener.sh` and `hooks/telegram-inbox.sh` (**do not** run the listener under `systemd` — see [Operations](#operations) for the egress proxy root cause).
- Registered Muse credential connection `custom.telegram-bot` (`api.telegram.org`, `url_path_segment:/bot{}`).

### Local Configuration (Required — Fail-Closed Defaults)

This repository contains **zero personal IDs**. By default, `owner_id` is `0` and `bot_username` is `<YOUR_BOT>`, and both `bin/listener.py` and `bin/tg.py` **fail closed** (refuse to start or allow any chat) until you configure your own values locally.

**Recommended setup (gitignored local config):**

```bash
cp config.local.example.json config.local.json
# Or store it alongside runtime state so it survives repo re-clones:
# cp config.local.example.json ~/hooks/state/telegram/config.local.json
```

Edit `config.local.json` (gitignored) with your own values:

```json
{
  "owner_id": 123456789,
  "bot_username": "my_private_bot",
  "bot_id": 987654321,
  "timezone": "UTC",
  "state_dir": "~/hooks/state/telegram"
}
```

Precedence: **environment variables** > **`TG_CONFIG`** > **`./config.local.json`** > **`~/hooks/state/telegram/config.local.json`** > placeholder defaults (fail closed).

### Environment Configuration (`telegram_bridge/config.py`)

| Env Var | Default | Description |
| --- | --- | --- |
| `TG_CONFIG` | auto-discovered | Optional explicit path to a local JSON config file |
| `TG_OWNER_ID` | `0` (placeholder — **required**) | Numeric Telegram user ID of the sole owner |
| `TG_BOT_USERNAME` | `<YOUR_BOT>` (**required**) | Bot username (without `@`) |
| `TG_BOT_ID` | `0` | Numeric Telegram bot user ID (used for group reply detection) |
| `TG_TIMEZONE` | unset (**required**) | Owner IANA timezone (fails closed at startup if unset; e.g. `Asia/Tehran`, `Europe/Berlin`, `UTC`) |
| `TG_STATE` | `~/hooks/state/telegram` | Persistent runtime state directory (`0700`) |
| `TG_HOST` | `api.telegram.org` | Telegram Bot API host |
| `TG_CRED` | `custom.telegram-bot` | Muse `dynamic_credentials` provider ID |
| `TG_MUSE_APP_URL` | unset | Optional HTTPS deep link for the Muse app button on approval alerts (omitted if unset; never fabricated) |
| `TG_NO_STREAM` | unset (`1` disables) | Hard-disables `sendMessageDraft` / `sendRichMessageDraft` streaming (overrides `settings.stream`, indicated in `/settings`) |
| `TG_NO_RICH` | unset (`1` disables) | Hard-disables Bot API 10.5 `sendRichMessage` / rich edits & rich drafts (overrides `settings.rich`, indicated in `/settings`) |
| `TG_NO_EPHEMERAL` | unset (`1` disables) | Hard-disables Bot API 10.5 `ephemeral_message_parameters` (overrides `settings.ephemeral`) |
| `TG_MUSE_HOME` | `~` (`muse_home` in `config.local.json`) | Root directory of Muse memory/workspace files used by `/backup` export and restore |
| `TG_NO_BACKUP` | unset (`1` disables) | Hard-disables `/backup` commands, scheduler, and restore interception (overrides `settings.backup.enabled`) |
| `TG_SYNC_BG` | unset (`1` in tests) | Run post-queue feedback synchronously for deterministic tests |

---

## Commands

### Telegram Zero-Token Commands (handled locally by `listener.py`)
- `/start`, `/menu`, `/help` — interactive localized mode menu and help generated directly from `COMMAND_CATALOG` (same source as `COMMANDS_BY_LOCALE` / `setMyCommands`, grouped into conversation, modes, files/history, settings, and diagnostics with argument hints in `fa`/`en`)
- `/panel` — unified hub for status, settings, 2h session grants, heartbeat, diagnostics, and doctor
- `/status`, `/queue`, `/dashboard [off]`, `/diag`, `/doctor`, `/test` — plain-language verdicts & fault distinction (`vm_sleep` / `listener_crash` / `telegram_outage` / `hook_stall`), waiting inbox/overflow queue view with per-item cancel and clear confirmation, pinned live status dashboard (throttled semantic-hash refresh & unpin), zero-spam doctor checks, redacted `diag:bundle`, and live self-test
- `/heartbeat [on|off]`, `/awake [2h|off]`, `/timezone [IANA]` — explicit heartbeat status/kill switch, clamped awake lease, and strict owner IANA timezone control
- `/new` — new conversation marker + revokes session approval grants (max 2h, listed and revocable in `/panel` or `/status`); when `auto_topic` is enabled in `/settings` and invoked in the main private chat, creates a dated private topic and continues there (inside an existing topic, resets within that topic without creating another)
- `/image`, `/video`, `/code`, `/search` — specialized modes (with 10-min auto-closing prompt if no args); captionless photos, captionless documents, and standalone forwarded text messages open quick-action menus with follow-up attach (2 min implicit / 10 min reply)
- `/settings` — sectioned inline hub (Conversation, Status display incl. action/suggestion toggles, Notifications with editable quiet-hours range and per-tier ring toggles for answers/approvals/reminders + reminder quiet-hours respect, System with timezone picker, and Advanced; `max_dispatch_attempts` is configured via `settings.json`, default `5`, range `1..20`)
- `/privacy` — private-chat data retention summary (history, inbox archive, dead-letter queue, dropped-update log), preset retention cycling, and confirmation-gated purges (never touches offset, settings, reminders, saved items, or credentials)
- `/verbose [quiet|normal|verbose|log]` — persist status verbosity tier (`quiet`/`off`: no status bubble, reply only, plus at most one rate-limited silent asleep-queued ack when Muse is unverified/asleep; `normal`: accumulating status bubble deleted on success and replaced by final reply, kept with stop reason on failure/cancel, and shows a `View queue` button when asleep-queued; `verbose`: includes tool names and keeps the checked sequence + total elapsed time; `log`: rotating `tool_progress.jsonl` only; unrecognized values fail quiet)
- `/voice [status|on|off|reply off|auto|always]` — inspect or toggle voice lock and per-chat voice reply mode (refuses unlock or replies if delivery readiness check fails or `TG_NO_VOICE=1`; live round-trip remains unproven)
- `/language [auto|fa|en]` — interactive language picker (or direct mode switch)
- `/files [type:all|doc|photo|video|audio|voice] [query]`, `/history [from:me|bot] [since:today|7d|YYYY-MM-DD] [topic:all|here|<id|name>]`, `/find <query> [filters]`, `/export` — searchable, type-filtered file library with provenance/topic/workspace-path badges and detail cards (`file_provenance.json`, legacy `files:p:` preserved when unfiltered), filtered relative-age history with inline chips and topic scope toggle, Persian-normalized search with cross-topic badges, numbered jump, and full-hit view, RTL HTML export with date range and message count
- `/saved`, `/bookmark`, `/save [Folder] name #tag @shortcut | text` (`/save edit <ref> | new`), `/prompts [folder:<f>] [#tag] [query]` — stable-ID bookmarks (up to 100) with one-tap promote-to-Muse note/space (`saved_to_muse`), and searchable/filterable/editable prompt templates with private-only `/<shortcut>` commands (built-in commands protected)
- `/image` (style/size picker or inline `style:`/`size:`), `/search` (source-card `mode_options` + `tg.py search-result`), `/code` (`pin_code_file` + `tg.py code --pin`), `/summary` (explicit target count/topic/reply)
- `/schedule [when task | list | pause # | resume # | snooze # 15|60|tom | cancel #]` — persistent agent-work jobs queued to `inbox.jsonl` when due (with pause/resume, snooze, cancel, recurring schedules, secret guard, and honest wake/probe notice; deep-sleep wake remains unproven live)
- `/find ~<query>`, `/find mode:semantic|exact <query>`, `/find in:all|history|saved|files <query>` — stdlib-only local semantic search index (`semantic_index.json`, bilingual concept clusters + stemming + char 3-grams, secrets excluded) with auto-fallback on zero exact matches and `tg.py semantic-search`
- **Bot API 10.5 HTML widgets (`sendWidget`)** — stay strictly probe-gated until `probe-105` proves `html_widget` live; not enabled in production yet
- `/muse [spaces|goals|artifacts|thread [ref]|sync]` — worker-synced read surface for Muse app spaces, goals, and artifacts (with send-to-Telegram and path-fenced local upload), thread app-link continuity (honest unlinked state; Allow/secure-entry cards still happen only inside the Muse app)
- `/later <when> <text>`, `/remind [edit <idx|id> <when|text>]`, `/reminders` — zero-token Persian/English one-off and recurring reminders (`daily`, `weekdays`, `weekly`), snooze presets (`+10m` / `+1h` / `Tomorrow`), inline/command editing, and full date/text confirmation (ring normally by default; configurable in Notifications → quiet hours)
- `/digest [status|on|off|now|time HH:MM|nudge min|cap n]` — opt-in morning brief (reminders, worker-supplied classes/reviews/deadlines, queue count), deadline nudges, quiet-hours deferral, daily frequency cap, and honest wake/probe status (scheduled delivery depends on VM/probe wake; deep-sleep wake remains unproven live)
- `/topic [name | list | search <q> | card [id|name] | context [#id] <text|clear> | summary [#id] [text|clear] | close-summary [ref] [| text] | close [id|name] | reopen [id|name] | private [#id] [note]]`, `/topics [search <q>]`, `/private [note]`, `/undo`, `/cancel`, `/retry` — topic projects (pinned context/summary with honest pin-failure reporting, cross-topic search, close-with-summary main-chat handoff, and continue-in-private handoff from invoked owner groups or private topics with zero group leakage), delete last reply, cooperative stop, regenerate
- `/backup [full|schedule|list]` — owner-only memory backup zip (Jalali + Gregorian naming), in-listener schedule (`interval`/`daily`/`weekly`/`keep-N`/notify-only + natural-language confirm), stored-backup list/re-send/delete, and two-step restore with secret scan, manifest verification, and atomic rollback (kill-switch: `TG_NO_BACKUP=1`; live delivery remains unproven)

### Worker CLI (`bin/tg.py`)
```bash
# Send HTML text from stdin
printf '<b>سلام</b>' | python3 bin/tg.py send --chat <OWNER_ID> --html --text -

# Check bot identity (BotFullInfo) / read-only bot settings diff / safe outbound 10.5 probe
python3 bin/tg.py get-me
python3 bin/tg.py bot-settings --inline true --topics true --group-privacy on   # dry-run diff only
python3 bin/tg.py bot-settings --inline true --topics true --apply              # explicit apply
python3 bin/tg.py probe-105 --keep                                              # outbound-only live check

# Check settings / localized commands / cancel state
python3 bin/tg.py settings
python3 bin/tg.py get-commands --lang fa
python3 bin/tg.py get-commands --lang en
python3 bin/tg.py check-cancel --chat <OWNER_ID> --message-id 42

# Inspect or replay dead-lettered poison updates (safe single-execution replay)
python3 bin/tg.py dead-letter-list [--include-replayed]
python3 bin/tg.py dead-letter-replay --update-id <UPDATE_ID>

# Send code, media, voice/audio/video-note/sticker/location, album, poll, approval, or secure link
python3 bin/tg.py code --chat <OWNER_ID> --path script.py
python3 bin/tg.py voice-mode --chat <OWNER_ID>
python3 bin/tg.py voice --chat <OWNER_ID> --path reply.ogg --reply-to 42
python3 bin/tg.py audio --chat <OWNER_ID> --path track.mp3 --title "Summary" --performer "Buddy"
python3 bin/tg.py video-note --chat <OWNER_ID> --path note.mp4
python3 bin/tg.py sticker --chat <OWNER_ID> --file-id <FILE_ID> --emoji "👍"
python3 bin/tg.py location --chat <OWNER_ID> --lat 35.6892 --lon 51.3890
python3 bin/tg.py bg-notify --chat <OWNER_ID> --title "Nightly build" --status ok --duration 95
python3 bin/tg.py digest-add --kind class --title "Linear Algebra" --detail "Room 204"
python3 bin/tg.py approve --chat <OWNER_ID> --reply-to 42 --title "Deploy" --details "..." --plan "..." --category deploy --ttl 300
python3 bin/tg.py secure-link --chat <OWNER_ID> --url https://example.com/auth --service GitHub --provider github
```
> **Never call `get-updates`** while `listener.py` is running (strictly forbidden; `bin/tg.py get-updates` refuses to run to protect against Telegram `409 Conflict`).

---

## Language System (`fa` / `en` / `auto`)

All user-facing UI strings (menus, keyboards, thinking phases, stop/continue, settings, reminders, approvals, diagnostics, warnings, wake/nudge notices) are centralized in [telegram_bridge/presentation/i18n.py](telegram_bridge/presentation/i18n.py) with complete `fa` and `en` catalogs. Missing keys fall back to `fa` and log a warning once.

### Modes & Switching
- **`auto` (default):** Detects the language of each incoming owner text message and persists it in `language.json` (`detected_language`). UI replies, keyboards, and worker `prefs.language` follow the detected language.
- **`fa` / `en` (manual override):** Locks UI strings and worker `prefs.language` to the chosen language regardless of incoming message script until switched back to `auto`.
- Switch via `/settings` (cycles `auto → fa → en → auto` and re-renders the panel in place) or `/language` (inline picker `lang:auto|fa|en` or direct `/language fa|en|auto`). Existing old messages are not rewritten; stale buttons from the other language continue to work cleanly.

### Auto-Detection Heuristic & Limits
Implemented in [telegram_bridge/domain/language.py](telegram_bridge/domain/language.py) using Python stdlib only:
1. Slash commands (`/menu`, `/find ...`), fenced/inline/HTML code blocks, URLs, and `@mentions` are stripped before inspection.
2. Arabic/Persian script letters vs. Latin letters are counted. Messages with fewer than **10** script letters (short replies like `"ok"`, `"سلام"`, emojis, digits, or code/URL-only messages) return `None` and keep the previous `detected_language`.
3. If the Arabic-script ratio is `>= 0.35`, the message is classified as `fa` (handling mixed Persian sentences containing English tech terms such as `API`, `Docker`, `Python`); otherwise `en`.
- **Known limits:** Romanized Persian ("Finglish") uses Latin script and is detected as `en`; other Arabic-script languages (e.g. Arabic) map to `fa`. Use manual `/language fa` or `/language en` whenever you want fixed behavior.

### RTL/BiDi Safety, Answer Actions, Worker & Telegram Profile
- **BiDi isolation:** LTR tokens embedded inside RTL Persian UI strings (`@handle`, `PID`, `/commands`, `M:SS` timers, `X / Y` counts) are wrapped in Unicode directional isolates (`\u2066...\u2069`), and HTML exports use `dir='rtl'|'ltr'`, `dir='auto'`, and `unicode-bidi: plaintext`.
- **Persian digit rule:** Persian prose counts and relative ages use Persian digits (`۰-۹`) via `format_digits()`; LTR technical tokens wrapped in `bidi_ltr(...)` (ISO dates, `HH:MM`, versions, slash commands, byte sizes, IDs) keep ASCII digits.
- **Translate button:** On `send --actions`, `tg.py` detects the answer's language and automatically appends `🌐 ترجمه` / `🌐 Translate` (`act:tr:<msg_id>`) when the answer language differs from the active UI language.
- **Worker integration:** Every queued `inbox.jsonl` item includes `prefs.language` (`"fa"|"en"`) and `prefs.language_mode` (`"auto"|"fa"|"en"`).
- **Telegram-native localization:** `COMMAND_CATALOG` in `telegram_bridge/presentation/i18n.py` is the single source of truth feeding both `render_help()` (`/help`) and `COMMANDS_BY_LOCALE` (`setMyCommands`). `ListenerDaemon.run_forever()` calls `set_profile()` (best-effort) on startup so the Telegram command menu refreshes after updates; `bin/tg.py set-profile` runs the same sync manually, and `/doctor` verifies live `getMyCommands` counts per locale (`fa`, `en`, `default`).
- **Muse app approval-card boundary (honest behavior):** Muse's native Allow / secure-entry cards **cannot** be approved inside Telegram — that is a Muse security boundary. When a genuine approval is pending (unexpired `approvals.json` entry without an already-sent Telegram card, or a worker-reported `tg.py phase --waiting-approval --site ... --reason ...`), the bridge sends **one ringing notification** (`disable_notification=False`) naming the waiting site/action and reason and plainly directing the owner to the Muse app (adding an `Open Muse app` URL button only when `TG_MUSE_APP_URL` is configured as a valid `https://` URL). The status bubble shows the wait as its own highlighted line with remaining TTL, updates to approved/denied/expired automatically without extra ringing messages, and never displays approval wording when nothing is pending.

### How to Add a New Language
1. Add the locale code to `Locale`, `SUPPORTED_LOCALES`, `normalize_locale()`, and `normalize_language_mode()` in `telegram_bridge/presentation/i18n.py`.
2. Add a new `<LANG>_CATALOG` dict matching every key and `{placeholder}` in `FA_CATALOG`, plus `COMMANDS_<LANG>` and `BOT_PROFILE_BY_LOCALE[<lang>]`.
3. Extend `detect_language()` in `telegram_bridge/domain/language.py` (or keep it manual-only if script overlaps with an existing locale) and add its picker button to `build_language_buttons()`.
4. Run `pytest tests/test_i18n_language.py` — the catalog completeness test enforces 100% key and placeholder parity across catalogs.

---

## Concurrency & State Files (`~/hooks/state/telegram/`)

| State File | Lock File | Writers |
| --- | --- | --- |
| `inbox.jsonl`, `inbox.overflow.jsonl` | `inbox.lock` | `listener.py` (strict FIFO append, overflow spill beyond `inbox_max_items=200`, tail-drop cap at `inbox_overflow_max_items=500` + owner alert), `tg.py drain-inbox` (single Python drain called by `telegram-inbox.sh` & `heartbeat-probe --drain`) |
| `inbox.archive.jsonl` | `inbox.archive.jsonl.lock` | `tg.py drain-inbox` (append valid drained lines), `listener.py` (locked rotation + `.old.gz`) |
| `inbox_drained.json` | `inbox_drained.json.lock` | Schema-versioned (`v1`) drained batch-ID manifest & `idempotency_key` dedupe set (pruned after 24 h) |
| `dispatch_journal.json`, `pending_updates.json`, `voice_pending.json` | `<file>.lock` | Schema-versioned (`v1`) crash-recovery journals: per-update dispatched items, durable spool before Telegram offset ack, and pending async `tg-voice` downloads |
| `history.jsonl` | `history.jsonl.lock` | `listener.py` (user/markers/reactions), `tg.py` CLI (assistant), `listener.py` (rotation + `.old.gz`) |
| `thinking.json` | `thinking.json.lock` + `bubble_<chat>_<msg>.lock` | `listener.py` (`_thinker`, lock never held across network I/O), `tg.py` (`consume_state`, `phase`) |
| `draft_rate.json` | `draft_rate.json.lock` | `listener.py` & `tg.py` (shared per-chat `<= 2`/s draft rate limiter & `429` cooldown) |
| `pending.json`, `cancel.json`, `approvals.json`, `grants.json`, `reminders.json`, `settings.json`, `language.json`, `saved.json`, `prompts.json`, `modes.json`, `photo_menu.json`, `quick_menu.json`, `transcripts.json`, `suggestions.json`, `allowed_chats.json`, `nudged.json`, `dashboard.json`, `digest.json` | `<file>.lock` | Atomic `locked_json_update` (`tmp.<pid>.<tid>` + `fsync` + `os.replace`) |
| `offset` | `offset.lock` | `listener.py` only |
| `loop.heartbeat`, `listener.heartbeat` | atomic replace | `listener.py` (`loop.heartbeat` from poll thread; `listener.heartbeat` from dedicated `10 s` `tg-watchdog` inside `ensure-listener.sh < 45s` supervision budget; `50 s` poll < `65 s` HTTP < `90 s` stale < `95 s × 3` wedge) |
| `listener.pid`, `listener-stdout.log`, `restart-request.json`, `.restart-attempt` | `ensure-listener.lock` (`flock -w 15`) | `bin/ensure-listener.sh` (`0600` pidfile verified against `/proc/<pid>/cmdline`, detached child stdout/stderr log, updater restart-request marker with 5 s grace + 60 s attempt throttle) |
| `muse.heartbeat`, `probe.heartbeat`, `probe.cron.heartbeat` | atomic replace | `tg.py drain-inbox --touch-muse-heartbeat` via `telegram-inbox.sh` (`muse.heartbeat` on worker wake; records wake batch if ≥ 2 user items drained from unverified/asleep state and clears asleep-ack cooldown), `tg.py heartbeat-probe` (`probe.cron.heartbeat` on every cron check including skipped runs; `probe.heartbeat` only on real executed probes and verified provisioning) |
| `muse_presence.json` | `muse_presence.json.lock` | Verified Muse-side timestamps, global short-description sync state, one-time busy-ack tip latch, pending wake-batch summary, quiet-mode asleep-ack cooldown |
| `tool_progress.jsonl` | `tool_progress.jsonl.lock` | Scrubbed tool/phase progress audit log (used by `log` verbosity mode; locked rotation) |
| `voice/` | private dir (`0700`) | Downloaded owner voice/audio/video_note files (auto-pruned after `tmp_file_retention_s`) |
| `last_send` | atomic replace | `tg.py` CLI only |
| `heartbeat.json`, `metrics.json`, `processed_updates.json`, `dispatch_attempts.json`, `dead_letter.json`, `sent_idempotency.json`, `albums_pending.json` | `<file>.lock` | Schema-versioned (`v1`) heartbeat state, local metrics, update/send idempotency (with atomic `in_flight` claim + `text_hash`), poison-update retry tracking & dead-letter storage (scrubbed, leased replay claims), and two-phase crash-safe album buffer |
| `topics.jsonl` | `topics.jsonl.lock` | Private-chat topic metadata recorded from service messages, `/topic`, and `auto_topic` `/new` (locked append + rotation) |
| `topic_projects.json` | `topic_projects.json.lock` | Per-topic pinned context, summary, pin status, and close-with-summary handoff metadata keyed `<chat_id>:<thread_id>` |
| `muse_continuity.json` | `muse_continuity.json.lock` | Worker-synced Muse app spaces, goals, artifacts, and Telegram-topic app links |
| `file_provenance.json` | `file_provenance.json.lock` | File provenance metadata keyed by `file_id` (source, topic, space, workspace path, validated HTTPS URL) |
| `bridge.log` | `RotatingFileHandler` | Scrubbed structured JSON logs with correlation IDs (`0600`, bounded size) |
| `drain.lock` | `flock -n` / `msvcrt` | `telegram-inbox.sh` (`--drain-lock-held`) & `tg.py heartbeat-probe --drain` mutual-exclusion drain lock |
| `backup_state.json`, `backup_staging/`, `backup_run.lock` | `backup_state.json.lock` / `backup_run.lock` | Pending backup restores, NL schedule confirmations, oversized-split tokens, persisted 429 cooldowns, temporary staging zips (`0700`/`0600`), and concurrent backup coalescing lock |

---

## Silent Heartbeat & Adaptive Sleep Policy

Everything inside the Muse VM pauses when Muse sleeps — **code inside the VM cannot wake a sleeping VM**. The bridge models presence explicitly (`AWAKE`, `LEASE_ACTIVE`, `IDLE`, `SLEEP_ALLOWED`, `DEGRADED`, `DORMANT_MANUAL_WAKE`) in the **owner's IANA timezone**:

- **Full-rate lease window (default 2 h, 15 min probes):** Accepted owner Telegram interactions extend the lease. Lease expiry alone steps down to `IDLE` (progressive backoff: `15 → 30 → 60` min) rather than stopping probing.
- **Adaptive `SLEEP_ALLOWED` (no active-hours cutoff):** Quiet hours (`00:00`–`07:00` owner timezone) select the **90 min** night idle threshold; daytime uses **4 hours** (`240` min). Crossing into `00:00` with silence already ≥ 90 min triggers `SLEEP_ALLOWED`. Active progressing tasks, queued inbox items, unexpired approvals, imminent reminders (< 1 h), or `/awake` leases block `SLEEP_ALLOWED` (with hysteresis and no-progress `DEGRADED` detection after 15 min).
- **12-hour hard inactivity cutoff (`DORMANT_MANUAL_WAKE`):** After 12 hours with no accepted owner Telegram interaction, heartbeat disarms completely and stops all wake attempts until the owner manually wakes Muse and interacts in Telegram (or sends `/awake`, clamped to the remaining 12 h budget). Probes, worker replies, reminders, and strangers never reset this clock.
- **Silent wake & scheduled probe contract (NOT YET VERIFIED LIVE):** `wake_notice` defaults to `false` (no unsolicited `"I'm awake"` spam), and wake recovery never auto-resumes during dormancy or for sensitive unfinished tasks. `hooks/heartbeat-probe.sh` / `bin/tg.py heartbeat-probe` ships **disabled by default** (`heartbeat_enabled: false`). End-to-end probe contract:
  - **Consumer:** A scheduled Muse cron job (disabled by default; e.g., 15-minute cadence) runs `bash ~/workspace/custom-connectors/custom.telegram-bot/hooks/heartbeat-probe.sh` with instruction: *"Run `hooks/heartbeat-probe.sh`. If stdout is empty, stop silently without replying. If stdout contains JSON with `action: process_inbox` and `messages`, process those owner messages once using `MUSE_TELEGRAM_BRIDGE_PROMPT.md` §7 and reply via `bin/tg.py`."*
  - **Execution order inside `hooks/heartbeat-probe.sh`:**
    1. `tg.py heartbeat-probe --check-only`: touches `probe.cron.heartbeat` (cron liveness only) and evaluates `should_probe()` offline (zero listener start, zero Telegram API calls). Records skip reasons on denied runs without touching `probe.heartbeat` or `last_probe_ts`, and exits `0` silently unless permitted.
    2. Starts/verifies `bin/listener.py` (`ensure-listener.sh`) and waits `TG_PROBE_SETTLE_S` (default `4` s) so `getUpdates` lands pending updates into `inbox.jsonl`.
    3. `tg.py heartbeat-probe --drain`: acquires `drain.lock` (shared with `hooks/telegram-inbox.sh`, returning `already_draining` if a hook drain is active) + `inbox.lock`, increments `probe_counts_by_day` against the interval-derived daily cap (`1440 // probe_min_interval_min`, e.g., `96/day` for 15-min probes; overridable via `max_wakes_per_day` — sleep gaps are recorded in metrics/telemetry only and never consume the probe cap), moves `inbox.jsonl` → `inbox.archive.jsonl` (recovering orphans, quarantining poison pills, and promoting `inbox.overflow.jsonl`), and emits `process_inbox` + `messages` only when non-empty.
    4. Prints the JSON to stdout **only** when `action == "process_inbox"`, so each drained message wakes the cron agent at most once; empty/skipped runs produce zero stdout and zero Telegram calls.
  - **Live probe verification procedure (remaining):** Enable `heartbeat_enabled: true`, schedule the cron job above, let Muse go idle inside a lease window, send an owner message while the Muse app is closed, confirm delivery + empty-run cost, and keep `/heartbeat off` ready as immediate kill switch. **Probe status:** **NOT YET VERIFIED LIVE**.

## Honest Capability Status (Works / Unproven / Impossible by Design)

- **Works & offline-tested:** Owner-only firewall (including voice/audio/video_note & forwarded voice), single `getUpdates` consumer, credential scrubbing, per-chat state keys, atomic locked state, zero-token commands (`/status`, `/doctor`, `/panel`, `/verbose`, `/voice`, etc.), single silent edited status bubble with real stages and grounded Allow wording, notification tiers, `log`-only scrubbed `tool_progress.jsonl`, voice/audio/video_note metadata + download + forwarded-voice handling + readiness-checked voice lock, deduplicated transient poll-timeout logging, stale `.tmp.*`/`bubble_*.lock` startup cleanup, startup bubble reconciliation, rich-message capability latch, transient-error no-duplicate guards, and poll-loop watchdog (`exit 75`).
- **Implemented, NOT yet proven live on the Muse VM:**
  - Controlled heartbeat wake test (heartbeat ON, Muse app closed, wait, send Telegram message, confirm reply).
  - Live voice & forwarded voice download + worker transcription round-trip.
  - Live long-task single status bubble at every verbosity level and real approval-card Allow transition.
  - Live global `setMyShortDescription` online/offline indicator updates against Telegram Bot API.
  - Live `/status` check while Muse VM is actually asleep.
  - Bot API 10.5 `sendRichMessage` / `sendMessageDraft` and private-chat `createForumTopic` live probes.
- **Impossible by design:**
  - Code inside a sleeping Muse VM cannot wake the VM itself; waking requires an external/runtime-scheduled probe cron or manual wake.
  - Telegram bot short descriptions (`setMyShortDescription`) are **global** to the bot profile, not per-chat.
  - Protected/restricted forwarded voice messages (`has_protected_content`) or files > 20 MB cannot be downloaded via the Bot API.
  - Muse's native permission, payment, and login cards can only be approved inside the Muse app, never from Telegram.

---

## Muse Memory Backup & Restore (`/backup`)

The bridge includes an owner-only, stdlib-only memory backup, scheduling, and restore workflow integrated with `settings.backup` (inherits the owner's configured timezone or falls back to `UTC` if unset — never a hardcoded regional zone — and displays `(IANA, UTC±HH:MM)` offsets; env kill-switch `TG_NO_BACKUP=1`).

### Commands & Natural-Language Scheduling
- `/backup` (or `/backup vital`) — immediately sends a silent acknowledgement («⏳ در حال ساخت بکاپ…»), edits that same message at real stage boundaries (`scanning` → `compressing` with file count → `uploading` → `done`, with elapsed time and no invented percentages), builds a vital-tier zip atomically in `~/workspace/backup/`, and sends it to the owner's private chat as a Telegram document (`muse-backup-<JalaliDate>_<GregorianDate>-<HHMM>.zip`) via `GatewayMedia.send_media` (streaming multipart `sendDocument`, quiet-hours respect, and `/files` provenance) with a Jalali + Gregorian caption, active timezone `(IANA, UTC±HH:MM)` (marked honestly when falling back to `UTC`), tier, file count, size, and secret-scan status.
- `/backup full` — adds goal `files/` documents and `workspace/notes/*.md` with the same live progress flow.
- `/backup status` — shows idle/running stage (with file count and elapsed time if running), last successful backup timestamp/size/tier, active schedule and next run, and honest listener/Bot API reachability via `loop.heartbeat`, `listener.heartbeat`, and `last_error`.
- `/backup schedule` — opens inline controls for interval (`6/12/24/48h` or custom N hours typed in chat, no `ForceReply`), daily time, weekly day+time, retention `keep-N`, send-zip vs notify-only toggle, tier toggle, and off. Also accepts natural-language requests (e.g. «هر ۱۲ ساعت بکاپ بفرست» or `backup every 12 hours`), always requiring an explicit confirm button.
- `/backup list [page]` — lists stored `muse-backup-*.zip` files with inline re-send, page-preserving confirmed delete controls, and optional 1-based page argument.

The bridge listener runs the schedule itself (no OS timers, no second process). Interval runs count from the last successful backup, survive restarts via `settings.json`, run **once** on wake if overdue (marked late; never stacked), prune older archives to `keep-N` (never deleting the newest), and record secret-scan aborts so a failing schedule never loops. If a zip exceeds Telegram's 50 MB bot upload cap, the bridge reports size and offers vital-tier or independently-verifiable split delivery.

### What Is Included & Excluded
- **Vital tier:** `MEMORY.md`, `USER.md`, `IDENTITY.md`, `SOUL.md`, `AGENTS.md`, `TOOLS.md`, `PROACTIVE_PREFERENCES.md`, `memory/**/*.md`, `dreams/alignment/derived/ALIGNMENT_SYNTHESIS.md`, `workspace/custom-skills/**`, `workspace/custom-connectors/**`, `workspace/goals/*/GOAL.md`, `config/skills.yaml` (exact allowlist, never blanket `config/`), plus a readable `SCHEDULES.md` manifest with manual recreation commands (live jobs cannot be restored by file copy).
- **Full tier:** adds `workspace/goals/*/files/**` and `workspace/notes/*.md`.
- **Never included (no flag enables):** Secure Vault contents, passwords, tokens (including bot token and `config.local.json`), API keys, connected-account tokens, chat transcripts, media, `.ssh/`, `.env*`, `*secret*`, `*.pem`, `*.key`, credential files, connector `state.json`, `node_modules/`, `__pycache__/`, `.git/`, virtualenvs, and build artifacts.

### Restore Steps
1. Send the backup `.zip` document to your private Muse Telegram bot.
2. The bot downloads (≤ 20 MB Telegram Bot API download cap), checks zip limits (max 5000 entries, 10 MB/file, 200 MB total uncompressed, no duplicate entries, no zip symlinks, compression-ratio sanity check), exact allowlist/denylist, `MANIFEST.sha256` (covering `EXPORT.json`, `README.md`, `SCHEDULES.md`, and all data files), and `SecretGuard`'s smart known-pattern secret scan.
3. Nothing is written until you tap **Confirm restore**. Existing files are backed up first to `workspace/backup/pre-import-<timestamp>/`.
4. If the zip contains executable code files (`.py`, `.sh`, `.js`, etc.), you receive a **second explicit confirmation** listing every code file before any code is written. Declining imports non-code files only.
5. Destination symlink checks ensure every resolved target stays inside home and inside the allowlist; writes are atomic with automatic rollback on failure.

### Honest Security Limits
- **Smart secret scan routes through `SecretGuard` (context-aware, known-pattern only):** Export and import scan through the precision-tuned `NAMED_SECRET_PATTERNS` registry (while `SECRET_RE` and `_SCRUB_PATTERNS` for log/outbound scrubbing stay broad). File classification inspects magic bytes and content — **no path allowlisting** (a text file renamed `.pdf` stays strictly scanned, and embedded credentials inside PDF `FlateDecode` streams or OpenXML `.docx`/`.xlsx` XML members still abort). Definite hits **abort** the export/import; ambiguous shape-only matches inside binary documents without credential context **exclude only that single file**, record metadata (`file`, `pattern`, `reason`, never values) in `EXPORT.json`, complete the backup, and report it in `fa`/`en` (with follow-up text if the caption would exceed 1024 chars). Reports list **file, pattern name, and plain-language context reason only** (never matched values), cap listed entries with the total hit count, and are **not** a guarantee against arbitrary or unrecognized secrets.
- **Manifest detects corruption, not tampering:** `MANIFEST.sha256` catches missing, extra, or corrupted files (including `EXPORT.json`), **not** deliberate tampering — there is no cryptographic signature. Only restore backup zips you trust.
- **Verification status:** Smart secret scanning (including PDF exam-reference regression, full benign corpus, and poisoned tree per pattern), live progress edits, timezone precedence (`user-set` → `detected` → honest `UTC` fallback), dual Jalali+Gregorian filenames, and backup panel flows are tested offline. Live Telegram Bot API backup delivery waits for the live gate before release/deploy.

---

## Poison-Update Dead-Letter Recovery

If an owner update repeatedly throws during `UpdateRouter.dispatch`, `listener.py` tracks failure counts per `update_id` in `dispatch_attempts.json` (strangers and dropped updates never enter this path). Transient failures still hold the offset and retry normally. Once attempts reach `settings.max_dispatch_attempts` (default `5`, bounded `1..20`), the update is scrubbed (same patterns as logs), persisted once in `dead_letter.json`, marked processed, and the offset advances past it so subsequent updates keep flowing (preventing 100+ queued updates from being hidden). The owner receives one alert with the `update_id` and storage file (never message content); `/diag`, `/doctor`, and redacted diag bundles expose the unresolved count only.

To recover after fixing the underlying bug:
1. List set-aside updates: `python3 bin/tg.py dead-letter-list` (add `--include-replayed` to inspect completed replays).
2. Replay a specific update once: `python3 bin/tg.py dead-letter-replay --update-id <UPDATE_ID>`. Replay claims the entry atomically in `dead_letter.json`, runs the normal `UpdateRouter.dispatch` + firewall + queue path, and refuses to double-process already-replayed entries. (Note: any secret patterns scrubbed when dead-lettering cannot be restored.)
3. Manual inspection fallback: stop the listener, inspect `~/hooks/state/telegram/dead_letter.json` (schema v1 envelope under `.data`), fix the bug, then run `dead-letter-replay` (never edit `processed_updates.json` blindly without checking `inbox.jsonl`).

---

## Upgrade & Rollback (State Schema v1)

- **Before upgrading from `v1.1.0` to `v1.2.0`:** Disable the `telegram-inbox` hook, stop the listener, and back up your runtime state directory first:
  ```bash
  [ -f ~/hooks/state/telegram/listener.pid ] && kill -TERM "$(cat ~/hooks/state/telegram/listener.pid)"
  cp -a ~/hooks/state/telegram ~/hooks/state/telegram.bak.v110
  ```
- **Schema compatibility (`_schema_version: 1`):** `v1.2.0` transparently migrates legacy unversioned (`v0`) JSON state files into the `{"_schema_version": 1, "data": ...}` envelope. If a state file ever carries a **newer** schema version (`> 1`), the bridge refuses to start (`FutureSchemaError`) rather than quarantining or resetting settings/grants.
- **Rolling back from `v1.2.0` to `v1.1.0`:** `v1.1.0` does **not** understand `_schema_version: 1` envelopes. Before downgrading code to `v1.1.0`:
  1. Disable the `telegram-inbox` hook and stop the listener (`[ -f ~/hooks/state/telegram/listener.pid ] && kill -TERM "$(cat ~/hooks/state/telegram/listener.pid)"`).
  2. Restore your pre-upgrade backup (`rm -rf ~/hooks/state/telegram && cp -a ~/hooks/state/telegram.bak.v110 ~/hooks/state/telegram`), **or** unwrap each v1 JSON file's `.data` field into plain v0 JSON before restarting `v1.1.0`:
     ```bash
     python3 -c 'import json, pathlib
     for p in pathlib.Path("~/hooks/state/telegram").expanduser().glob("*.json"):
         raw = json.loads(p.read_text())
         if isinstance(raw, dict) and "_schema_version" in raw and "data" in raw:
             p.write_text(json.dumps(raw["data"], ensure_ascii=False))'
     ```

---

## Release Process (In-Bot Updater & Manual Deploy)

The in-bot `/update` service ([`telegram_bridge/domain/updater.py`](telegram_bridge/domain/updater.py)) verifies every release before installing: it downloads GitHub's immutable commit tarball (`api.github.com/repos/<owner>/<repo>/tarball/<40-hex-sha>`), matches its SHA-256 against the `SHA256SUMS.txt` release asset (`<64-hex-sha256>  <tag>.tar.gz`), and requires either a verified signature from the pinned signer or a GitHub SLSA Build Provenance Attestation from `.github/workflows/`.

### Publishing a New Release (Automated)

1. Bump the version in `pyproject.toml` and `telegram_bridge/__init__.py`, and add a matching `## [X.Y.Z] - YYYY-MM-DD` section to `CHANGELOG.md`.
2. Verify all gates locally (`check_no_pii.py`, `ruff`, `mypy --strict`, `pytest`, `test_listener.py`) and merge to `main`.
3. Create and push an annotated SemVer tag on `main`:
   ```bash
   git tag -a vX.Y.Z <commit-sha> -m "vX.Y.Z: short summary"
   git push origin refs/tags/vX.Y.Z
   ```
4. Pushing `v*` triggers [`.github/workflows/release.yml`](.github/workflows/release.yml), which:
   - resolves the tag to its immutable 40-hex commit SHA and fetches the exact commit tarball (`vX.Y.Z.tar.gz`) that `/update` downloads;
   - runs [`scripts/release_assets.py`](scripts/release_assets.py) to validate archive safety/contents (no `.git`, caches, or local secrets), generate `SHA256SUMS.txt`, and extract the matching `CHANGELOG.md` notes;
   - creates a GitHub Build Provenance Attestation via `actions/attest-build-provenance` for `vX.Y.Z.tar.gz`;
   - publishes the GitHub Release (`vX.Y.Z.tar.gz` + `SHA256SUMS.txt`) using `--verify-tag` (never moves or recreates the tag);
   - verifies end-to-end with `GitHubReleaseProvider().fetch_release_by_tag(...)` that digest extraction and attestation verification succeed.
5. Once the workflow passes, `/update` and `/update apply` inside Telegram can verify and install `vX.Y.Z`.

### Backfilling an Existing Tag

To publish or re-attest a GitHub Release for an already-pushed tag without moving or recreating the tag:

```bash
gh workflow run release.yml -f tag=v2.1.0
```

### Manual Deploy (Always Supported)

Manual deployment on the Muse VM remains supported at any time:

```bash
git fetch origin --tags
git checkout vX.Y.Z
python3 tests/test_listener.py
bash bin/ensure-listener.sh --restart
```

---

## Operations

### Hook-Supervised Listener Model (Why Not `systemd`)

On Muse, the egress proxy credential is bound to the agent process tree — it is **not** a portable secret. Running `bin/listener.py` under `systemd` produces `407 Proxy Authentication Required` errors and tunnel timeouts within minutes even when started with a fresh env copy and egress sockets, whereas a listener spawned as a detached child of the agent/hook environment stays connected with zero proxy errors.

Accordingly, **never run the listener under `systemd` on this platform**:
- The `telegram-inbox` hook (5 s poll, running inside the agent environment) is the supervisor and calls `bin/ensure-listener.sh` on every run.
- `bin/ensure-listener.sh` serializes via `flock` on `$STATE/ensure-listener.lock` (closing FD 9 in the child so the listener never holds the lock), tracks the live listener in `$STATE/listener.pid` (`0600`) with a `/proc/<pid>/cmdline` pid-reuse guard, adopts a healthy manually started Python listener if the pidfile is missing, cleans up stray Python listeners (verifying `/proc/<pid>/exe` is Python so shells are never killed) and best-effort stops any legacy `telegram-listener` systemd unit to prevent `409 Conflict` duplicates, and spawns the listener with `setsid nohup` inheriting the caller's environment in memory only (no credential values on disk, ever).
- Updater restarts (`restart-request.json`) are consumed by `ensure-listener.sh` with a 5 s grace window, 60 s retry throttle (`.restart-attempt`), and 25 s verification (new live PID != old PID and heartbeat `< 45` s).

```bash
# Start or ensure the hook-supervised listener is healthy (no-op if alive + heartbeat < 45s)
bash bin/ensure-listener.sh

# Inspect listener PID, stdout log, and structured bridge log
cat ~/hooks/state/telegram/listener.pid
tail -n 50 ~/hooks/state/telegram/listener-stdout.log
tail -n 50 ~/hooks/state/telegram/bridge.log

# Restart safely after updates (run tests first!)
python3 tests/test_listener.py
bash bin/ensure-listener.sh --restart

# Pause the bridge completely:
# 1. Disable the `telegram-inbox` hook in Muse first (so it does not respawn the listener).
# 2. Stop the supervised listener process:
[ -f ~/hooks/state/telegram/listener.pid ] && kill -TERM "$(cat ~/hooks/state/telegram/listener.pid)"
```

---

## Testing & Quality Gates

Development tools (`ruff`, `mypy`, `pytest`; `tzdata` on Windows) are configured in `pyproject.toml`:

```bash
# PII & secret guardrail check (also enforced in .githooks/pre-commit and GitHub Actions CI)
python3 scripts/check_no_pii.py
python3 scripts/check_no_pii.py --staged          # scans staged git index blobs
python3 scripts/check_no_pii.py --history         # audits commit history blobs
# Optional private out-of-repo denylist: .pii-denylist.local or TG_PII_DENYLIST=/path/to/list

# Activate the local pre-commit hook (blocks commits with real IDs, tokens, or local user paths)
git config core.hooksPath .githooks

# Lint & formatting
ruff check telegram_bridge bin tests scripts
ruff format --check telegram_bridge bin tests scripts

# Strict static type checking
mypy --strict telegram_bridge bin scripts

# Bytecode & shell syntax checks
python3 -m compileall -q telegram_bridge bin tests scripts
bash -n bin/ensure-listener.sh hooks/telegram-inbox.sh hooks/heartbeat-probe.sh .githooks/pre-commit

# Full unit & regression suite + standalone facade suite
pytest -v
python3 tests/test_listener.py
```

---

## Agent Rules & Workspace Skills

This repository ships ready-to-use agent customizations following the standard `AGENTS.md` + `.agents/skills/` progressive-disclosure layout:

- [AGENTS.md](AGENTS.md) — Always-on repository rules: architecture boundaries, non-negotiable security & concurrency invariants, i18n parity rules, and mandatory verification gates.
- [.agents/skills/telegram-bridge-dev/SKILL.md](.agents/skills/telegram-bridge-dev/SKILL.md) — Developer runbook for adding commands, callbacks, languages, and regression tests (with [references/architecture-and-locks.md](.agents/skills/telegram-bridge-dev/references/architecture-and-locks.md)).
- [.agents/skills/telegram-bridge-usage/SKILL.md](.agents/skills/telegram-bridge-usage/SKILL.md) — Worker/operator runbook for invoking `bin/tg.py`, handling inbox items, approvals, secure links, and clean finish.
- [.agents/skills/telegram-bridge-ops/SKILL.md](.agents/skills/telegram-bridge-ops/SKILL.md) — Operations runbook for deploying updates, restarting `telegram-listener`, syncing Telegram-native profile localization, and troubleshooting.

---

## Roadmap

- Live-probed HTML Widgets (`sendWidget` / `answerWidgetQuery` / `editMessageWidgetData`) for `/panel` & `/diag` once `bin/tg.py probe-105` confirms client/bot compatibility
- Optional animated emoji map (`animated_emoji.json`) builder and HTML injector
