#!/bin/sh
# Daily refresh of the parts that go stale on their own: SearXNG's engine parser (its Docker image) and
# yt-dlp's site extractors. Run by launchd on a Mac, by a systemd timer on Linux (deploy/linux/); safe to run
# by hand. A changed yt-dlp restarts the server through deploy/restart.sh (LABEL / UNIT pick the service).
set -u
cd "$(dirname "$0")/.." || exit 1
[ -f .env ] && UPDATE_CAPABILITY="${UPDATE_CAPABILITY:-$(sed -n 's/^UPDATE_CAPABILITY=//p' .env | tail -n 1)}"
log() { echo "$(date '+%F %T') update: $*"; }

if docker info >/dev/null 2>&1; then
  (cd deploy && docker compose --env-file ../.env pull -q && docker compose --env-file ../.env up -d) \
    && log "docker images current" || log "docker update FAILED"
  docker image prune -f >/dev/null 2>&1
else
  log "docker not running, images skipped"
fi

version() { .venv/bin/python -c 'import yt_dlp.version as v; print(v.__version__)' 2>/dev/null; }
before=$(version)
if uv lock -q --upgrade-package yt-dlp && uv sync -q; then
  after=$(version)
  log "yt-dlp $before -> $after"
else
  log "yt-dlp upgrade FAILED"; after=$before
fi

if [ "$before" != "$after" ]; then
  # waits (up to 30 min) for agent runs, downloads and tool calls in progress to finish
  log "$(deploy/restart.sh 2>&1)"
fi

# Smoke-test every tool against the live sources (imports the code on disk, no server restart). A failed
# case becomes a health alert in the alerts queue (alerts(action="list")); the table is in
# state/capability-latest.json. Run by hand with: uv run capability.py [--fast]
if [ "${UPDATE_CAPABILITY:-1}" = 0 ]; then
  log "capability check skipped (UPDATE_CAPABILITY=0)"
elif out=$(uv run --quiet capability.py --fast --alert 2>&1); then
  log "$(printf '%s\n' "$out" | tail -n 1)"
else
  log "capability: FAILED. $(printf '%s\n' "$out" | tail -n 1)"
fi
