# Telegram Bot

- Private owner-only bridge to @<YOUR_BOT> (bot id <BOT_ID>), built 2026-12-17. It serves only Telegram user <OWNER_ID>. Strangers get zero API calls and zero replies.
- The credential lives in the registered connection custom.telegram-bot (api_key, host api.telegram.org, url_path_segment placement). Never put the token in files, logs, or chat.

## Architecture

- `bin/listener.py` runs as systemd unit telegram-listener and is the sole getUpdates consumer. Never run a second consumer.
- The listener enforces the owner firewall, answers zero-token commands, and appends work items to ~/hooks/state/telegram/inbox.jsonl.
- Hook telegram-inbox (5s poll) drains the inbox and wakes a Muse worker with the bridge prompt.
- Workers reply only through bin/tg.py, which refuses any chat other than the owner or an owner-invoked group.

## Commands

- Send a message to the owner.

```bash
printf '<b>سلام</b>' | python3 ~/workspace/custom-connectors/custom.telegram-bot/bin/tg.py send --chat <OWNER_ID> --html --text -
```

- Check the bot identity.

```bash
python3 ~/workspace/custom-connectors/custom.telegram-bot/bin/tg.py get-me
```

- Restart the listener after code changes. Run the offline tests first.

```bash
python3 ~/workspace/custom-connectors/custom.telegram-bot/tests/test_listener.py
systemctl stop telegram-listener
bash ~/workspace/custom-connectors/custom.telegram-bot/bin/ensure-listener.sh
```

- Pause the bridge with `systemctl stop telegram-listener` and disable the telegram-inbox hook.

## Verified 2026-12-17

- getMe ok, setMyCommands, description, short description, and menu button set in Persian.
- Inline queries and private topics enabled through setMySettings, confirmed in getMe. allows_users_to_create_topics stays false.
- sendRichMessage accepted by Telegram. tg.py --rich still uses the basic fallback renderer.
- Offline tests pass with 0 failures, including the stranger zero-call suite.
- kill -9 on the listener restarted through systemd within seconds with a fresh heartbeat.
- Welcome message delivered to the owner chat, so Start was already pressed.

## Limits

- When the Muse VM sleeps, the listener and hook stop. Telegram holds updates about 24 hours and the listener processes them on wake.
- Voice input is locked by default. The owner can ask to unlock it.
- WhatsApp wake is not connected. Do not force it.
