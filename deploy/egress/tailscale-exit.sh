#!/bin/bash
# Lets the server's browser leave through the owner's own phones and computers, wherever they are, over Tailscale: for sites that
# stop a browser coming from a data centre (CHROME_EXIT_SITES). Any device of the tailnet that offers itself as an exit node is
# used, one at a time, and the next takes over when it goes offline. Run on the server (Ubuntu/Debian), as root:
#   ./tailscale-exit.sh            install, or install again; prints the link that lets the server into the tailnet
#   ./tailscale-exit.sh --remove   take everything away
# Tailscale runs apart from the server's own network (userspace mode): nothing of the server's traffic changes, and nothing in
# the tailnet can connect to the server (shields up). Its SOCKS port 19002 is only for the search server's account.
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
if [ "${1:-}" = "--remove" ]; then
  systemctl disable --now wsm-tailscale-exit.timer 2>/dev/null || true
  tailscale logout 2>/dev/null || true
  apt-get purge -y -qq tailscale tailscale-archive-keyring
  rm -rf /etc/systemd/system/wsm-tailscale-exit.* /etc/systemd/system/tailscaled.service.d /usr/local/sbin/wsm-tailscale-exit /etc/apt/sources.list.d/tailscale.list /etc/apt/preferences.d/tailscale
  iptables -D OUTPUT -o lo -p tcp --dport 19002 -j WSM_TAILSCALE_EXIT 2>/dev/null || true
  iptables -F WSM_TAILSCALE_EXIT 2>/dev/null && iptables -X WSM_TAILSCALE_EXIT
  systemctl daemon-reload; echo "removed"; exit 0
fi
. /etc/os-release
curl -fsSL "https://pkgs.tailscale.com/stable/$ID/$VERSION_CODENAME.noarmor.gpg" -o /usr/share/keyrings/tailscale-archive-keyring.gpg
curl -fsSL "https://pkgs.tailscale.com/stable/$ID/$VERSION_CODENAME.tailscale-keyring.list" -o /etc/apt/sources.list.d/tailscale.list
install -m 755 -o root -g root "$HERE/tailscale_exit.py" /usr/local/sbin/wsm-tailscale-exit
mkdir -p /etc/systemd/system/tailscaled.service.d
# in place before the package starts it, so it never touches the server's own network
cat > /etc/systemd/system/tailscaled.service.d/userspace.conf <<'UNIT'
[Service]
ExecStartPre=/usr/local/sbin/wsm-tailscale-exit --close
ExecStart=
ExecStart=/usr/sbin/tailscaled --state=/var/lib/tailscale/tailscaled.state --socket=/run/tailscale/tailscaled.sock --port=41641 --tun=userspace-networking --socks5-server=127.0.0.1:19002
MemoryMax=300M
UNIT
cat > /etc/systemd/system/wsm-tailscale-exit.service <<'UNIT'
[Unit]
Description=Keep a way out through the owner's own devices
After=tailscaled.service
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/wsm-tailscale-exit
UNIT
cat > /etc/systemd/system/wsm-tailscale-exit.timer <<'UNIT'
[Unit]
Description=Keep a way out through the owner's own devices, every minute
[Timer]
OnBootSec=30
OnUnitActiveSec=60
[Install]
WantedBy=timers.target
UNIT
systemctl daemon-reload
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq tailscale >/dev/null
systemctl restart tailscaled
systemctl enable --now --quiet wsm-tailscale-exit.timer
state=$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["BackendState"])')
if [ "$state" != Running ]; then
  # the link stays good while this waits in the background
  systemd-run --quiet --collect --unit=wsm-tailscale-up tailscale up --shields-up --accept-dns=false --accept-routes=false --hostname=jobs-server
  for _ in $(seq 20); do sleep 1; link=$(tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["AuthURL"])'); [ -z "$link" ] || break; done
  echo "Open this link and press Connect: ${link:-run: tailscale status}"
fi
echo "Then, on a phone: Tailscale app > Exit node > Run as exit node, and allow it once at https://login.tailscale.com/admin/machines"
echo "In .env: put socks5://127.0.0.1:19002 first in CHROME_EXIT and socks5h://127.0.0.1:19002 in EGRESS_PROXY, then restart both."
