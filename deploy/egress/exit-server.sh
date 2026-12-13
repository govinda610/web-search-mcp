#!/bin/bash
# Make this VPS a web exit for the search server (a free VPN-like route around network-level blocks).
# Run ON THE VPS as root:   sudo ./exit-server.sh "<the client's public key line>"
# What it allows: one locked-down user (wsexit: no shell, no commands) whose key may only open TCP connections to
# ports 80 and 443 of OTHER machines. A firewall chain (WSEXIT) rejects everything else that user tries: this
# server's own services (the search server, SearXNG, Chrome's debug port, SSH), private and link-local ranges
# (cloud metadata included), and every other port. DNS goes through the local resolver.
set -eu
PUB="${1:?usage: exit-server.sh \"ssh-ed25519 AAAA... comment\"}"
case "$PUB" in ssh-*|ecdsa-*) ;; *) echo "that is not a public key line"; exit 2 ;; esac

id wsexit >/dev/null 2>&1 || useradd --system --create-home --home-dir /var/lib/wsexit --shell /usr/sbin/nologin wsexit
install -d -m 700 -o wsexit -g wsexit /var/lib/wsexit/.ssh
# restrict = no pty, no agent/X11 forwarding, no ~/.ssh/rc; port-forwarding turns the one thing we need back on
printf 'restrict,port-forwarding,command="/bin/false" %s\n' "$PUB" > /var/lib/wsexit/.ssh/authorized_keys
chown wsexit:wsexit /var/lib/wsexit/.ssh/authorized_keys
chmod 600 /var/lib/wsexit/.ssh/authorized_keys

cat > /usr/local/sbin/wsm-exit-firewall <<'FW'
#!/bin/sh
# Rules for the wsexit user's outgoing connections; safe to run again (it rebuilds the chain).
for ipt in iptables ip6tables; do
  command -v "$ipt" >/dev/null 2>&1 || continue
  "$ipt" -N WSEXIT 2>/dev/null || "$ipt" -F WSEXIT
  "$ipt" -C OUTPUT -m owner --uid-owner wsexit -j WSEXIT 2>/dev/null || "$ipt" -I OUTPUT 1 -m owner --uid-owner wsexit -j WSEXIT
  if [ "$ipt" = iptables ]; then LOOP=127.0.0.53; PRIV="10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16 100.64.0.0/10 0.0.0.0/8"
  else LOOP=::1; PRIV="fc00::/7 fe80::/10"; fi
  "$ipt" -A WSEXIT -p udp --dport 53 -d "$LOOP" -j ACCEPT
  "$ipt" -A WSEXIT -p tcp --dport 53 -d "$LOOP" -j ACCEPT
  "$ipt" -A WSEXIT -m addrtype --dst-type LOCAL -j REJECT       # this machine's own addresses, public one included
  for net in $PRIV; do "$ipt" -A WSEXIT -d "$net" -j REJECT; done
  "$ipt" -A WSEXIT -p tcp -m multiport --dports 80,443 -j ACCEPT
  "$ipt" -A WSEXIT -j REJECT
done
FW
chmod 755 /usr/local/sbin/wsm-exit-firewall
cat > /etc/systemd/system/wsm-exit-firewall.service <<'UNIT'
[Unit]
Description=Firewall rules for the wsexit user (web exit for the search server)
After=network-online.target ufw.service
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/wsm-exit-firewall
[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now wsm-exit-firewall.service
echo "exit ready: user wsexit, rules in chain WSEXIT (iptables -S WSEXIT to read them)"
