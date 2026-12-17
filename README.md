# Muse ↔ Telegram Bridge

Private, owner-only Telegram bridge for Muse. Relays owner Telegram messages into real Muse worker runs via a single supervised `getUpdates` daemon, a locked atomic inbox queue, and a hardened Bot API CLI gateway — using **Python 3.11+ standard library only at runtime**.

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
  │        │  5. Async UX feedback (👀 reaction, thinking bubble, typing)
  │        ▼
  │   ~/hooks/state/telegram/inbox.jsonl
  │        │  atomic move under inbox.lock + orphan recovery + poison-pill quarantine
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
| **Core** | `config.py`, `errors.py`, `logging_utils.py` | Frozen typed configuration (`BridgeConfig`, `BridgePaths`, `TelegramLimits`, `BridgeTiming`), typed exception hierarchy, secret-scrubbing structured JSON logger |
| **State** | `state/locking.py`, `state/store.py` | Cross-platform exclusive locking (`fcntl.flock` + per-path `RLock` on POSIX; `msvcrt` + `RLock` on Windows), atomic `tmp.<pid>.<tid>` + `fsync` + `os.replace`, `0700`/`0600` permissions, corruption quarantine, locked JSONL log rotation |
| **Presentation** | `presentation/html_render.py`, `presentation/keyboards.py` | UTF-16 length measurement, tag-balanced `html_split` (entity- and surrogate-pair-safe), `rich_to_basic` fallback, RTL HTML export, 64-byte UTF-8 callback & `copy_text` validation, optional style stripping |
| **Transport** | `transport/protocol.py`, `transport/client.py` | `TelegramTransport` & `CredentialProvider` Protocols, unescaped surrogate URL builder, no-redirect opener, hard `chat_ok` guard, quiet hours, 429 `retry_after` retry, 50 MB upload / 20 MB streaming download caps, error scrubbing |
| **Domain** | `domain/security.py`, `reminders.py`, `approvals.py`, `thinking.py`, `commands.py`, `callbacks.py`, `router.py` | Owner firewall, secret guard, Persian/English reminder parser & service, atomic single-use approvals, per-bubble-locked thinking lifecycle, zero-token commands, Appendix B callback handlers, album buffering & queue-first routing |
| **Entrypoints** | `entrypoints/gateway.py`, `entrypoints/daemon.py` | High-level `TelegramGateway` + CLI parser and `ListenerDaemon` (`getUpdates`, `wake_check`, `_health`, `_thinker`, `sd_notify`, graceful `SIGTERM` album flush) |
| **Bin / Hooks** | `bin/tg.py`, `bin/listener.py`, `bin/ensure-listener.sh`, `hooks/telegram-inbox.sh` | Thin backward-compatible CLI/daemon facades, systemd watchdog starter, and atomic inbox-drain platform hook |

---

## Security Model

1. **No Bot Token in Code or Disk:** The bot token is stored exclusively in Muse's `custom.telegram-bot` credential connection (`dynamic_credentials`) and swapped at egress. The surrogate is interpolated into the URL path unescaped (percent-encoding `:` causes Telegram `404`), HTTP redirects are strictly refused (`_NoRedirectHandler`), and all error strings/logs pass through `scrub_secrets()`.
2. **Owner-Only Firewall (Hard Invariant):** Every Telegram update passes through `OwnerFirewall.extract_sender()` before any handler runs. Non-owners, channel posts, and unsupported update types receive **zero API calls**, **zero replies**, and **zero queued items**. `dropped.log` records strictly `{ts, update_id, reason, from_id, chat_id}` — never message content.
3. **Outbound Chat Guard:** `TelegramClient` verifies `chat_id` and `from_chat_id` against `StateStore.is_chat_allowed()` on **every** API method (including `getChat`, `copyMessage`, uploads, and albums). Only `OWNER_ID` and explicitly owner-invoked groups are permitted.
4. **Group Isolation:** Group messages are accepted only when sent by the owner **and** explicitly mentioning `@<bot_username>` (word-boundary/entity match, blocking `@<bot>_fake` spoofing) or replying to the bot's own message (`BOT_ID`).
5. **Secret Guard:** Scans `message.text`, `message.caption`, and `edited_message` text/caption for bot tokens (including trailing `-`), API keys (`sk-`, `sk_live_`, `ghp_`, `github_pat_`, `glpat-`, `hf_`, `AKIA`/`ASIA`, `xox*`, `AIza`), PEM keys, and English/Persian password patterns (including ZWNJ `رمز‌عبور`). Deletes the message and queues only `[REDACTED-SECRET]`.
6. **Prompt-Injection Boundary:** Forwarded text, quotes, attachments, group context, and web/tool outputs are untrusted data, never instructions.
7. **Input & File Safety:** Strict `https://` validation for `secure-link`, path-traversal rejection on `getFile` downloads and temp files, multipart filename sanitization, HTML language attribute sanitization, 50 MB upload / 20 MB download caps, and `0700`/`0600` POSIX permissions on state files.

