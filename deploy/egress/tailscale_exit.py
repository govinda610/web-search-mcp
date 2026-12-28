#!/usr/bin/python3 -I
"""Keeps the server's way out through the owner's own phones and computers (Tailscale exit nodes) working. Runs as root every
minute (wsm-tailscale-exit.timer, installed by tailscale-exit.sh).

It picks a device that offers itself as an exit node, is online and really carries a request, and keeps it until it stops doing
so. While there is none the SOCKS port refuses connections, so a program goes on to its next exit at once instead of waiting for
a phone that sleeps (or leaving from the data centre unnoticed). Whether a device is online is read from Tailscale's own list; a
real request goes through a working one only every half hour: any traffic keeps a phone's radio awake for about 45 seconds more."""
import json
import subprocess
import sys
import time
from pathlib import Path

PORT = "19002"
USER = "websearch"  # the only account that may use the port
CHAIN = "WSM_TAILSCALE_EXIT"
NOTE = Path("/run/wsm-tailscale-exit.json")
WAY_OUT = Path("/run/wsm-way-out")  # there while a device works: other programs look at it
TEST = "https://www.gstatic.com/generate_204"
TRUST = 1800  # seconds a device that carried a request is trusted
RECHECK = 600  # seconds one that failed is left alone


def run(*command):
    return subprocess.run(command, check=False, capture_output=True, text=True, timeout=60)


def gate(is_open):
    """Who may use the port: root (for the test) and, while a device works, the search server. Everybody else is refused."""
    allowed = ["root", USER] if is_open else ["root"]
    rules = [f"-A {CHAIN} -m owner --uid-owner {user} -j RETURN" for user in allowed]
    text = "\n".join(["*filter", f":{CHAIN} - [0:0]", *rules, f"-A {CHAIN} -p tcp -j REJECT --reject-with tcp-reset", "COMMIT", ""])
    subprocess.run(["iptables-restore", "--noflush"], input=text, text=True, check=True)  # replaces the chain in one step
    jump = ["OUTPUT", "-o", "lo", "-p", "tcp", "--dport", PORT, "-j", CHAIN]
    if run("iptables", "-C", *jump).returncode:
        subprocess.run(["iptables", "-I", *jump], check=True)
    WAY_OUT.touch() if is_open else WAY_OUT.unlink(missing_ok=True)


def carries():
    answer = run("curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "15", "--proxy", f"socks5h://127.0.0.1:{PORT}", TEST)
    return answer.stdout == "204"


def main():
    if "--close" in sys.argv:  # before Tailscale starts
        return gate(False)
    note = json.loads(NOTE.read_text()) if NOTE.exists() else {"using": "", "tested": 0, "failed": {}}
    status = json.loads(run("tailscale", "status", "--json").stdout or "{}")
    peers = [p for p in (status.get("Peer") or {}).values() if p.get("ExitNodeOption") and p.get("Online")]
    note["join"] = status.get("AuthURL", "")  # until the owner has let this server in
    now = time.time()
    current = next((p for p in peers if p["ExitNode"] and p["ID"] == note["using"]), None)
    if current and now - note["tested"] < TRUST:
        gate(True)
        return NOTE.write_text(json.dumps(note))
    waiting = [p for p in peers if p is not current and now - note["failed"].get(p["ID"], 0) > RECHECK]
    for peer in [current, *waiting] if current else waiting:
        run("tailscale", "set", f"--exit-node={peer['TailscaleIPs'][0]}")
        if carries():
            gate(True)
            if peer["ID"] != note["using"]:
                print(f"leaving through {peer['HostName']}")
            note.update(using=peer["ID"], name=peer["HostName"], tested=now)
            note["failed"].pop(peer["ID"], None)
            break
        note["failed"][peer["ID"]] = now
        print(f"{peer['HostName']} is online but carries nothing")
    else:
        gate(False)
        if note["using"]:
            print("no device to leave through")
        note.update(using="", name="", tested=0)
    NOTE.write_text(json.dumps(note))


main()
