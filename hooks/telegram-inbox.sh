#!/usr/bin/env bash
# Platform hook: waits for pending inbox work, delegates draining to the single
# Python StateStore implementation (`tg.py drain-inbox`), and wakes a Muse worker.
# Single-runner discipline via drain.lock; shares inbox.lock with listener.py.
set -euo pipefail

# shellcheck disable=SC1090
source "${HATCH_HOOK_RUNTIME:?HATCH_HOOK_RUNTIME not set}"

STATE="${TG_STATE:-$HOME/hooks/state/telegram}"
BIN="${TG_BIN_DIR:-$HOME/workspace/custom-connectors/custom.telegram-bot/bin}"
PYTHON_BIN="${TG_PYTHON:-python3}"
INBOX="$STATE/inbox.jsonl"
OVERFLOW="$STATE/inbox.overflow.jsonl"

mkdir -p "$STATE"
chmod 700 "$STATE" 2>/dev/null || true

exec 9>"$STATE/drain.lock"
flock -n 9 || silent "previous run still active"

has_pending_inbox() {
  [ -s "$INBOX" ] || [ -s "$OVERFLOW" ] || compgen -G "$STATE/inbox.processing.*" >/dev/null
}

if [ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]; then
  bash "$BIN/ensure-listener.sh" >/dev/null 2>&1 || log "listener_start_failed" '{}'
  end=$((SECONDS + 38))   # 7 s safety margin inside the 45 s hook timeout
  last=$SECONDS
  while ! has_pending_inbox && [ "$SECONDS" -lt "$end" ]; do
    sleep 0.2
    if [ $((SECONDS - last)) -ge 3 ]; then
      last=$SECONDS
      bash "$BIN/ensure-listener.sh" >/dev/null 2>&1 || true
    fi
  done
fi

has_pending_inbox || silent "no new messages"

# Single drain implementation lives in Python (FIFO overflow promotion, batch-ack
# manifest, FIFO orphan recovery, per-line corruption quarantine, idempotency dedupe).
# Pass --drain-lock-held because this process already holds drain.lock on FD 9.
drained_json="$(TG_STATE="$STATE" "$PYTHON_BIN" "$BIN/tg.py" drain-inbox --drain-lock-held --touch-muse-heartbeat 2>/dev/null)" || silent "drain failed"
[ -f "$STATE/inbox.archive.jsonl" ] && chmod 600 "$STATE/inbox.archive.jsonl" 2>/dev/null || true

status="$(printf '%s' "$drained_json" | jq -r '.status // "error"' 2>/dev/null || printf 'error')"
case "$status" in
  drained)
    msgs="$(printf '%s' "$drained_json" | jq -c '.messages // []' 2>/dev/null || printf '[]')"
    count="$(printf '%s' "$msgs" | jq -r 'length' 2>/dev/null || printf '0')"
    if [ "$count" -gt 0 ]; then
      wake "new telegram message from owner" "$(jq -nc --argjson m "$msgs" '{messages:$m}')"
    fi
    silent "no new messages"
    ;;
  corrupt)
    log "inbox_corrupt_quarantined" '{}'
    silent "quarantined malformed inbox batch"
    ;;
  already_draining)
    silent "previous run still active"
    ;;
  *)
    silent "no new messages"
    ;;
esac
