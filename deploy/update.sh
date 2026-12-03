#!/bin/sh
# Daily refresh of the parts that go stale on their own: SearXNG's engine parsers and Crawl4AI
# (Docker images), and yt-dlp's site extractors. Run by launchd (see README); safe to run by hand.
# MCP_LABEL: the launchd label to restart when yt-dlp changed (default com.web-search-mcp).
set -u
cd "$(dirname "$0")/.." || exit 1
LABEL="${MCP_LABEL:-com.web-search-mcp}"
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
  if pgrep -q aria2c || pgrep -q ffmpeg; then
    log "a download is running; restart the server later: launchctl kickstart -k gui/$(id -u)/$LABEL"
  else
    launchctl kickstart -k "gui/$(id -u)/$LABEL" && log "restarted $LABEL"
  fi
fi

# Smoke-test every tool against the live sources (imports the code on disk, no server restart). A failed
# case becomes a health alert in the alerts queue (alerts(action="list")); the table is in
# state/capability-latest.json. Run by hand with: uv run capability.py [--fast]
if out=$(uv run --quiet capability.py --fast --alert 2>&1); then
  log "$(printf '%s\n' "$out" | tail -n 1)"
else
  log "capability: FAILED. $(printf '%s\n' "$out" | tail -n 1)"
fi
