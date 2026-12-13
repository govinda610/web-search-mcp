#!/bin/bash
# Client side of the exit (macOS and Linux): keeps an SSH SOCKS tunnel to the VPS running, so blocked sites are
# fetched from there. Windows: install.ps1.
#   ./install.sh <vps-host> [ssh-port] [local-socks-port]
# It creates a key (~/.ssh/wsm-egress) if there is none and prints the line to give the VPS (exit-server.sh), then
# installs the tunnel as a login service and prints the line to add to .env: EGRESS_PROXY=socks5h://127.0.0.1:1081
set -eu
HOST="${1:?usage: install.sh <vps-host> [ssh-port] [local-socks-port]}"
PORT="${2:-22}"
LOCAL="${3:-1081}"
KEY="$HOME/.ssh/wsm-egress"
[ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N "" -C "wsm-egress" -f "$KEY"
echo "Give the VPS this key (run on the VPS as root):  sudo ./exit-server.sh \"$(cat "$KEY.pub")\""
SSH_CMD=(ssh -N -D "127.0.0.1:$LOCAL" -i "$KEY" -o IdentitiesOnly=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30
         -o ServerAliveCountMax=3 -o StrictHostKeyChecking=accept-new -p "$PORT" "wsexit@$HOST")
if [ "$(uname)" = "Darwin" ]; then
  PLIST="$HOME/Library/LaunchAgents/com.web-search-mcp.egress.plist"
  {
    echo '<?xml version="1.0" encoding="UTF-8"?><!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
    echo '<plist version="1.0"><dict><key>Label</key><string>com.web-search-mcp.egress</string><key>ProgramArguments</key><array>'
    for a in "${SSH_CMD[@]}"; do echo "<string>$a</string>"; done
    echo '</array><key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>ThrottleInterval</key><integer>15</integer></dict></plist>'
  } > "$PLIST"
  launchctl bootout "gui/$(id -u)" "$PLIST" 2>/dev/null || true
  launchctl bootstrap "gui/$(id -u)" "$PLIST"
  echo "tunnel installed (launchd com.web-search-mcp.egress)"
else
  UNIT="$HOME/.config/systemd/user/wsm-egress.service"
  mkdir -p "$(dirname "$UNIT")"
  printf '[Unit]\nDescription=SSH exit for the web search MCP\nAfter=network-online.target\n[Service]\nExecStart=%s\nRestart=always\nRestartSec=15\n[Install]\nWantedBy=default.target\n' "${SSH_CMD[*]}" > "$UNIT"
  systemctl --user daemon-reload && systemctl --user enable --now wsm-egress.service
  echo "tunnel installed (systemd --user wsm-egress)"
fi
echo "Add to .env:  EGRESS_PROXY=socks5h://127.0.0.1:$LOCAL   then restart the server (deploy/restart.sh)"
