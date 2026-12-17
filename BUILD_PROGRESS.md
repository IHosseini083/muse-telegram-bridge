# Telegram Bridge Build Progress (2026-12-17)

- Owner: `<OWNER_ID>` (set in local `config.local.json`) · Timezone: `<TIMEZONE>` · Language: `auto` (`fa`/`en`) · Voice lock: enabled
- Bot: `@<YOUR_BOT>` (id `<BOT_ID>`)
- [x] Phase 1a `getMe` verified; owner chat exists (welcome delivered, Start already pressed)
- [x] Phase 1b `tg.py` core (locked state, unescaped surrogate, no-redirect, `chat_ok` guard, `html_split`, `send`/`edit`/`react`/`history` + full CLI)
- [x] Phase 1c `listener.py` (firewall, queueing, pending, history, health, `wake_check`, thinking bubble, zero-token commands, reminders, secret guard, voice lock, inline, groups, callbacks)
- [x] Phase 1d `ensure-listener.sh` (systemd system/user bus, `HOME` fix, numeric heartbeat check) + `hooks/telegram-inbox.sh` (5 s poll, orphan recovery, poison-pill quarantine, locked archive) + worker prompt + `AGENTS.md` rules
- [~] Phase 1e live round-trip: outbound verified (welcome message delivered); inbound awaiting owner sending a message in Telegram
- [x] Phase 2 thinking bubble/stop/approvals/secure-link/secret+voice/media/quiet/settings (draft typewriter not implemented; bubble fallback used with per-bubble lock and clean-finish bubble cleanup)
- [x] Phase 3 inline (enabled via `setMySettings`), topics (enabled), profile commands/descriptions fa, `/menu /help /status /new /settings /files /history /find /saved /save /prompts /undo /export /later /reminders /panel /diag /test`, photo menu + 10-min text attach, mode prompt auto-close, locked log rotation
- [x] Phase 4 layered production refactor (`telegram_bridge/`), `mypy --strict` + `ruff` + `bash -n` clean, expanded `pytest` + `tests/test_listener.py` 0 failures, improved `MUSE_TELEGRAM_BRIDGE_PROMPT.md`, `README.md` / `CHANGELOG.md` / `CONNECTOR.md` done, git repo initialized & tagged `v1.0.0`
- [ ] WhatsApp wake: not connected, not forced (user decision)
- [ ] Stranger live test: needs a friend to message the bot (offline suite covers all update types)
