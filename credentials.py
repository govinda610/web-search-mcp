"""Saved site logins for the browser tool. The agent never sees a password: it writes {{username}} and
{{password}} (or calls browser(action='login')) and the server fills them in, only on the site the login belongs
to. Stored in the macOS Keychain (service web-search-mcp-login) or, on Linux, in state/credentials.json (0600).
Add one in a terminal: uv run setup_cli.py login-save github.com
Each profile (profiles.py) has its own: state/profiles/NAME/ and the Keychain service web-search-mcp-login:NAME."""
import json
import os
import secrets
import string
import subprocess
import sys

import store

import profiles


class _Where:
    """The calling profile's store, looked up on each use."""

    @property
    def service(self) -> str:
        return "web-search-mcp-login" + ("" if profiles.is_owner(profiles.current()) else f":{profiles.current()}")

    @property
    def sites(self):
        return profiles.state_dir() / "login-sites.json"   # site -> username (names only; the passwords are elsewhere)

    @property
    def file(self):
        return profiles.state_dir() / "credentials.json"   # the Linux store: site -> {"u", "p"}


_W = _Where()


def _keychain() -> bool:
    return os.environ.get("CREDENTIALS_STORE", "keychain" if sys.platform == "darwin" else "file") == "keychain"


def _norm(site: str) -> str:
    """"https://www.GitHub.com:443/login" -> "github.com": the host a login belongs to."""
    site = site.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0].split("@")[-1]
    if site.startswith("*."):
        return "*." + _norm(site[2:])
    return site.rsplit(":", 1)[0].removeprefix("www.") if site.count(":") == 1 else site.removeprefix("www.")


def covers(site: str, host: str) -> bool:
    """Whether the login saved for site may be used on host: that exact host (www. or not). Subdomains only when
    the login was saved as "*.example.com": many sites host other people's pages on their subdomains
    (sites.google.com, *.wordpress.com), and a login must never be typed into one of those."""
    host = (host or "").lower().removeprefix("www.")
    if site.startswith("*."):
        return host == site[2:] or host.endswith(site[1:])
    return host == site


def sites() -> dict:
    """Saved sites and their usernames."""
    if not _keychain():
        return {k: v["u"] for k, v in store.load_json(_W.file).items()}
    return store.load_json(_W.sites)


def save(site: str, username: str, password: str) -> str:
    site = _norm(site)
    if not site or not password:
        raise ValueError("a site and a password are needed")
    if _keychain():
        subprocess.run(["security", "add-generic-password", "-U", "-s", _W.service, "-a", site,
                        "-w", json.dumps({"u": username, "p": password})], check=True, capture_output=True)
        names = store.load_json(_W.sites)
        names[site] = username
        store.save_json(_W.sites, names)
    else:
        data = store.load_json(_W.file)
        data[site] = {"u": username, "p": password}
        store.save_json(_W.file, data, private=True)
    return site


def invent() -> str:
    """A password that passes the usual rules: 20 letters and digits, with one of each kind and a symbol."""
    letters = string.ascii_letters + string.digits
    must = [secrets.choice(kind) for kind in (string.ascii_lowercase, string.ascii_uppercase, string.digits, "!@#$%")]
    password = must + [secrets.choice(letters) for _ in range(16)]
    secrets.SystemRandom().shuffle(password)
    return "".join(password)


def remove(site: str) -> bool:
    site = _norm(site)
    if _keychain():
        subprocess.run(["security", "delete-generic-password", "-s", _W.service, "-a", site], capture_output=True, check=False)
        names = store.load_json(_W.sites)
        found = names.pop(site, None) is not None
        store.save_json(_W.sites, names)
        return found
    data = store.load_json(_W.file)
    found = data.pop(site, None) is not None
    store.save_json(_W.file, data, private=True)
    return found


def get(site: str) -> tuple[str, str] | None:
    """(username, password) of a saved site, or None."""
    site = _norm(site)
    if not _keychain():
        entry = store.load_json(_W.file).get(site)
        return (entry["u"], entry["p"]) if entry else None
    r = subprocess.run(["security", "find-generic-password", "-s", _W.service, "-a", site, "-w"],
                       capture_output=True, text=True, check=False)
    if r.returncode != 0:
        return None
    entry = json.loads(r.stdout.strip())
    return entry["u"], entry["p"]


def match(host: str) -> str | None:
    """The saved site a page's host belongs to (github.com covers gist.github.com), longest match first."""
    host = (host or "").lower().removeprefix("www.")
    hits = [s for s in sites() if covers(s, host)]
    return max(hits, key=len) if hits else None
