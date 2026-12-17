#!/usr/bin/env bash
set -euo pipefail
UNIT="telegram-listener"
STATE="$HOME/hooks/state/telegram"
HB="$STATE/listener.heartbeat"
BIN="$HOME/workspace/custom-connectors/custom.telegram-bot/bin/listener.py"
mkdir -p "$STATE"

if systemctl is-active --quiet "$UNIT"; then
  now=$(date +%s)
  hb=$(cat "$HB" 2>/dev/null || echo 0)
  if [ $((now - hb)) -lt 45 ]; then exit 0; fi
  systemctl stop "$UNIT" || true
fi
systemctl reset-failed "$UNIT" >/dev/null 2>&1 || true

envargs=(--setenv="HOME=$HOME")
for v in no_proxy NO_PROXY http_proxy HTTP_PROXY https_proxy HTTPS_PROXY all_proxy ALL_PROXY \
         SSL_CERT_FILE REQUESTS_CA_BUNDLE CURL_CA_BUNDLE AWS_CA_BUNDLE GIT_SSL_CAINFO \
         NODE_EXTRA_CA_CERTS JARVIS_AUTHD_SOCK JARVIS_DAEMON_EGRESS_APPROVAL_SOCK \
         JARVIS_EGRESS_APPROVAL_ADMIN_SOCK JARVIS_EGRESS_APPROVAL_EVENTS_SOCK \
         JARVIS_SENTINEL_HTTP_API_SOCKET HATCH_API_SOCKET; do
  [ -n "${!v:-}" ] && envargs+=(--setenv="$v")
done

date +%s > "$HB"
systemd-run --quiet --unit="$UNIT" --collect \
  -p Restart=always -p RestartSec=1 -p WatchdogSec=30 -p NotifyAccess=main \
  -p StartLimitIntervalSec=0 -p KillMode=control-group -p TimeoutStopSec=10 \
  -p MemoryMax=200M -p WorkingDirectory="$HOME" \
  "${envargs[@]}" /usr/bin/python3 -u "$BIN"
echo started