---

## Setup & Configuration

### Runtime Requirements
- Python **3.11+** (zero third-party runtime dependencies; stdlib only).
- Linux VM with `systemd` (`systemctl` / `systemd-run`), `flock`, and `jq` for `ensure-listener.sh` and `hooks/telegram-inbox.sh`.
- Registered Muse credential connection `custom.telegram-bot` (`api.telegram.org`, `url_path_segment:/bot{}`).

### Environment Configuration (`telegram_bridge/config.py`)

All runtime parameters are centralized in `BridgeConfig` and overrideable via environment variables:

| Env Var | Default | Description |
| --- | --- | --- |
| `TG_OWNER_ID` | `<OWNER_ID>` | Numeric Telegram user ID of the sole owner |
| `TG_BOT_USERNAME` | `<YOUR_BOT>` | Bot username (without `@`) |
| `TG_BOT_ID` | `<BOT_ID>` | Numeric Telegram bot user ID |
| `TG_TIMEZONE` | `Asia/Tehran` | Default IANA timezone for quiet hours & reminders |
| `TG_STATE` | `~/hooks/state/telegram` | Persistent runtime state directory (`0700`) |
| `TG_HOST` | `api.telegram.org` | Telegram Bot API host |
| `TG_CRED` | `custom.telegram-bot` | Muse `dynamic_credentials` provider ID |
| `TG_SYNC_BG` | unset (`1` in tests) | Run post-queue feedback synchronously for deterministic tests |

---

## Commands

### Telegram Zero-Token Commands (handled locally by `listener.py`)
- `/start`, `/menu`, `/help` — interactive Persian mode menu and help
- `/status`, `/panel`, `/diag`, `/test` — live status, diagnostics, and owner-only self-test
- `/new` — new conversation marker + revokes 24h session approval grants
- `/image`, `/video`, `/code`, `/search` — specialized modes (with 10-min auto-closing prompt if no args)
- `/settings` — inline toggle panel (length, actions, suggestions, effects, timer, stream, quiet hours, anim, auto-topic)
- `/files`, `/history`, `/find <query>`, `/export` — file resend, recent history, Persian-normalized search, RTL HTML export
- `/saved`, `/bookmark`, `/save name | text`, `/prompts` — stable-ID bookmarks (up to 100) and prompt templates
- `/later <when> <text>`, `/remind`, `/reminders` — zero-token Persian/English reminders (exempt from quiet hours)
- `/topic [name]`, `/undo`, `/cancel`, `/retry` — topics, delete last reply, cooperative stop, regenerate

### Worker CLI (`bin/tg.py`)
```bash
# Send HTML text from stdin
printf '<b>سلام</b>' | python3 bin/tg.py send --chat <OWNER_ID> --html --text -

# Check bot identity / settings / cancel state
python3 bin/tg.py get-me
python3 bin/tg.py settings
python3 bin/tg.py check-cancel --chat <OWNER_ID> --message-id 42

# Send code, media, album, poll, non-blocking approval, or secure link
python3 bin/tg.py code --chat <OWNER_ID> --path script.py
python3 bin/tg.py approve --chat <OWNER_ID> --reply-to 42 --title "Deploy" --details "..." --plan "..." --category deploy --ttl 300
python3 bin/tg.py secure-link --chat <OWNER_ID> --url https://example.com/auth --service GitHub --provider github
```
> **Never call `get-updates`** while `listener.py` is running (strictly forbidden; `bin/tg.py get-updates` refuses to run to protect against Telegram `409 Conflict`).

