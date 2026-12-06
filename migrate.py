"""Move this machine's logins and keys to a server (setup_cli.py export-cookies / import-cookies / export-env).

A Mac Chrome profile can't simply be copied to Linux: Chrome encrypts its cookies with the macOS Keychain,
so Linux Chromium would read none of them. Instead the cookies are read out of the running agent Chrome over
the DevTools protocol (decrypted, by Chrome itself) and written into the server's Chrome the same way.
Sites that keep their login in localStorage rather than cookies (Discord, some others) need one login on the
server itself (setup_cli.py open-chrome SITE, watched over VNC, see deploy/linux/README.md).

Every file written here holds secrets: it is created 0600, and is meant for scp, never for git.
"""
import json
import os
import re
import secrets
from pathlib import Path

import chrome


def _private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)


async def export_cookies(path: Path) -> int:
    """Every cookie of the agent Chrome's profile into path (JSON). Returns how many."""
    async with chrome.browser() as b:
        cookies = await b.contexts[0].cookies()
    _private(path, json.dumps(cookies, indent=1))
    return len(cookies)


async def import_cookies(path: Path) -> int:
    """Cookies from an export into the agent Chrome here (expired ones skipped). Returns how many."""
    import time

    cookies = [c for c in json.loads(path.read_text()) if c.get("expires", -1) in (-1, 0) or c["expires"] > time.time()]
    for c in cookies:  # Playwright wants exactly its own keys
        c.pop("partitionKey", None)
        if c.get("sameSite") not in ("Strict", "Lax", "None"):
            c["sameSite"] = "Lax"
    async with chrome.browser() as b:
        ctx = b.contexts[0]
        for i in range(0, len(cookies), 200):
            await ctx.add_cookies(cookies[i:i + 200])
    return len(cookies)


_MAC_ONLY = {"CHROME_CDP_URL", "LOG_FILE", "WACLI_BIN", "WACLI_STORE_DIR", "PERSONAL_CHROME_PROFILES"}


def export_env(src: Path, dest: Path) -> dict:
    """A .env for a Linux server: this one's settings with the home folder written as ~, the coding-plan LLM keys
    (which pi keeps in the macOS Keychain) resolved into LLM_<NAME>_API_KEY, HTTP mode, and an MCP_AUTH_TOKEN
    (kept if there is one). Returns what was written, by name only."""
    from dotenv import dotenv_values

    import llm

    values = {k: v for k, v in dotenv_values(src).items() if v is not None and k not in _MAC_ONLY}
    home = os.path.expanduser("~")
    values = {k: re.sub("^" + re.escape(home), "~", v) for k, v in values.items()}
    for name, _model, _base, key, _api in llm._providers():
        values.setdefault(f"LLM_{name.upper()}_API_KEY", key)
    values.setdefault("MCP_TRANSPORT", "http")
    values.setdefault("MCP_AUTH_TOKEN", secrets.token_urlsafe(32))
    values.setdefault("CHROME_CDP_URL", "http://127.0.0.1:9333")
    values.setdefault("CHROME_PROFILE_DIR", "~/.web-search-chrome")
    values.setdefault("FETCH_VISIBLE_BROWSER", "1")  # on a server: Camoufox in a virtual display (needs xvfb)
    lines = ["# web-search-mcp settings for a Linux server, written by setup_cli.py export-env. Secrets: scp only."]
    needs_quotes = re.compile(r"[\s#\"']")
    lines += [f"{k}={json.dumps(v) if needs_quotes.search(v) else v}" for k, v in sorted(values.items())]
    _private(dest, "\n".join(lines) + "\n")
    return {"written": sorted(values), "file": str(dest)}
