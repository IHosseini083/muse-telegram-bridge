#!/usr/bin/env bash
set -euo pipefail

UNIT="telegram-listener"
STATE="${TG_STATE:-$HOME/hooks/state/telegram}"
BIN="${TG_LISTENER_BIN:-$HOME/workspace/custom-connectors/custom.telegram-bot/bin/listener.py}"
PYTHON_BIN="${TG_PYTHON:-/usr/bin/python3}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

mkdir -p "$STATE"
chmod 700 "$STATE" 2>/dev/null || true

# Serialize concurrent ensure-listener invocations across cron/hooks.
exec 9>"$STATE/ensure-listener.lock"
chmod 600 "$STATE/ensure-listener.lock" 2>/dev/null || true
if command -v flock >/dev/null 2>&1; then
  flock -w 15 9 || { echo "lock busy" >&2; exit 1; }
fi

# Detect whether system bus or user bus is available.
BUS="system"
SYSTEMCTL=(systemctl)
if ! systemctl status >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  BUS="user"
  SYSTEMCTL=(systemctl --user)
fi

# Startup grace timestamp for freshly started units (unit properties keep RestartPreventExitStatus=78).
active_since_ts=0
if "${SYSTEMCTL[@]}" is-active --quiet "$UNIT"; then
  active_since_raw=$("${SYSTEMCTL[@]}" show -p ActiveEnterTimestamp --value "$UNIT" 2>/dev/null || echo "")
  if [ -n "$active_since_raw" ]; then
    parsed_ts=$(date -d "$active_since_raw" +%s 2>/dev/null || echo 0)
    if [[ "$parsed_ts" =~ ^[0-9]+$ ]]; then
      active_since_ts="$parsed_ts"
    fi
  fi
fi

# Delegate stale-proxy / 407 detection, 0600 tmpfs EnvironmentFile handoff, and
# bounded recreate backoff to Python so secrets never enter argv, logs, or disk.
export PYTHONPATH="$REPO_ROOT${PYTHONPATH:+:$PYTHONPATH}"
exec "$PYTHON_BIN" -m telegram_bridge.entrypoints.ensure_listener \
  --unit "$UNIT" \
  --state "$STATE" \
  --listener-bin "$BIN" \
  --python-bin "$PYTHON_BIN" \
  --bus "$BUS" \
  --active-since-ts "$active_since_ts" \
  "$@"
