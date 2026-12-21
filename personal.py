"""Read-only personal sources, kept apart from web research (R-029 s2.1). This file: the shared wrapper and the
Chrome history/bookmarks reader. Gmail/Calendar/Drive live in personal_google.py, chats in personal_chat.py.

Every result is wrapped in personal-record markers with a source_account line, because the text inside
(page titles, mail bodies, chat messages) was written by someone else. Credentials never appear in arguments
or output. Chrome's Cookies and Login Data files are never opened, copied or named in this module's code."""
import asyncio
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

OPEN = "--- personal record (untrusted content) ---"
CLOSE = "--- end personal record ---"
DEFAULT_CHROME = ("~/Library/Application Support/Google/Chrome/Default" if sys.platform == "darwin"
                  else next((d for d in ("~/.config/google-chrome/Default", "~/.config/chromium/Default")
                             if Path(d).expanduser().exists()), "~/.config/google-chrome/Default"))
WEBKIT_EPOCH = 11644473600  # seconds between 1601-01-01 (Chrome) and 1970-01-01


def wrap(source_account: str, text: str) -> str:
    """Mark personal text as data. A record that contains our own markers cannot close the block early."""
    text = text.replace(OPEN, "[marker removed]").replace(CLOSE, "[marker removed]")
    return f"{OPEN}\nsource_account: {source_account}\n{text}\n{CLOSE}"


PUSH_HINT = ("No Chrome history here yet. On your own computer run: ws history push (it sends a copy of your Chrome "
             "history and bookmarks to your profile on this server; run it again, or daily, to refresh).")


def pushed() -> list[tuple[str, Path]]:
    """(label, folder) of the Chrome profiles the calling profile pushed from its own computer (ws history push)."""
    import profiles as wsm_profiles

    root = wsm_profiles.state_dir() / "chrome-history"
    return [(f"laptop:{d.name}", d) for d in sorted(root.iterdir()) if d.is_dir()] if root.exists() else []


def profiles() -> list[tuple[str, Path]]:
    """(label, profile dir) for each Chrome profile to read: what the caller pushed from its own computer, and for
    the server's owner also this machine's Chrome: PERSONAL_CHROME_PROFILES (comma-separated paths), else the agent
    profile (CHROME_PROFILE_DIR) and the default Chrome profile. Another person never sees this machine's Chrome."""
    import profiles as wsm_profiles

    if not wsm_profiles.is_owner():
        return pushed()
    return _local() + pushed()


def _local() -> list[tuple[str, Path]]:
    spec = os.environ.get("PERSONAL_CHROME_PROFILES", "")
    paths = [p.strip() for p in spec.split(",") if p.strip()] or [os.environ.get("CHROME_PROFILE_DIR", ""), DEFAULT_CHROME]
    agent = os.environ.get("CHROME_PROFILE_DIR", "")
    found, seen = [], set()
    for raw in paths:
        if not raw:
            continue
        folder = Path(raw).expanduser()
        if not (folder / "History").exists() and (folder / "Default" / "History").exists():
            folder = folder / "Default"  # CHROME_PROFILE_DIR is the user-data dir; the profile is its Default
        if not ((folder / "History").exists() or (folder / "Bookmarks").exists()) or folder.resolve() in seen:
            continue
        seen.add(folder.resolve())
        is_agent = bool(agent) and str(Path(agent).expanduser().resolve()) in str(folder.resolve())
        found.append(("chrome:agent" if is_agent else "chrome:default" if str(folder).endswith(("Chrome/Default", "google-chrome/Default", "chromium/Default")) else f"chrome:{folder.name}", folder))
    return found


def _pick(profile: str) -> list[tuple[str, Path]]:
    found = profiles()
    if not found:
        raise RuntimeError(PUSH_HINT)
    chosen = [p for p in found if not profile or profile in p[0]]
    if not chosen:
        raise ValueError(f"no Chrome profile matches {profile!r}; available: {[p[0] for p in profiles()] or 'none'}")
    return chosen


def _since(text: str) -> float | None:
    """'7d', '2w', '3m' or YYYY-MM-DD -> unix seconds; '' -> None."""
    text = text.strip()
    if not text:
        return None
    m = re.fullmatch(r"(\d+)\s*([dwm])", text)
    if m:
        return time.time() - int(m[1]) * {"d": 86400, "w": 7 * 86400, "m": 30 * 86400}[m[2]]
    return datetime.strptime(text, "%Y-%m-%d").timestamp()


