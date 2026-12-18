# Telegram Bot

- Private owner-only bridge to `@<YOUR_BOT>` (bot id `<BOT_ID>`), refactored to layered production standard. It serves only Telegram user `<OWNER_ID>` (configured locally in `config.local.json` or `TG_OWNER_ID`). Strangers get zero API calls and zero replies.
- The credential lives in the registered connection `custom.telegram-bot` (`api_key`, host `api.telegram.org`, `url_path_segment` placement). Never put the token in files, logs, or chat.

## Architecture

- `telegram_bridge/` implements the layered core (`config`, `errors`, `logging_utils`, `state`, `presentation`, `transport`, `domain`, `entrypoints`) using Python 3.11+ stdlib only at runtime.
- `bin/listener.py` (thin facade over `telegram_bridge.entrypoints.daemon`) runs as systemd unit `telegram-listener` and is the **sole `getUpdates` consumer**. Never run a second consumer.
- The listener enforces the hard owner firewall, scans text/captions/edits with the secret guard, answers zero-token commands locally, and appends work items to `~/hooks/state/telegram/inbox.jsonl` under `inbox.lock` before sending async feedback.
- Hook `telegram-inbox` (`hooks/telegram-inbox.sh`, 5 s poll, 0.2 s watch) drains the inbox atomically with orphan recovery and poison-pill quarantine, then wakes a Muse worker with the bridge prompt.
- Workers reply only through `bin/tg.py` (thin facade over `telegram_bridge.entrypoints.gateway` / `gateway_send` / `gateway_media` / `gateway_cli`), which enforces `chat_ok` on every `chat_id` / `from_chat_id` method (no `getChat` bypass) and refuses HTTP redirects.
- Zero-token commands are routed through `CommandRegistry` across `commands_status`, `commands_history`, `commands_settings`, `commands_reminders`, and `commands_modes`, including unified `/panel`, `/doctor`, `/heartbeat`, `/awake`, `/timezone`, and redacted `export-diag`.
- `HeartbeatService` tracks presence leases (2h full-rate window → `IDLE` backoff → `SLEEP_ALLOWED` at 90m night / 4h day, 12h hard inactivity cutoff on monotonic clock) with silent wake by default (`wake_notice: false`) and no auto-resume in dormancy/sensitive work. The scheduled probe (`hooks/heartbeat-probe.sh` using `--check-only` then `ensure-listener.sh` then `--drain` under shared `drain.lock` + `inbox.lock`, consumed by a scheduled Muse cron agent) ships **disabled by default** and is **NOT YET VERIFIED LIVE**.
- Session approval grants are capped at **2 hours** (`7200` s) and revocable via `/new` or `/panel`.

## Commands

- Send a message to the owner:

```bash
printf '<b>سلام</b>' | python3 ~/workspace/custom-connectors/custom.telegram-bot/bin/tg.py send --chat <OWNER_ID> --html --text -
```

- Check the bot identity:

```bash
python3 ~/workspace/custom-connectors/custom.telegram-bot/bin/tg.py get-me
```

- Restart the listener after code changes (run offline tests first):

```bash
python3 ~/workspace/custom-connectors/custom.telegram-bot/tests/test_listener.py
pytest -q
systemctl stop telegram-listener
bash ~/workspace/custom-connectors/custom.telegram-bot/bin/ensure-listener.sh
```

- Pause the bridge with `systemctl stop telegram-listener` and disable the `telegram-inbox` hook.

## Verified 2026-12-17

- `getMe` ok, `setMyCommands`, description, short description, and menu button set in Persian.
- Inline queries and private topics enabled through `setMySettings`, confirmed in `getMe`. `allows_users_to_create_topics` stays `false`.
- `sendRichMessage` accepted by Telegram; `tg.py --rich` currently uses the `rich_to_basic()` fallback renderer.
- Offline test suite (`tests/test_listener.py` + `pytest`, 104+ tests) passes with 0 failures, including the full stranger zero-call suite across all update types. Rich messages/drafts, ephemeral messages, and `setMySettings` sync are implemented (v1.1.0); HTML widgets remain deferred pending a live probe.
- `ruff check`, `ruff format --check`, `mypy --strict`, `compileall`, and `bash -n` pass with 0 errors.
- `kill -9` on the listener restarted through systemd within seconds with a fresh heartbeat.
- Welcome message delivered to the owner chat, so Start was already pressed.

## Limits

- When the Muse VM sleeps, the listener and hook stop. Telegram holds updates about 24 hours and the listener processes them on wake (silently by default unless `wake_notice` is enabled).
- The optional scheduled heartbeat probe (`hooks/heartbeat-probe.sh` / `bin/tg.py heartbeat-probe`) is disabled by default and **not yet verified live**.
- Voice input is locked by default (`voice_lock: true`). The owner can ask to unlock it.
- WhatsApp wake is not connected. Do not force it.
