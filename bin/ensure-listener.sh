#!/usr/bin/env bash
set -euo pipefail

FORCE_RESTART=0
if [ "$#" -gt 1 ]; then
  echo "usage: ensure-listener.sh [--restart]" >&2
  exit 2
elif [ "$#" -eq 1 ]; then
  case "$1" in
    --restart)
      FORCE_RESTART=1
      ;;
    *)
      echo "usage: ensure-listener.sh [--restart]" >&2
      exit 2
      ;;
  esac
fi

UNIT="telegram-listener"
STATE="${TG_STATE:-$HOME/hooks/state/telegram}"
HB="$STATE/listener.heartbeat"
MARKER="$STATE/restart-request.json"
ATTEMPT_STAMP="$STATE/.restart-attempt"
BIN="${TG_LISTENER_BIN:-$HOME/workspace/custom-connectors/custom.telegram-bot/bin/listener.py}"
PYTHON_BIN="${TG_PYTHON:-/usr/bin/python3}"
GRACE_S="${TG_RESTART_GRACE_S:-5}"
THROTTLE_S="${TG_RESTART_THROTTLE_S:-60}"
VERIFY_S="${TG_RESTART_VERIFY_S:-25}"
[[ "$GRACE_S" =~ ^[0-9]+$ ]] || GRACE_S=5
[[ "$THROTTLE_S" =~ ^[0-9]+$ ]] || THROTTLE_S=60
[[ "$VERIFY_S" =~ ^[0-9]+$ ]] || VERIFY_S=25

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

read_marker_ts() {
  local raw=""
  if command -v jq >/dev/null 2>&1; then
    raw=$(jq -r '.requested_at // empty' "$MARKER" 2>/dev/null || true)
  elif command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    raw=$("$PYTHON_BIN" -c 'import json,sys; d=json.load(open(sys.argv[1])); print(int(float(d.get("requested_at",0))))' "$MARKER" 2>/dev/null || true)
  fi
  raw="${raw%%.*}"
  if [[ "$raw" =~ ^[0-9]+$ ]] && [ "$raw" -gt 0 ]; then
    echo "$raw"
    return
  fi
  stat -c %Y "$MARKER" 2>/dev/null || echo 0
}

write_stamp() {
  local ts="$1"
  local tmp="$ATTEMPT_STAMP.tmp.$$"
  umask 077
  printf '%s\n' "$ts" >"$tmp"
  chmod 600 "$tmp" 2>/dev/null || true
  mv -f "$tmp" "$ATTEMPT_STAMP"
}

DO_RESTART="$FORCE_RESTART"
now=$(date +%s)

if [ "$DO_RESTART" -eq 0 ] && [ -f "$MARKER" ] && [ ! -L "$MARKER" ]; then
  last_attempt=$(cat "$ATTEMPT_STAMP" 2>/dev/null || echo 0)
  [[ "$last_attempt" =~ ^[0-9]+$ ]] || last_attempt=0
  if [ "$last_attempt" -gt 0 ] && [ $((now - last_attempt)) -lt "$THROTTLE_S" ]; then
    # Recent restart attempt already ran inside throttle window; avoid loop.
    DO_RESTART=0
  else
    req_ts=$(read_marker_ts)
    [[ "$req_ts" =~ ^[0-9]+$ ]] || req_ts=0
    if [ "$req_ts" -gt 0 ] && [ $((now - req_ts)) -ge "$GRACE_S" ]; then
      DO_RESTART=1
    elif [ "$req_ts" -eq 0 ]; then
      DO_RESTART=1
    fi
  fi
fi

OLD_PID=0
if [ "$DO_RESTART" -eq 1 ]; then
  old_raw=$("${SYSTEMCTL[@]}" show -p MainPID --value "$UNIT" 2>/dev/null || echo 0)
  [[ "$old_raw" =~ ^[0-9]+$ ]] && OLD_PID="$old_raw"
  write_stamp "$now"
  "${SYSTEMCTL[@]}" stop "$UNIT" || true
elif "${SYSTEMCTL[@]}" is-active --quiet "$UNIT"; then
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

if [ "$DO_RESTART" -eq 0 ]; then
  echo started
  exit 0
fi

# Verify forced/marker restart: NEW MainPID != OLD_PID, unit active, heartbeat < 45s.
deadline=$(( $(date +%s) + VERIFY_S ))
while true; do
  cur_now=$(date +%s)
  if "${SYSTEMCTL[@]}" is-active --quiet "$UNIT"; then
    new_pid=$("${SYSTEMCTL[@]}" show -p MainPID --value "$UNIT" 2>/dev/null || echo 0)
    [[ "$new_pid" =~ ^[0-9]+$ ]] || new_pid=0
    hb=$(cat "$HB" 2>/dev/null || echo 0)
    [[ "$hb" =~ ^[0-9]+$ ]] || hb=0
    if [ "$new_pid" -gt 0 ] && [ "$new_pid" -ne "$OLD_PID" ] && [ "$hb" -gt 0 ] && [ $((cur_now - hb)) -lt 45 ]; then
      rm -f "$MARKER" "$ATTEMPT_STAMP"
      echo "restart verified pid=$new_pid"
      exit 0
    fi
  fi
  if [ "$cur_now" -ge "$deadline" ]; then
    write_stamp "$cur_now"
    echo "restart NOT verified" >&2
    exit 1
  fi
  sleep 1
done
