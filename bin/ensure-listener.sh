#!/usr/bin/env bash
# ensure-listener.sh — supervisor for the Telegram bridge listener.
#
# Why not systemd: the egress proxy credential is bound to the agent
# process tree. A listener started by systemd (even with a fresh
# tmpfs env-file copy of the credential) gets 407 Proxy Authentication
# Required within minutes, while a listener spawned as a child of the
# agent/hook environment connects immediately and stays connected
# (verified live 2026-12-28: foreground child handled /help x3 and
# profile_synced ok; systemd child 407 on every profile sync).
#
# So the hook (telegram-inbox, poll 5s, agent environment) is the
# supervisor: every run calls this script; it keeps exactly one
# listener alive as a detached child inheriting the caller's
# environment, restarts it when the heartbeat goes stale, and consumes
# the updater's restart-request marker with grace + throttle.
#
# Discovery scope: TG_LISTENER_MATCH (default: "python3 -u .*listener.py")
# is the pgrep -f pattern used by both the adopt scan and the stray-kill
# scan. Callers (such as automated tests running on a live host) can set
# TG_LISTENER_MATCH to their own listener path so discovery never sees,
# adopts, or kills an unrelated listener. Production default is unchanged.
set -euo pipefail

FORCE_RESTART=0
if [ "$#" -gt 1 ]; then
  echo "usage: ensure-listener.sh [--restart]" >&2
  exit 2
elif [ "$#" -eq 1 ]; then
  case "$1" in
    --restart) FORCE_RESTART=1 ;;
    *) echo "usage: ensure-listener.sh [--restart]" >&2; exit 2 ;;
  esac
fi

STATE="${TG_STATE:-$HOME/hooks/state/telegram}"
HB="$STATE/listener.heartbeat"
MARKER="$STATE/restart-request.json"
ATTEMPT_STAMP="$STATE/.restart-attempt"
PIDFILE="$STATE/listener.pid"
BIN="${TG_LISTENER_BIN:-$HOME/workspace/custom-connectors/custom.telegram-bot/bin/listener.py}"
PYTHON_BIN="${TG_PYTHON:-/usr/bin/python3}"
LISTENER_MATCH="${TG_LISTENER_MATCH:-python3 -u .*listener.py}"
GRACE_S="${TG_RESTART_GRACE_S:-5}"
THROTTLE_S="${TG_RESTART_THROTTLE_S:-60}"
VERIFY_S="${TG_RESTART_VERIFY_S:-25}"
[[ "$GRACE_S" =~ ^[0-9]+$ ]] || GRACE_S=5
[[ "$THROTTLE_S" =~ ^[0-9]+$ ]] || THROTTLE_S=60
[[ "$VERIFY_S" =~ ^[0-9]+$ ]] || VERIFY_S=25

mkdir -p "$STATE"
chmod 700 "$STATE" 2>/dev/null || true

# Serialize concurrent ensure invocations (hook poll + cron probe).
exec 9>"$STATE/ensure-listener.lock"
chmod 600 "$STATE/ensure-listener.lock" 2>/dev/null || true
if command -v flock >/dev/null 2>&1; then
  flock -w 15 9 || { echo "lock busy" >&2; exit 1; }
fi

listener_pid() {
  local pid=""
  [ -f "$PIDFILE" ] && pid=$(cat "$PIDFILE" 2>/dev/null || echo "")
  [[ "$pid" =~ ^[0-9]+$ ]] || { echo 0; return; }
  # Must be alive and actually our listener (guards pid reuse).
  if kill -0 "$pid" 2>/dev/null && grep -qa "listener.py" "/proc/$pid/cmdline" 2>/dev/null; then
    echo "$pid"
  else
    echo 0
  fi
}

heartbeat_age() {
  local hb now
  hb=$(cat "$HB" 2>/dev/null || echo 0)
  [[ "$hb" =~ ^[0-9]+$ ]] || hb=0
  now=$(date +%s)
  if [ "$hb" -gt 0 ]; then echo $((now - hb)); else echo 999999; fi
}

read_marker_ts() {
  local raw=""
  if command -v jq >/dev/null 2>&1; then
    raw=$(jq -r '.requested_at // empty' "$MARKER" 2>/dev/null || true)
  elif command -v "$PYTHON_BIN" >/dev/null 2>&1; then
    raw=$("$PYTHON_BIN" -c 'import json,sys; d=json.load(open(sys.argv[1])); print(int(float(d.get("requested_at",0))))' "$MARKER" 2>/dev/null || true)
  fi
  raw="${raw%%.*}"
  if [[ "$raw" =~ ^[0-9]+$ ]] && [ "$raw" -gt 0 ]; then
    echo "$raw"; return
  fi
  stat -c %Y "$MARKER" 2>/dev/null || echo 0
}

