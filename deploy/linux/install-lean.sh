#!/bin/bash
# Lean install for a small server (1-2 GB RAM) that already runs other things: no browsers, no local SearXNG,
# a dedicated unprivileged user, a sandboxed systemd service on 127.0.0.1. Run as a sudo-capable user:
#   install-lean.sh [--user websearch] [--dir /srv/web-search-mcp] [--port 8765] [--ref master]
#                   [--searxng-tunnel USER@HOST [--tunnel-port 8888]]
# It can run from anywhere (it clones the repo into DIR/app). Safe to run again: it updates the code and units.
# DIR is readable only by the service user, so every look inside it runs as that user.
# Secrets are not part of it: put DIR/app/.env in place yourself (deploy/linux/README.md, "Small servers").
set -eu
SVC=websearch DIR=/srv/web-search-mcp PORT=8765 REF=master TUNNEL="" TPORT=8888
MEMHIGH=${MEMHIGH:-600M} MEMMAX=${MEMMAX:-900M}
REPO=${REPO:-https://github.com/govinda610/web-search-mcp}
while [ $# -gt 0 ]; do
  case "$1" in
    --user) SVC=$2; shift ;; --dir) DIR=$2; shift ;; --port) PORT=$2; shift ;; --ref) REF=$2; shift ;;
    --searxng-tunnel) TUNNEL=$2; shift ;; --tunnel-port) TPORT=$2; shift ;;
    *) echo "unknown option $1"; exit 2 ;;
  esac
  shift
done
say() { printf '\n== %s\n' "$*"; }
as() { sudo -u "$SVC" -H env HOME="$DIR" PATH="$DIR/.local/bin:/usr/local/bin:/usr/bin:/bin" "$@"; }

say "packages (git, sqlite, Tesseract OCR)"
sudo apt-get update -qq
DEBIAN_FRONTEND=noninteractive sudo apt-get install -y -qq --no-install-recommends \
  ca-certificates curl git sqlite3 openssh-client tesseract-ocr tesseract-ocr-eng tesseract-ocr-hin >/dev/null

say "user $SVC (no sudo, no login shell), home $DIR"
id "$SVC" >/dev/null 2>&1 || sudo useradd --system --create-home --home-dir "$DIR" --shell /usr/sbin/nologin "$SVC"
sudo chmod 750 "$DIR"

say "code ($REF)"
if ! as test -d "$DIR/app/.git"; then as git clone -q "$REPO" "$DIR/app"; fi
as git -C "$DIR/app" checkout -q -- uv.lock 2>/dev/null || true   # the daily yt-dlp upgrade edits it
as git -C "$DIR/app" fetch -q origin && as git -C "$DIR/app" checkout -q "$REF" && as git -C "$DIR/app" pull -q --ff-only || true
echo "at $(as git -C "$DIR/app" log --oneline -1)"

say "uv and the Python environment"
as test -x "$DIR/.local/bin/uv" || as sh -c 'curl -LsSf https://astral.sh/uv/install.sh | sh -s -- -q'
as sh -c "cd '$DIR/app' && uv sync -q"
if ! as test -f "$DIR/app/.env"; then
  as cp "$DIR/app/.env.example" "$DIR/app/.env"
  echo "created $DIR/app/.env from .env.example: put the real one in place (see deploy/linux/README.md)"
fi
sudo chmod 600 "$DIR/app/.env"

render() {  # a unit template with this install's values
  sed -e "s#__USER__#$SVC#g" -e "s#__DIR__#$DIR#g" -e "s#__PORT__#$PORT#g" -e "s#__MEMHIGH__#$MEMHIGH#g" \
      -e "s#__MEMMAX__#$MEMMAX#g" -e "s#__TUNNEL_PORT__#$TPORT#g" -e "s#__TUNNEL_TARGET__#$TUNNEL#g" <(as cat "$1")
}
units="web-search-mcp.service web-search-update.service web-search-update.timer"
if [ -n "$TUNNEL" ]; then
  say "SSH tunnel to SearXNG on $TUNNEL (127.0.0.1:$TPORT here)"
  as mkdir -p "$DIR/.ssh" && sudo chmod 700 "$DIR/.ssh"
  as test -f "$DIR/.ssh/searxng_tunnel" || as ssh-keygen -q -t ed25519 -N "" -C "searxng-tunnel@$(hostname)" -f "$DIR/.ssh/searxng_tunnel"
  if ! as test -s "$DIR/.ssh/known_hosts"; then  # check these fingerprints against a copy you already trust
    as sh -c "ssh-keyscan -T 10 '${TUNNEL#*@}' 2>/dev/null > '$DIR/.ssh/known_hosts'" || true
    as ssh-keygen -l -f "$DIR/.ssh/known_hosts" || echo "could not reach ${TUNNEL#*@} to read its host key"
  fi
  echo "On $TUNNEL, allow only this forward (authorized_keys of ${TUNNEL%@*}):"
  echo "  restrict,port-forwarding,permitopen=\"127.0.0.1:8080\" $(as cat "$DIR/.ssh/searxng_tunnel.pub")"
  units="wsm-searxng-tunnel.service $units"
fi

say "systemd units: $units"
for u in $units; do render "$DIR/app/deploy/linux/lean/$u" | sudo tee "/etc/systemd/system/$u" >/dev/null; done
echo "$SVC ALL=(root) NOPASSWD: /usr/bin/systemctl restart web-search-mcp" | sudo tee /etc/sudoers.d/web-search-mcp >/dev/null
sudo chmod 440 /etc/sudoers.d/web-search-mcp
sudo systemctl daemon-reload
sudo systemctl enable -q $units
echo "enabled. Start once .env is in place: sudo systemctl start ${TUNNEL:+wsm-searxng-tunnel }web-search-mcp web-search-update.timer"
say "done"
