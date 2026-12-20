#!/usr/bin/env bash
# Platform hook: drains inbox.jsonl atomically and wakes a Muse worker.
# Single-runner discipline via drain.lock; shares inbox.lock with listener.py.
set -euo pipefail

# shellcheck disable=SC1090
source "${HATCH_HOOK_RUNTIME:?HATCH_HOOK_RUNTIME not set}"

STATE="${TG_STATE:-$HOME/hooks/state/telegram}"
BIN="${TG_BIN_DIR:-$HOME/workspace/custom-connectors/custom.telegram-bot/bin}"
INBOX="$STATE/inbox.jsonl"
ARCHIVE="$STATE/inbox.archive.jsonl"

mkdir -p "$STATE"
chmod 700 "$STATE" 2>/dev/null || true

exec 9>"$STATE/drain.lock"
flock -n 9 || silent "previous run still active"

# Safe orphan recovery: drain.lock guarantees no other hook instance is active,
# so any leftover inbox.processing.* came from a previously killed hook run.
shopt -s nullglob
orphans=("$STATE"/inbox.processing.*)
if [ ${#orphans[@]} -gt 0 ]; then
  (
    exec 8>"$STATE/inbox.lock"
    flock 8
    cat "${orphans[@]}" >> "$INBOX"
    rm -f "${orphans[@]}"
  )
fi
shopt -u nullglob

if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]; then
  bash "$BIN/ensure-listener.sh" >/dev/null 2>&1 || log "listener_start_failed" '{}'
  end=$((SECONDS + 38))   # 7 s safety margin inside the 45 s hook timeout
  last=$SECONDS
  while [ ! -s "$INBOX" ] && [ "$SECONDS" -lt "$end" ]; do
    sleep 0.2
    if [ $((SECONDS - last)) -ge 3 ]; then
      last=$SECONDS
      bash "$BIN/ensure-listener.sh" >/dev/null 2>&1 || true
    fi
  done
fi

[ -s "$INBOX" ] || silent "no new messages"

work="$STATE/inbox.processing.$$"
(
  exec 8>"$STATE/inbox.lock"
  flock 8
  if [ -s "$INBOX" ]; then
    mv "$INBOX" "$work"
  fi
)
[ -s "$work" ] || silent "no new messages"

# Guard against malformed JSONL poison pills so a truncated line never causes an infinite loop.
if ! msgs=$(jq -sc '.' "$work" 2>/dev/null); then
  corrupt="$STATE/inbox.corrupt.$(date +%s).$$"
  mv -f "$work" "$corrupt"
  log "inbox_corrupt_quarantined" "$(jq -nc --arg f "$(basename "$corrupt")" '{file:$f}')"
  silent "quarantined malformed inbox batch"
fi

# Lock inbox.archive.jsonl so appends never race with listener log rotation.
(
  exec 7>"$ARCHIVE.lock"
  flock 7
  cat "$work" >> "$ARCHIVE"
)
rm -f "$work"

tmp_mhb="$STATE/muse.heartbeat.tmp.$$"
date +%s > "$tmp_mhb"
chmod 600 "$tmp_mhb" 2>/dev/null || true
mv -f "$tmp_mhb" "$STATE/muse.heartbeat"

wake "new telegram message from owner" "$(jq -nc --argjson m "$msgs" '{messages:$m}')"
