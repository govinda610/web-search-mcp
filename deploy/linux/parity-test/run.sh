#!/bin/bash
# Linux parity test from a Mac (or any Docker host): a fresh Ubuntu 24.04 set up only by deploy/linux/install.sh,
# then the platform checks (agent Chrome on a virtual display, Camoufox, the auth token) and the test suite.
#   deploy/linux/parity-test/run.sh [MIG_DIR]     MIG_DIR: optional folder with server.env and cookies.json
#   TESTS="unit_tests ocr_tests" deploy/linux/parity-test/run.sh   only these test groups
# Needs ~8 GB of Docker disk; `docker rmi wsm-linux-test` afterwards frees it.
set -eu
cd "$(dirname "$0")/../../.." || exit 1
ctx=$(mktemp -d)
rsync -a --exclude .env --exclude state --exclude .venv --exclude bench --exclude .git --exclude __pycache__ \
  --exclude PLAN.md --exclude 'deploy/searxng/settings.yml' --exclude downloads ./ "$ctx/repo/"
cp deploy/linux/parity-test/Dockerfile "$ctx/"
docker build -q -t wsm-linux-test "$ctx" >/dev/null
rm -rf "$ctx"
mig="${1:-$(mktemp -d)}"
docker run --rm --shm-size=1g -e TESTS="${TESTS:-}" -v "$mig:/mig:ro" \
  -v "$PWD/deploy/linux/parity-test/check.sh:/check.sh:ro" wsm-linux-test bash /check.sh