write_stamp() {
  local tmp="$ATTEMPT_STAMP.tmp.$$"
  umask 077
  printf '%s\n' "$1" >"$tmp"
  chmod 600 "$tmp" 2>/dev/null || true
  mv -f "$tmp" "$ATTEMPT_STAMP"
}

stop_listener() {
  local pid="$1"
  [ "$pid" -gt 0 ] || return 0
  kill -TERM "$pid" 2>/dev/null || true
  for _ in $(seq 1 20); do
    kill -0 "$pid" 2>/dev/null || break
    sleep 0.5
  done
  kill -KILL "$pid" 2>/dev/null || true
  rm -f "$PIDFILE"
}

start_listener() {
  # Detached child of the caller: inherits the agent/hook environment
  # (including the egress proxy credential) — the whole point.
  # Close the ensure lock fd in the child so it never holds the lock.
  ( exec 9>&-; setsid nohup "$PYTHON_BIN" -u "$BIN" >>"$STATE/listener-stdout.log" 2>&1 < /dev/null & echo $! >"$PIDFILE" )
  chmod 600 "$PIDFILE" "$STATE/listener-stdout.log" 2>/dev/null || true
}

DO_RESTART="$FORCE_RESTART"
now=$(date +%s)

if [ "$DO_RESTART" -eq 0 ] && [ -f "$MARKER" ] && [ ! -L "$MARKER" ]; then
  last_attempt=$(cat "$ATTEMPT_STAMP" 2>/dev/null || echo 0)
  [[ "$last_attempt" =~ ^[0-9]+$ ]] || last_attempt=0
  if [ "$last_attempt" -gt 0 ] && [ $((now - last_attempt)) -lt "$THROTTLE_S" ]; then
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

CUR_PID=$(listener_pid)

# Adopt a healthy listener we did not spawn (e.g. started manually):
# if pidfile is empty but heartbeat is fresh, adopt only a real python listener.
if [ "$CUR_PID" -eq 0 ] && [ "$(heartbeat_age)" -lt 45 ]; then
  for cand in $(pgrep -f "$LISTENER_MATCH" || true); do
    [ "$cand" = "$$" ] && continue
    [ "$cand" = "$PPID" ] && continue
    exe=$(readlink "/proc/$cand/exe" 2>/dev/null || echo "")
    case "$exe" in
      *python*)
        CUR_PID="$cand"
        printf '%s\n' "$CUR_PID" >"$PIDFILE"
        chmod 600 "$PIDFILE" 2>/dev/null || true
        break
        ;;
    esac
  done
fi

if [ "$DO_RESTART" -eq 0 ]; then
  if [ "$CUR_PID" -gt 0 ] && [ "$(heartbeat_age)" -lt 45 ]; then
    exit 0
  fi
  # Dead or stale heartbeat: (re)start.
  DO_RESTART=1
fi

write_stamp "$now"
stop_listener "$CUR_PID"
# Also stop any stray listener not in the pidfile (singleton discipline:
# a second getUpdates consumer causes 409 conflicts).
for stray in $(pgrep -f "$LISTENER_MATCH" || true); do
  # Only real python listeners, never a shell whose command line merely
  # mentions the pattern (and never ourselves or our parent).
  [ "$stray" = "$$" ] && continue
  [ "$stray" = "$PPID" ] && continue
  exe=$(readlink "/proc/$stray/exe" 2>/dev/null || echo "")
  case "$exe" in *python*) stop_listener "$stray" ;; esac
done
# A systemd unit from the old design must not revive a second listener.
systemctl stop telegram-listener >/dev/null 2>&1 || true

start_listener

deadline=$(( $(date +%s) + VERIFY_S ))
while true; do
  cur_now=$(date +%s)
  alive=$(listener_pid)
  if [ "$alive" -gt 0 ] && [ "$alive" -ne "$CUR_PID" ] && [ "$(heartbeat_age)" -lt 45 ]; then
    rm -f "$MARKER" "$ATTEMPT_STAMP"
    echo "restart verified pid=$alive"
    exit 0
  fi
  if [ "$cur_now" -ge "$deadline" ]; then
    write_stamp "$cur_now"
    echo "restart NOT verified" >&2
    exit 1
  fi
  sleep 1
done
