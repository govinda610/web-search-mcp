#!/bin/bash
# Restart the shared server without cutting off work: waits until no agent run, download or tool call is
# in progress (it asks the server's /ui/api/busy), then restarts the service: the launchd job on a Mac,
# the systemd unit on Linux.
#   deploy/restart.sh            wait up to RESTART_WAIT_MINUTES (30), then give up without restarting
#   deploy/restart.sh --now      restart at once, whatever is running
# LABEL: the launchd label (Mac). UNIT: the systemd unit (Linux, default web-search-mcp; a user unit is
# used when one exists, else the system unit through sudo).
set -u
cd "$(dirname "$0")/.." || exit 1
LABEL="${LABEL:-com.govind.web-search-mcp}"
UNIT="${UNIT:-web-search-mcp}"
URL="${MCP_URL_BASE:-http://127.0.0.1:${MCP_PORT:-8765}}/ui/api/busy"
WAIT_MIN="${RESTART_WAIT_MINUTES:-30}"
TOKEN="${MCP_AUTH_TOKEN:-$(sed -n 's/^MCP_AUTH_TOKEN=//p' .env 2>/dev/null | tail -n 1 | tr -d "\"'")}"

busy() {  # prints what is running and succeeds while something is. No server answering = not busy;
  # an answer that can't be read counts as busy, so a broken check never cuts work off.
  local out
  if [ -n "$TOKEN" ]; then
    out=$(curl -s -m 5 -H "x-requested-with: web-search-ui" -H "Authorization: Bearer $TOKEN" "$URL") || return 1
  else
    out=$(curl -s -m 5 -H "x-requested-with: web-search-ui" "$URL") || return 1
  fi
  [ -n "$out" ] || return 1
  case "$out" in unauthorized*)  # the running server has another token: .env was changed (rotated) since it started
    echo "the running server rejects the MCP_AUTH_TOKEN in .env (changed since it started?), so it can't be asked"
    echo "whether it is busy. Check the search page, then: deploy/restart.sh --now"
    exit 3 ;;
  esac
  python3 - "$out" <<'PY'
import json, sys
try:
    d = json.loads(sys.argv[1])
except ValueError:
    print("busy: unreadable answer from the server")
    sys.exit(0)
if not d.get("busy"):
    sys.exit(1)
parts = [f"{len(d[k])} {k.replace('_', ' ')}" for k in ("agent_runs", "downloads", "tool_calls") if d.get(k)]
print("busy: " + ", ".join(parts))
PY
}

if [ "${1:-}" != "--now" ]; then
  deadline=$(( $(date +%s) + WAIT_MIN * 60 ))
  while busy; do
    if [ "$(date +%s)" -ge "$deadline" ]; then
      echo "still busy after $WAIT_MIN min; not restarting (deploy/restart.sh --now forces it)"
      exit 2
    fi
    sleep 15
  done
fi
if [ "$(uname)" = "Darwin" ]; then
  launchctl kickstart -k "gui/$(id -u)/$LABEL" && echo "restarted $LABEL"
elif systemctl --user cat "$UNIT" >/dev/null 2>&1; then
  systemctl --user restart "$UNIT" && echo "restarted $UNIT (user unit)"
else
  sudo systemctl restart "$UNIT" && echo "restarted $UNIT"
fi
