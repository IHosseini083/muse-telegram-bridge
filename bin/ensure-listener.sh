#!/usr/bin/env bash
set -euo pipefail

UNIT="telegram-listener"
STATE="${TG_STATE:-$HOME/hooks/state/telegram}"
HB="$STATE/listener.heartbeat"
BIN="${TG_LISTENER_BIN:-$HOME/workspace/custom-connectors/custom.telegram-bot/bin/listener.py}"
PYTHON_BIN="${TG_PYTHON:-/usr/bin/python3}"

mkdir -p "$STATE"
chmod 700 "$STATE" 2>/dev/null || true

# Serialize concurrent ensure-listener invocations across cron/hooks.
exec 9>"$STATE/ensure-listener.lock"
chmod 600 "$STATE/ensure-listener.lock" 2>/dev/null || true
if command -v flock >/dev/null 2>&1; then
  flock -w 15 9 || { echo "lock busy" >&2; exit 1; }
fi

# Detect whether system bus or user bus is available.
SYSTEMCTL=(systemctl)
SYSTEMD_RUN=(systemd-run)
if ! systemctl status >/dev/null 2>&1 && systemctl --user status >/dev/null 2>&1; then
  SYSTEMCTL=(systemctl --user)
  SYSTEMD_RUN=(systemd-run --user)
fi

if "${SYSTEMCTL[@]}" is-active --quiet "$UNIT"; then
  now=$(date +%s)
  hb=$(cat "$HB" 2>/dev/null || echo 0)
  [[ "$hb" =~ ^[0-9]+$ ]] || hb=0
  # Aligned watchdog budget (see telegram_bridge/config.py:BridgeTiming):
  #   poll_timeout=50s < poll_http=65s < loop_hb_stale=90s;
  #   dedicated tg-watchdog pings sd_notify + listener.heartbeat every 10s
  #   (1/3 of systemd WatchdogSec=30s; <45s check avoids false restarts).
  if [ $((now - hb)) -lt 45 ]; then
    exit 0
  fi
  # Startup grace: do not kill a freshly started unit before its first heartbeat write.
  active_since_raw=$("${SYSTEMCTL[@]}" show -p ActiveEnterTimestamp --value "$UNIT" 2>/dev/null || echo "")
  if [ -n "$active_since_raw" ]; then
    active_since=$(date -d "$active_since_raw" +%s 2>/dev/null || echo 0)
    if [[ "$active_since" =~ ^[0-9]+$ ]] && [ "$active_since" -gt 0 ] && [ $((now - active_since)) -lt 15 ]; then
      exit 0
    fi
  fi
  "${SYSTEMCTL[@]}" stop "$UNIT" || true
fi
"${SYSTEMCTL[@]}" reset-failed "$UNIT" >/dev/null 2>&1 || true

# Pass runtime network/CA/credential-daemon environment variables BY NAME ONLY.
# Values stay strictly in memory and are never written to disk or logged.
envargs=(--setenv="HOME=$HOME")
for v in no_proxy NO_PROXY http_proxy HTTP_PROXY https_proxy HTTPS_PROXY all_proxy ALL_PROXY \
         SSL_CERT_FILE REQUESTS_CA_BUNDLE CURL_CA_BUNDLE AWS_CA_BUNDLE GIT_SSL_CAINFO \
         NODE_EXTRA_CA_CERTS JARVIS_AUTHD_SOCK JARVIS_DAEMON_EGRESS_APPROVAL_SOCK \
         JARVIS_EGRESS_APPROVAL_ADMIN_SOCK JARVIS_EGRESS_APPROVAL_EVENTS_SOCK \
         JARVIS_SENTINEL_HTTP_API_SOCKET HATCH_API_SOCKET \
         TG_CONFIG TG_STATE TG_OWNER_ID TG_BOT_ID TG_BOT_USERNAME TG_TIMEZONE TG_HOST TG_CRED TG_NO_STREAM TG_NO_RICH TG_NO_EPHEMERAL TG_NO_VOICE; do
  if [ -n "${!v:-}" ]; then
    envargs+=(--setenv="$v")
  fi
done

"${SYSTEMD_RUN[@]}" --quiet --unit="$UNIT" --collect \
  -p Restart=always -p RestartSec=1 -p RestartPreventExitStatus=78 \
  -p WatchdogSec=30 -p NotifyAccess=main \
  -p StartLimitIntervalSec=0 -p KillMode=control-group -p TimeoutStopSec=10 \
  -p MemoryMax=200M -p WorkingDirectory="$HOME" \
  "${envargs[@]}" "$PYTHON_BIN" -u "$BIN"
echo started