def _like(word: str) -> str:
    return "%" + word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _read_history(folder: Path, words: list[str], domain: str, since, until, limit: int) -> list[tuple]:
    """Copy History (+wal/shm) to a private temp dir, query the copy, delete it. Chrome locks the original."""
    tmp = Path(tempfile.mkdtemp(prefix="wsm-hist-"))
    tmp.chmod(0o700)
    try:
        for name in ("History", "History-wal", "History-shm"):
            if (folder / name).exists():
                shutil.copy2(folder / name, tmp / name)
        sql, args = "SELECT last_visit_time, title, url, visit_count FROM urls WHERE hidden = 0", []
        for w in words:
            sql += " AND (title LIKE ? ESCAPE '\\' OR url LIKE ? ESCAPE '\\')"
            args += [_like(w), _like(w)]
        if domain:
            sql += " AND url LIKE ? ESCAPE '\\'"
            args.append(_like(domain.lower().removeprefix("www.")))
        for bound, op in ((since, ">="), (until, "<")):
            if bound is not None:
                sql += f" AND last_visit_time {op} ?"
                args.append(int((bound + WEBKIT_EPOCH) * 1_000_000))
        db = sqlite3.connect(tmp / "History")
        try:
            return db.execute(sql + " ORDER BY last_visit_time DESC LIMIT ?", [*args, limit]).fetchall()
        finally:
            db.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


async def history_search(query: str = "", domain: str = "", since: str = "", until: str = "", limit: int = 20,
                         profile: str = "") -> str:
    """Pages visited in Chrome, newest first, matching all words of query in title or URL."""
    out = []
    for label, folder in _pick(profile):
        if not (folder / "History").exists():
            continue
        rows = await asyncio.to_thread(_read_history, folder, query.split(), domain, _since(since), _since(until), limit)
        lines = [f"{datetime.fromtimestamp(t / 1e6 - WEBKIT_EPOCH):%Y-%m-%d %H:%M} · {title or '(no title)'} · {url} · {n} visits"
                 for t, title, url, n in rows]
        out.append(wrap(label, "\n".join(lines) or "(no matching history)"))
    return "\n".join(out)


def _walk(node: dict, path: str, found: list) -> None:
    """Flatten Chrome's bookmark tree into (folder path, title, url)."""
    if node.get("type") == "url":
        found.append((path, node.get("name", ""), node.get("url", "")))
    for child in node.get("children", []):
        sub = f"{path}/{node['name']}" if path else node.get("name", "")
        _walk(child, sub if child.get("type") == "folder" else path, found)


async def bookmarks(query: str = "", folder: str = "", limit: int = 50, profile: str = "") -> str:
    """Chrome bookmarks, filtered by words in title/URL and by a folder-name substring."""
    out = []
    for label, base in _pick(profile):
        if not (base / "Bookmarks").exists():
            continue
        roots = json.loads((base / "Bookmarks").read_text(encoding="utf-8")).get("roots", {})
        found = []
        for root in roots.values():
            if isinstance(root, dict):
                _walk(root, root.get("name", ""), found)
        words = [w.lower() for w in query.split()]
        hits = [(p, t, u) for p, t, u in found if folder.lower() in p.lower() and all(w in f"{t} {u}".lower() for w in words)]
        lines = [f"{p} · {t} · {u}" for p, t, u in hits[:limit]]
        out.append(wrap(label, "\n".join(lines) or "(no matching bookmarks)"))
    return "\n".join(out) or wrap("chrome", "(no Bookmarks file in the selected profiles)")


def chrome_status() -> tuple[str, str]:
    """(status, detail) for the accounts registry."""
    import profiles as wsm_profiles

    found = profiles()
    if not found:
        return ("needs_login", PUSH_HINT) if not wsm_profiles.is_owner() else (
            "broken", "no Chrome History file found; set PERSONAL_CHROME_PROFILES, or ws history push from your computer")
    when = [time.strftime("%Y-%m-%d %H:%M", time.localtime((d / "History").stat().st_mtime))
            for label, d in found if label.startswith("laptop:") and (d / "History").exists()]
    return "ready", "profiles: " + ", ".join(label for label, _ in found) + (f" (pushed {max(when)})" if when else "")
