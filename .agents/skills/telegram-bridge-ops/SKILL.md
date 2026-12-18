---
name: telegram-bridge-ops
description: >-
  Use this skill when deploying updates, starting/stopping/restarting the
  telegram-listener systemd service, syncing localized Telegram bot commands
  and descriptions, inspecting health/logs, or troubleshooting bridge errors.
---

# Telegram Bridge Operations & Troubleshooting Runbook

Use this runbook to operate the bridge on the Muse Linux VM (`~/workspace/custom-connectors/custom.telegram-bot/` and state in `~/hooks/state/telegram/`).

## 1. Pre-Deploy Verification (Mandatory Before Any Restart)

Run offline checks first — never restart the daemon onto broken code:

```bash
cd ~/workspace/custom-connectors/custom.telegram-bot
ruff check telegram_bridge bin tests
mypy --strict telegram_bridge bin
python3 -m compileall -q telegram_bridge bin tests
bash -n bin/ensure-listener.sh hooks/telegram-inbox.sh hooks/heartbeat-probe.sh .githooks/pre-commit
pytest -v
python3 tests/test_listener.py
```

## 2. Safe Restart Procedure

If modifying the bridge from a Telegram request, **send the confirmation reply to the owner BEFORE restarting** the listener.

```bash
systemctl stop telegram-listener
bash ~/workspace/custom-connectors/custom.telegram-bot/bin/ensure-listener.sh
```

Verify single-consumer health immediately:

```bash
systemctl is-active telegram-listener
pgrep -af "bin/listener.py"   # MUST show exactly 1 process
cat ~/hooks/state/telegram/listener.heartbeat
cat ~/hooks/state/telegram/loop.heartbeat
```

If using user-bus systemd, substitute `systemctl --user`. `bin/ensure-listener.sh` auto-detects system vs. user bus, passes `HOME` and runtime credential-daemon env vars by name only, and starts the unit with `WatchdogSec=30` and `Restart=always`.

## 3. Sync & Verify Telegram-Native Profile Localization

After adding/changing commands or descriptions, update and verify all `language_code` variants (`fa`, `en`, default):

```bash
TG="python3 ~/workspace/custom-connectors/custom.telegram-bot/bin/tg.py"
$TG set-profile
$TG get-commands --lang fa
$TG get-commands --lang en
$TG get-commands
```

Verify `"ok": true` on every response and inspect the returned command lists.

## 4. Pause, Resume, and Rollback

- **Pause completely:** run `systemctl stop telegram-listener` AND disable the `telegram-inbox` platform hook in Muse.
- **Resume:** re-enable the `telegram-inbox` hook and run `bash bin/ensure-listener.sh`.
- **Rollback on failure:** restore backed-up files (or `git checkout <good-ref>`), re-run `tests/test_listener.py`, then restart via `ensure-listener.sh`.

## 5. Troubleshooting Quick Table

| Symptom / Error | Likely Cause | Action |
| --- | --- | --- |
| `409 Conflict` | Second `getUpdates` consumer or active webhook | Verify `pgrep -af listener.py` has 1 process; run `tg.py delete-webhook` |
| `404` on every Bot API call | Credential surrogate `:` was URL-encoded | Check `_build_url()` in `telegram_bridge/transport/client.py` interpolates surrogate unescaped |
| `401 Unauthorized` | Bot token revoked in BotFather | Reconnect `custom.telegram-bot` via Muse secure credential flow (`reconnect: true`) |
| `"chat not found"` | Owner hasn't pressed Start in Telegram | Ask owner to open `@<YOUR_BOT>` and tap **Start** once |
| Bot silent after idle | Check `/heartbeat` report first; then distinguish fault in `/diag` (`vm_sleep` vs `listener_crash` vs `telegram_outage` vs `hook_stall`) | 1. Run `/heartbeat` (check `DORMANT_MANUAL_WAKE`, `SLEEP_ALLOWED`, kill switch, or lease); 2. Run `/diag` & `/doctor`; 3. If `vm_sleep`: open Muse app or wake via WhatsApp; if `listener_crash`: `bash bin/ensure-listener.sh` & inspect `journalctl -u telegram-listener -n 50`; if `telegram_outage`: inspect `401`/`409`/`429` error class; if `hook_stall`: check `drain.lock` / `inbox.jsonl` |
| `inbox.corrupt.*` file appears | Truncated/malformed line quarantined by `telegram-inbox.sh` | Inspect quarantined file safely, recover valid JSON lines if needed, remove file |
| Stranger activity check | Verify owner-only firewall | Inspect `~/hooks/state/telegram/dropped.log` (must contain IDs only, never text) |

## 6. Live Health Checks

1. Run `/diag` in Telegram (checks uptime, PID, heartbeats, queue depth, dropped strangers, last error).
2. Run `/test` in Telegram (verifies `getMe`, send, edit, reaction, typing, HTML fallback, `html_split`, heartbeat, and deletes all temp messages).
3. Inspect daemon stderr logs: `journalctl -u telegram-listener -n 50 --no-pager` (structured JSON with secrets scrubbed).
