#!/bin/bash
# evals/arms/go.sh REP:SET [REP:SET ...]  e.g. 0:base, or 1:base 0:hard. Two workers; resumes where it stopped.
set -e
: "${WSM_TOKEN:?set WSM_TOKEN to the server's MCP_AUTH_TOKEN}"
here=$(cd "$(dirname "$0")" && pwd)
out="${ARMS_DIR:-$here/../../state/eval-arms}/results"
mkdir -p "$out"
python3 "$here/run.py" 0 "$@" > "$out/worker0.log" 2>&1 &
python3 "$here/run.py" 1 "$@" > "$out/worker1.log" 2>&1 &
wait
