#!/bin/bash
# The full grid: every cell three times. Disc tasks first (they discriminate), then the hard set, then the base set.
# Resumable: a cell whose meta.json exists is skipped, so this can be restarted.
set -u
export WSM_TOKEN="${WSM_TOKEN:-$(security find-generic-password -s web-search-mcp-vps -w)}"
export ARMS_DIR="${ARMS_DIR:-$(cd "$(dirname "$0")/../.." && pwd)/state/eval-arms}"
export ARMS_MCP_URL="${ARMS_MCP_URL:-https://search.govindslife.duckdns.org/mcp}"
export ARMS_WORKERS=3
here=$(cd "$(dirname "$0")" && pwd)
spec="0:disc:3,1:disc:3,2:disc:3,0:hard:3,1:hard:3,2:hard:3,0:base:3,1:base:3,2:base:3"
mkdir -p "$ARMS_DIR/results"
for w in 0 1 2; do
  python3 "$here/run.py" "$w" "$spec" >> "$ARMS_DIR/results/worker$w.log" 2>&1 &
done
wait
echo "grid done"