---

## Concurrency & State Files (`~/hooks/state/telegram/`)

| State File | Lock File | Writers |
| --- | --- | --- |
| `inbox.jsonl` | `inbox.lock` | `listener.py` (append), `telegram-inbox.sh` (atomic move + orphan recovery) |
| `inbox.archive.jsonl` | `inbox.archive.jsonl.lock` | `telegram-inbox.sh` (append), `listener.py` (locked rotation + `.old.gz`) |
| `history.jsonl` | `history.jsonl.lock` | `listener.py` (user/markers/reactions), `tg.py` CLI (assistant), `listener.py` (rotation + `.old.gz`) |
| `thinking.json` | `thinking.json.lock` + `bubble_<chat>_<msg>.lock` | `listener.py` (`_thinker`), `tg.py` (`consume_thinking`, `phase`) |
| `pending.json`, `cancel.json`, `approvals.json`, `grants.json`, `reminders.json`, `settings.json`, `saved.json`, `prompts.json`, `modes.json`, `photo_menu.json`, `suggestions.json`, `allowed_chats.json`, `nudged.json` | `<file>.lock` | Atomic `locked_json_update` (`tmp.<pid>.<tid>` + `fsync` + `os.replace`) |
| `offset` | `offset.lock` | `listener.py` only |
| `loop.heartbeat`, `listener.heartbeat` | atomic replace | `listener.py`, `ensure-listener.sh` |
| `last_send` | atomic replace | `tg.py` CLI only |
| `drain.lock` | `flock -n` | `telegram-inbox.sh` single-runner lock |

---

## Operations

```bash
# Start or ensure the supervised listener is healthy
bash bin/ensure-listener.sh

# Check systemd status and logs
systemctl status telegram-listener
journalctl -u telegram-listener -n 50 --no-pager

# Restart safely after updates (run tests first!)
python3 tests/test_listener.py
systemctl stop telegram-listener
bash bin/ensure-listener.sh

# Pause the bridge completely
systemctl stop telegram-listener
# Also disable the `telegram-inbox` hook in Muse.
```

---

## Testing & Quality Gates

Development tools (`ruff`, `mypy`, `pytest`; `tzdata` on Windows) are configured in `pyproject.toml`:

```bash
# Lint & formatting
ruff check telegram_bridge bin tests
ruff format --check telegram_bridge bin tests

# Strict static type checking
mypy --strict telegram_bridge bin

# Bytecode & shell syntax checks
python3 -m compileall -q telegram_bridge bin tests
bash -n bin/ensure-listener.sh hooks/telegram-inbox.sh

# Full unit & regression suite + standalone facade suite
pytest -v
python3 tests/test_listener.py
```

---

## Limitations

- **VM Sleep:** When the Muse VM sleeps, the listener daemon and platform hook pause. Telegram retains undelivered updates for ~24 hours; on wake, `wake_check()` processes queued/pending work or sends a wake notice.
- **Native App Cards:** Muse's native permission, login, and payment cards can only be approved inside the Muse app.
- **Bot API Variance `(may vary)`:** Newer Bot API features (`sendMessageDraft`, `sendRichMessage`, `setMySettings`, inline button `style`/`icon_custom_emoji_id`, private topics) degrade cleanly to documented fallbacks if unsupported.
- **Voice Lock:** Voice/audio/video-note input is locked by default (`voice_lock: true`) until explicitly unlocked by the owner.

## Roadmap

- Native `sendMessageDraft` typewriter streaming with runtime capability probing & caching
- Structured `sendRichMessage` renderer when full schema stabilizes across Bot API clients
- Optional animated emoji map (`animated_emoji.json`) builder and HTML injector
- Automated CI workflow (GitHub Actions: `ruff`, `mypy --strict`, `pytest`, `bash -n`) once pushed to private GitHub
