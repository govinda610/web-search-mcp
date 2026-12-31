"""Profiles: one server, several people. Each profile has its own token, its own agent Chrome (its own site logins)
and its own saved passwords, approvals, watches and downloads. The owner profile is the server as it always was:
the token MCP_AUTH_TOKEN, the state/ folder and the Chrome at CHROME_CDP_URL. Other profiles live in
state/profiles/NAME/ and are listed in state/profiles.json (names and token hashes only: a token is shown once,
when it is made). Their Chrome starts on first use and stops after PROFILE_IDLE_MINUTES (30) unused.
Add one: uv run setup_cli.py profile-add NAME

A person who has an agent of their own gives it an agent token (setup_cli.py agent-token NAME), not their own: it works in the
same Chrome and state, but it can't do what only the person may: answer an approval, press buttons on the sign-in page, start
agents, set keys, read their mail and chats, or name a file outside its own folders (`is_owner` is False for it)."""
import contextvars
import hashlib
import hmac
import os
import re
import secrets
import shutil
import time
from pathlib import Path

import store

OWNER = "owner"
HEADER = "x-wsm-profile"  # set by httpauth from the token; whatever a client sends under this name is dropped
AGENT_HEADER = "x-wsm-agent"  # the same way: "1" when the token was an agent's
NAME = re.compile(r"[a-z][a-z0-9-]{1,30}")
FIRST_PORT = int(os.environ.get("PROFILE_CHROME_PORT_BASE", "9450"))
IDLE_MINUTES = float(os.environ.get("PROFILE_IDLE_MINUTES", "30"))
PROFILE: contextvars.ContextVar[str] = contextvars.ContextVar("wsm_profile", default=OWNER)
AGENT: contextvars.ContextVar[bool] = contextvars.ContextVar("wsm_agent", default=False)  # an agent calls, not the person
_used: dict[str, float] = {}  # profile -> when its Chrome was last used (the idle stop reads it)


def _registry_file() -> Path:
    return store.STATE / "profiles.json"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def registry() -> dict:
    """name -> {"token_sha256", "chrome_port", "created"} for every profile but the owner."""
    return store.load_json(_registry_file())


def names() -> list[str]:
    return [OWNER, *sorted(registry())]


def for_token(token: str) -> str | None:
    """The profile a bearer token belongs to; None when it is nobody's."""
    if not token:
        return None
    owner = os.environ.get("MCP_AUTH_TOKEN", "")
    if owner and hmac.compare_digest(token.encode(), owner.encode()):
        return OWNER
    digest = _hash(token)
    run = _RUNS.get(digest)
    if run and run[1] > time.time():
        return run[0]
    for name, info in registry().items():
        if hmac.compare_digest(digest, str(info.get("token_sha256", ""))):
            return name
    return _agents().get(digest)


def _agents_file() -> Path:
    return store.STATE / "agent-tokens.json"


def _agents() -> dict[str, str]:
    """hash of an agent token -> the profile it works for."""
    return store.load_json(_agents_file())


def is_agent(token: str) -> bool:
    return bool(token) and (_hash(token) in _agents() or _hash(token) in _RUNS)


def agent_token(name: str) -> str:
    """A fresh token for the profile's agent; the one it had stops working."""
    if _check(name) not in names():
        raise ValueError(f"no profile {name!r}")
    token = secrets.token_urlsafe(36)
    store.save_json(_agents_file(), {**{h: n for h, n in _agents().items() if n != name}, _hash(token): name}, private=True)
    return token


_RUNS: dict[str, tuple[str, float]] = {}  # hash of a run token -> (profile, expires): Agent-tab runs, in memory only


def run_token(name: str, minutes: float = 120) -> str:
    """A short-lived token that acts as the profile: the Agent tab's agent calls this server with it, so a run started
    from someone's page has exactly their access. Gone at expiry or restart."""
    now = time.time()
    for digest in [d for d, (_, end) in _RUNS.items() if end < now]:
        del _RUNS[digest]
    token = secrets.token_urlsafe(32)
    _RUNS[_hash(token)] = (_check(name), now + minutes * 60)
    return token


def current() -> str:
    return PROFILE.get()


def is_owner(name: str | None = None) -> bool:
    """Without a name: is it the owner in person who calls? Their agent is not. With one: is that profile the owner's?"""
    return name == OWNER if name else current() == OWNER and not AGENT.get()


def _check(name: str) -> str:
    if name != OWNER and not NAME.fullmatch(name or ""):
        raise ValueError(f"profile names are 2-31 lowercase letters, digits or '-', starting with a letter; got {name!r}")
    return name


def state_dir(name: str | None = None) -> Path:
    """The profile's own state folder: state/ itself for the owner, state/profiles/NAME (0700) for anyone else."""
    name = _check(name or current())
    if name == OWNER:
        return store.STATE
    path = store.STATE / "profiles" / name
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)
    return path


def chrome_url(name: str | None = None) -> str | None:
    """The DevTools address of the profile's Chrome. None when this server runs no agent Chrome at all
    (CHROME_CDP_URL unset): then no profile has one."""
    base = os.environ.get("CHROME_CDP_URL") or None
    name = name or current()
    if not base or name == OWNER:
        return base
    port = registry().get(name, {}).get("chrome_port")
    return f"http://127.0.0.1:{port}" if port else None


def chrome_dir(name: str | None = None) -> str | None:
    """The profile's Chrome user-data folder (its cookies and logins)."""
    name = name or current()
    if name == OWNER:
        return os.environ.get("CHROME_PROFILE_DIR")
    return str(state_dir(name) / "chrome")


def touch(name: str | None = None) -> None:
    """The profile's Chrome was just used: restart its idle clock."""
    _used[name or current()] = time.time()


def idle_for(name: str) -> float:
    """Seconds since the profile's Chrome was last used (since server start when never)."""
    return time.time() - _used.setdefault(name, time.time())


def _save(data: dict) -> None:
    store.save_json(_registry_file(), data, private=True)


def add(name: str) -> str:
    """Make a profile; returns its token (shown once: only its hash is kept)."""
    name = _check(name.strip().lower())
    data = registry()
    if name == OWNER or name in data:
        raise ValueError(f"profile {name!r} exists already")
    taken = {int(p.get("chrome_port", 0)) for p in data.values()}
    port = next(p for p in range(FIRST_PORT, FIRST_PORT + 500) if p not in taken)
    token = secrets.token_urlsafe(36)
    data[name] = {"token_sha256": _hash(token), "chrome_port": port, "created": time.strftime("%Y-%m-%d")}
    _save(data)
    state_dir(name)
    return token


def new_token(name: str) -> str:
    """A fresh token for the profile; the old one stops working at once."""
    data = registry()
    if name not in data:
        raise ValueError(f"no profile {name!r}" + ("; the owner's token is MCP_AUTH_TOKEN in .env" if name == OWNER else ""))
    token = secrets.token_urlsafe(36)
    data[name]["token_sha256"] = _hash(token)
    _save(data)
    return token


def remove(name: str, delete_files: bool = False) -> None:
    """Forget the profile (its token stops working); delete_files also removes its folder, logins included."""
    data = registry()
    if name not in data:
        raise ValueError(f"no profile {name!r}")
    del data[name]
    _save(data)
    store.save_json(_agents_file(), {h: n for h, n in _agents().items() if n != name}, private=True)
    if delete_files:
        shutil.rmtree(store.STATE / "profiles" / _check(name), ignore_errors=True)
