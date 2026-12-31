#!/bin/bash
# Set up web-search-mcp on Debian/Ubuntu (x86_64 or arm64): system packages, the Python environment, the
# browsers (Playwright's Chromium for the agent Chrome, Camoufox), SearXNG in Docker, and systemd services.
# Run from the repo as the user the server will run as (it uses sudo for packages and services):
#   deploy/linux/install.sh [--no-docker] [--no-systemd] [--with-whisper]
# Safe to run again. Secrets (.env, state/, Chrome cookies) are never part of this: copy them over with scp,
# see deploy/linux/README.md.
set -eu
cd "$(dirname "$0")/../.." || exit 1
DIR=$(pwd)
DOCKER=1 SYSTEMD=1 WHISPER=0
for a in "$@"; do
  case "$a" in
    --no-docker) DOCKER=0 ;;
    --no-systemd) SYSTEMD=0 ;;
    --with-whisper) WHISPER=1 ;;
    *) echo "unknown option $a"; exit 2 ;;
  esac
done
SUDO=$([ "$(id -u)" = 0 ] && echo "" || echo sudo)
say() { printf '\n== %s\n' "$*"; }

say "system packages"
$SUDO apt-get update -qq
DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y -qq --no-install-recommends \
  ca-certificates curl git sqlite3 python3 \
  xvfb xauth x11vnc fonts-liberation fonts-noto-core fonts-noto-color-emoji \
  tesseract-ocr tesseract-ocr-eng tesseract-ocr-hin \
  aria2 ffmpeg nodejs npm tor >/dev/null
$SUDO systemctl enable --now tor 2>/dev/null || true   # Tor for sites the network blocks (SOCKS on 9050)

say "uv and the Python environment"
if ! command -v uv >/dev/null; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
uv sync -q

say "browsers: Playwright's Chromium (the agent Chrome; also on arm64) and Camoufox"
uv run playwright install --with-deps chromium
uv run playwright install-deps firefox          # Camoufox is Firefox: the same system libraries (GTK and so on)
uv run setup_cli.py stealth-browser

# Ubuntu 23.10+ lets only AppArmor-profiled programs create the user namespaces a browser sandbox needs
# (Google's Chrome package ships such a profile; Playwright's Chromium and Camoufox don't). Allow ours, so
# they keep their sandbox instead of running without one.
if [ "$(cat /proc/sys/kernel/apparmor_restrict_unprivileged_userns 2>/dev/null)" = 1 ] && [ -d /etc/apparmor.d ]; then
  say "AppArmor: let the browsers build their sandbox"
  {
    echo "abi <abi/4.0>,"
    echo "include <tunables/global>"
    echo "profile wsm-chromium $HOME/.cache/ms-playwright/chromium-*/chrome-linux*/chrome flags=(unconfined) { userns, }"
    echo "profile wsm-camoufox $HOME/.cache/camoufox/browsers/**/camoufox-bin flags=(unconfined) { userns, }"
  } | $SUDO tee /etc/apparmor.d/web-search-mcp-browsers >/dev/null
  $SUDO apparmor_parser -r /etc/apparmor.d/web-search-mcp-browsers
fi

if [ "$WHISPER" = 1 ] && ! command -v whisper-cli >/dev/null; then
  say "whisper.cpp (transcripts of videos without captions)"
  DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y -qq cmake build-essential >/dev/null
  rm -rf /tmp/whisper.cpp && git clone -q --depth 1 https://github.com/ggml-org/whisper.cpp /tmp/whisper.cpp
  (cd /tmp/whisper.cpp && cmake -B build -DCMAKE_BUILD_TYPE=Release >/dev/null && cmake --build build -j --config Release >/dev/null)
  $SUDO install -m 755 /tmp/whisper.cpp/build/bin/whisper-cli /usr/local/bin/whisper-cli
fi

if [ ! -f deploy/searxng/settings.yml ]; then
  sed "s/GENERATE_ME_openssl_rand_hex_16/$(openssl rand -hex 24 2>/dev/null || date +%s%N)/" deploy/searxng/settings.yml.example \
    > deploy/searxng/settings.yml
fi
if [ "$DOCKER" = 1 ]; then
  say "SearXNG (Docker)"
  if ! command -v docker >/dev/null; then
    DEBIAN_FRONTEND=noninteractive $SUDO apt-get install -y -qq docker.io docker-compose-v2 >/dev/null
    $SUDO usermod -aG docker "$(id -un)" || true
  fi
  (cd deploy && $SUDO docker compose up -d searxng)
fi

[ -f .env ] || { cp .env.example .env; chmod 600 .env; echo "created .env from .env.example: copy your own over it"; }
mkdir -p state ~/.local/state/web-search-mcp

if [ "$SYSTEMD" = 1 ]; then
  say "systemd services"
  for unit in deploy/linux/*.service deploy/linux/*.timer; do
    sed -e "s#__USER__#$(id -un)#g" -e "s#__DIR__#$DIR#g" -e "s#__HOME__#$HOME#g" "$unit" \
      | $SUDO tee "/etc/systemd/system/$(basename "$unit")" >/dev/null
  done
  # the daily update (and deploy/restart.sh) may restart the server without a password, and nothing else
  echo "$(id -un) ALL=(root) NOPASSWD: /usr/bin/systemctl restart web-search-mcp" \
    | $SUDO tee /etc/sudoers.d/web-search-mcp >/dev/null && $SUDO chmod 440 /etc/sudoers.d/web-search-mcp
  $SUDO systemctl daemon-reload
  $SUDO systemctl enable --now wsm-xvfb wsm-chrome web-search-mcp web-search-update.timer
  echo "running: $(systemctl is-active wsm-xvfb wsm-chrome web-search-mcp | tr '\n' ' ')"
  echo "VNC (to log in to sites): sudo systemctl start wsm-vnc, then an SSH tunnel, see deploy/linux/README.md"
fi
say "done"
