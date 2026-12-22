#!/usr/bin/env bash
# Optional, DISABLED-BY-DEFAULT scheduled heartbeat probe for Muse (NOT YET VERIFIED LIVE).
#
# End-to-end contract for a scheduled Muse cron job (exact 15m cadence):
# 1. Policy precheck (`heartbeat-probe --check-only`): exits 0 silently without starting the
#    listener or making any Telegram API call if disabled, sleeping/dormant, backoff, or capped.
# 2. Ensure `listener.py` is running (`ensure-listener.sh`) and let it settle (${TG_PROBE_SETTLE_S:-4}s)
#    so Telegram pending updates land in `inbox.jsonl`.
# 3. Atomic drain under shared `drain.lock` + `inbox.lock` (`heartbeat-probe --drain`):
#    - Counts every executed probe against `probe_counts_by_day` (interval-derived daily cap, overridable via `max_wakes_per_day`, even if empty).
#    - Moves `inbox.jsonl` -> `inbox.archive.jsonl` (promoting `inbox.overflow.jsonl` if present).
#    - Coordinates with `hooks/telegram-inbox.sh` via `drain.lock` (`already_draining` -> exits 0).
# 4. Outputs JSON (including `"messages"`) to stdout ONLY when `"action": "process_inbox"`,
#    so the scheduled Muse cron agent processes the drained owner messages exactly once; otherwise
#    exits 0 with empty stdout (silent empty probe).
set -euo pipefail

BIN="${TG_BIN_DIR:-$HOME/workspace/custom-connectors/custom.telegram-bot/bin}"
PYTHON_BIN="${TG_PYTHON:-python3}"
SETTLE_S="${TG_PROBE_SETTLE_S:-4}"

check="$("$PYTHON_BIN" "$BIN/tg.py" heartbeat-probe --check-only 2>/dev/null || printf '{"ok":false,"allowed":false}')"
if ! printf '%s' "$check" | grep -Eq '"allowed":[[:space:]]*true'; then
  exit 0
fi

bash "$BIN/ensure-listener.sh" >/dev/null 2>&1 || true
if [ "${SETTLE_S:-0}" -gt 0 ] 2>/dev/null; then
  sleep "$SETTLE_S"
fi

result="$("$PYTHON_BIN" "$BIN/tg.py" heartbeat-probe --drain 2>/dev/null || printf '{"ok":false,"action":"error"}')"

# Only wake/instruct the cron worker when items were actually drained for this probe.
if ! printf '%s' "$result" | grep -Eq '"action":[[:space:]]*"process_inbox"'; then
  exit 0
fi

printf '%s\n' "$result"
