---
description: Repository engineering rules, security invariants, and verification gates for muse-telegram-bridge.
---

# AGENTS.md — Muse ↔ Telegram Bridge

This repository implements a **private, owner-only Telegram bridge for Muse** using Python 3.11+ standard library only at runtime. All agents developing, operating, or invoking tools in this repository MUST follow these rules without exception.

## Architecture & Module Boundaries

Dependencies point strictly inward (zero circular imports):

1. **Core:** `telegram_bridge/config.py`, `errors.py`, `logging_utils.py` (stdlib only)
2. **State:** `telegram_bridge/state/locking.py`, `store.py` (atomic locked JSON/JSONL I/O)
3. **Presentation:** `telegram_bridge/presentation/i18n.py`, `html_render.py`, `rich_render.py`, `keyboards.py`
4. **Transport:** `telegram_bridge/transport/protocol.py`, `client.py`
5. **Domain:** `telegram_bridge/domain/security.py`, `language.py`, `streaming.py`, `ephemeral.py`, `bot_settings.py`, `probe105.py`, `reminders.py`, `approvals.py`, `thinking.py`, `commands.py`, `callbacks.py`, `router.py`
6. **Entrypoints:** `telegram_bridge/entrypoints/gateway.py`, `daemon.py`
7. **Facades & Ops:** `bin/tg.py`, `bin/listener.py`, `bin/ensure-listener.sh`, `hooks/telegram-inbox.sh`

Keep `bin/tg.py` and `bin/listener.py` as thin backward-compatible facades. Put new logic in the matching `telegram_bridge/` layer and inject dependencies via `TelegramTransport` / `StateStore` rather than adding globals.

## Non-Negotiable Invariants

1. **Owner-Only Firewall:** Non-owner updates, channel posts, and unsupported update types MUST get **zero API calls**, **zero replies**, and **zero queued items**. `dropped.log` records IDs only (`ts`, `update_id`, `reason`, `from_id`, `chat_id`) — never message text or captions. Group messages are accepted only when sent by `OWNER_ID` and explicitly mentioning `@<bot_username>` (word-boundary/entity match) or replying to `BOT_ID`. `TelegramClient` enforces `chat_ok()` on **every** method with `chat_id` or `from_chat_id` (no `getChat` exemption).
2. **Single `getUpdates` Consumer:** `bin/listener.py` is the sole `getUpdates` consumer. Never run a second consumer or allow `bin/tg.py get-updates` (`409 Conflict`).
3. **Credential Hygiene:** Never store, echo, or commit the bot token. Interpolate the `dynamic_credentials` surrogate into the URL path **unescaped** (percent-encoding `:` causes Telegram `404`), keep HTTP redirects refused (`_NoRedirectHandler`), and scrub `/bot[^/\s]+/` and token patterns from all error strings and logs (`scrub_secrets`).
4. **Queue-First:** Append inbox items to `inbox.jsonl` under `inbox.lock` **before** sending reactions, thinking bubbles, or typing indicators so the hook wakes a worker in `< 0.3 s`.
5. **Per-Chat Keys:** Always key per-message state (`pending.json`, `thinking.json`, `cancel.json`) as `f"{chat_id}:{message_id}"` (`message_id` is only unique per chat).
6. **Atomic Locked State (No TOCTOU):** Never read a JSON state file outside a lock, mutate it, and overwrite it. Compute every mutation inside `StateStore.update_dict()` / `update_list()` using atomic `tmp.<pid>.<tid>` + `fsync` + `os.replace`. Rotate JSONL logs only while holding `<file>.lock`.
7. **Zero-Token Local Commands:** `/start`, `/menu`, `/help`, `/status`, `/panel`, `/diag`, `/test`, `/new`, `/settings`, `/language`, `/files`, `/history`, `/find`, `/saved`, `/bookmark`, `/save`, `/prompts`, `/undo`, `/export`, `/later`, `/remind`, `/reminders`, `/topic`, `/cancel`, photo quick-menu, and `👎` offers run locally without waking a worker.
8. **Clean Finish & Button Safety:** Leave no dangling thinking indicator, `⏹` button, or stale prompt keyboard after any flow (single-chunk, multi-chunk, file, media, album, cancel, or `/test`). Never use `ForceReply`. Every callback button — including malformed, stale, or cross-language buttons — must answer cleanly without raising.
9. **Localization Parity:** Put **all** user-facing strings in `telegram_bridge/presentation/i18n.py` (`FA_CATALOG` and `EN_CATALOG`). Wrap embedded LTR spans inside Persian RTL strings with `bidi_ltr()`. Keep `FA_CATALOG` and `EN_CATALOG` keys and `{placeholders}` 100% identical (enforced by tests).
10. **Stdlib-Only Runtime:** Do not add third-party runtime dependencies in `pyproject.toml` unless explicitly approved and justified in `README.md`.

## Mandatory Verification Before Committing or Restarting

Run all gates and confirm zero errors/failures before finishing any change:

```bash
python3 scripts/check_no_pii.py
ruff check telegram_bridge bin tests scripts
ruff format --check telegram_bridge bin tests scripts
mypy --strict telegram_bridge bin scripts
python3 -m compileall -q telegram_bridge bin tests scripts
bash -n bin/ensure-listener.sh hooks/telegram-inbox.sh .githooks/pre-commit
pytest -v
python3 tests/test_listener.py
```

Never claim untested behavior works. Keep commits atomic with Conventional Commit prefixes (`feat:`, `fix:`, `refactor:`, `test:`, `docs:`, `chore:`), and never commit runtime state, logs, `.env`, or secrets.

## Workspace Skills (Load On Demand)

- **Development & extending the bridge:** `.agents/skills/telegram-bridge-dev/SKILL.md`
- **Using `bin/tg.py` as a worker/operator:** `.agents/skills/telegram-bridge-usage/SKILL.md`
- **Deploying, restarting, & troubleshooting:** `.agents/skills/telegram-bridge-ops/SKILL.md`
