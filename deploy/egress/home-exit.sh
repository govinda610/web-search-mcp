#!/bin/bash
# Lets the server's browser leave through THIS computer's connection (macOS), for sites that stop a browser coming from a
# data centre (CHROME_EXIT_SITES). It works while this computer is awake and online; otherwise the next CHROME_EXIT is used.
#   ./home-exit.sh <admin@server> [port on the server]      install, or install again
#   ./home-exit.sh --remove <admin@server>                  take everything away
# On the server: a user `homeexit` that can only hold this one tunnel, and a firewall rule that lets only the search server
# (user websearch) use it. Here: a key of its own and a login service. The tunnel opens web addresses (port 443) only.
set -eu
KEY="$HOME/.ssh/wsm-home-exit"
LABEL=com.web-search-mcp.home-exit
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
if [ "${1:-}" = "--remove" ]; then
  launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
  rm -f "$PLIST" "$KEY" "$KEY.pub"
  ssh "${2:?which server?}" 'sudo systemctl disable --now wsm-home-exit-firewall 2>/dev/null; sudo rm -f /etc/systemd/system/wsm-home-exit-firewall.service /etc/ssh/sshd_config.d/70-homeexit.conf; sudo userdel -r homeexit 2>/dev/null; sudo systemctl daemon-reload; sudo systemctl reload ssh'
  echo "removed"; exit 0
fi
ADMIN="${1:?usage: home-exit.sh <admin@server> [port]}"
PORT="${2:-19001}"
[ -f "$KEY" ] || ssh-keygen -q -t ed25519 -N "" -C wsm-home-exit -f "$KEY"
ssh "$ADMIN" "sudo bash -s" "$PORT" "'$(cat "$KEY.pub")'" <<'SERVER'
set -eu
PORT=$1 PUB=$2
id homeexit >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/homeexit --shell /usr/sbin/nologin homeexit
install -d -m 700 -o homeexit -g homeexit /var/lib/homeexit/.ssh
echo "restrict,port-forwarding,permitlisten=\"127.0.0.1:$PORT\" $PUB" > /var/lib/homeexit/.ssh/authorized_keys
chown homeexit:homeexit /var/lib/homeexit/.ssh/authorized_keys; chmod 600 /var/lib/homeexit/.ssh/authorized_keys
# a computer that went to sleep lets go of the port within a minute, so it can take it again
printf 'Match User homeexit\n  AllowTcpForwarding remote\n  ClientAliveInterval 20\n  ClientAliveCountMax 2\n' > /etc/ssh/sshd_config.d/70-homeexit.conf
sshd -t && systemctl reload ssh
cat > /etc/systemd/system/wsm-home-exit-firewall.service <<UNIT
[Unit]
Description=Only the search server may use the home exit
After=network-pre.target ufw.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/iptables -I OUTPUT 1 -o lo -p tcp --dport $PORT -m owner ! --uid-owner websearch -j REJECT --reject-with tcp-reset
ExecStop=/usr/sbin/iptables -D OUTPUT -o lo -p tcp --dport $PORT -m owner ! --uid-owner websearch -j REJECT --reject-with tcp-reset
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload; systemctl enable --quiet wsm-home-exit-firewall; systemctl restart wsm-home-exit-firewall
SERVER
CMD=(/usr/bin/ssh -N -R "127.0.0.1:$PORT" -i "$KEY" -o IdentitiesOnly=yes -o PermitRemoteOpen="*:443" -o ExitOnForwardFailure=yes
     -o ServerAliveInterval=20 -o ServerAliveCountMax=2 -o StrictHostKeyChecking=accept-new "homeexit@${ADMIN#*@}")
mkdir -p "$(dirname "$PLIST")"
{
  echo '<?xml version="1.0" encoding="UTF-8"?><!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">'
  echo "<plist version=\"1.0\"><dict><key>Label</key><string>$LABEL</string><key>ProgramArguments</key><array>"
  for a in "${CMD[@]}"; do echo "<string>$a</string>"; done
  echo '</array><key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>ThrottleInterval</key><integer>20</integer></dict></plist>'
} > "$PLIST"
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
echo "installed. In the server's .env:  CHROME_EXIT=socks5://127.0.0.1:$PORT   and CHROME_EXIT_SITES, then restart its Chrome"
