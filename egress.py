"""Exits for sites this machine's network blocks.

Some sites are cut at the network level (an ISP blocklist: the connection never opens), and a browser or a stealth
fetcher on the same network can't help. A second route out does: a SOCKS proxy that leaves from another machine. Two
kinds are used, in this order, only for a host that couldn't be reached directly:

  EGRESS_PROXY  your own exit, e.g. socks5h://127.0.0.1:1081: an SSH tunnel to a VPS (deploy/egress/), free and the same
                on macOS, Linux and Windows. Several can be listed, comma-separated.
  TOR_PROXY     Tor's SOCKS port (default socks5h://127.0.0.1:9050), if it is running. Many sites refuse Tor.

A host that needed an exit is remembered for the session and goes straight to the exit that worked.
"""
import os
import time

import store

TOR = os.environ.get("TOR_PROXY", "socks5h://127.0.0.1:9050")
ROUTES = store.STATE / "egress-routes.json"  # host -> {"proxy", "at"}: kept across restarts so a blocked host isn't tried directly first
ROUTE_TTL = 12 * 3600  # an ISP block can be lifted; look again after this long
_learned: dict[str, dict] = {}
_loaded = False


def _load() -> None:
    global _loaded
    if not _loaded:
        _learned.update(store.load_json(ROUTES))
        _loaded = True


def configured() -> list[str]:
    """The user's own exits (EGRESS_PROXY), in order."""
    return [p.strip() for p in os.environ.get("EGRESS_PROXY", "").split(",") if p.strip()]


def exits() -> list[str]:
    """Every exit to try for a host that can't be reached directly: the user's own first, then Tor."""
    return list(dict.fromkeys([*configured(), TOR]))


def learned(host: str) -> str:
    """The exit that last reached this host (within ROUTE_TTL), or ''. Only exits that are still configured count."""
    _load()
    hit = _learned.get(host.removeprefix("www."))
    return hit["proxy"] if isinstance(hit, dict) and time.time() - hit["at"] < ROUTE_TTL and hit["proxy"] in exits() else ""


def learn(host: str, proxy: str) -> None:
    _load()
    _learned[host.removeprefix("www.")] = {"proxy": proxy, "at": time.time()}
    store.trim(_learned, 300)
    store.save_json(ROUTES, _learned)


def forget(host: str) -> None:
    """The learned exit failed: look the host up from scratch next time."""
    _load()
    if _learned.pop(host.removeprefix("www."), None) is not None:
        store.save_json(ROUTES, _learned)


def order(host: str) -> list:
    """The routes to try for a host, in order: the learned exit, then direct, then the other exits. None = direct."""
    known = learned(host)
    return list(dict.fromkeys([known or None, None, *exits()]))


def label(proxy: str) -> str:
    """Short name for an exit, for the `via` line: 'tor' or 'exit'."""
    return "tor" if proxy == TOR else "exit"


def describe() -> str:
    """One line for status screens."""
    own = configured()
    return f"own exit: {', '.join(own)}" if own else "no own exit (EGRESS_PROXY unset): Tor only"
