#!/usr/bin/env bash
# Optional, DISABLED-BY-DEFAULT scheduled heartbeat probe for Muse.
# Checks heartbeat policy & inbox depth without sending any Telegram message.
set -euo pipefail

BIN="${TG_BIN_DIR:-$HOME/workspace/custom-connectors/custom.telegram-bot/bin}"
PYTHON_BIN="${TG_PYTHON:-python3}"

result="$("$PYTHON_BIN" "$BIN/tg.py" heartbeat-probe 2>/dev/null || printf '{"ok":false,"action":"error"}')"

# End silently unless owner items are queued and policy permits processing.
if ! printf '%s' "$result" | grep -q '"action":[[:space:]]*"process_inbox"'; then
  exit 0
fi

bash "$BIN/ensure-listener.sh" >/dev/null 2>&1 || true
printf '%s\n' "$result"
