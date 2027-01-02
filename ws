#!/usr/bin/env python3
"""ws: a small command-line front end for the web-search MCP server.

The agent runs `ws search "..."` in bash instead of calling an MCP tool. Standard library only,
so it runs anywhere python3 exists. Output is the MCP's text, unchanged, except when it is
longer than WS_MAX_CHARS: then the first WS_MAX_CHARS characters are printed, followed by one
notice line, and the full text is saved to a file the agent can explore with grep/sed/head.
Every server tool is reachable: `ws tools`, `ws help TOOL`, `ws find "need"`, `ws call TOOL '{json}'`.

Env: MCP_URL (default http://127.0.0.1:8765/mcp), MCP_AUTH_TOKEN, WS_SESSION, WS_MAX_CHARS (6000), WS_OUT_DIR
(/tmp/ws-<user id>: one per user, so two users of one server never lock each other out). Each is read from the
environment, else from a .env beside this script, else from ~/.config/ws/env (NAME=value lines): an agent's bash
often skips the shell profile, so a remote server's URL and token live in that file.
"""
from __future__ import annotations  # python 3.7+: the stock macOS python3 is 3.9

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

_FILES = (os.path.join(os.path.dirname(os.path.realpath(__file__)), ".env"), os.path.expanduser("~/.config/ws/env"))


def setting(name: str, default: str = "") -> str:
    """A setting from the environment, else the .env beside this script, else ~/.config/ws/env."""
    if os.environ.get(name):
        return os.environ[name]
    for path in _FILES:
        try:
            with open(path) as f:
                for line in f:
                    line = re.sub(r"^export\s+", "", line.strip())
                    if line.startswith(f"{name}="):
                        return line.split("=", 1)[1].strip().strip("'\"")
        except OSError:
            pass
    return default


MCP_URL = setting("MCP_URL", "http://127.0.0.1:8765/mcp")
TOKEN = setting("MCP_AUTH_TOKEN")
SESSION = setting("WS_SESSION", "ws") + (f"-{os.environ['POTS_CHILD']}" if os.environ.get("POTS_CHILD") else "")  # a bot's child has tabs of its own
MAX_CHARS = int(setting("WS_MAX_CHARS", "6000"))
OUT_DIR = Path(setting("WS_OUT_DIR") or (f"/tmp/ws-{os.getuid()}" if hasattr(os, "getuid") else os.path.join(
    os.environ.get("TEMP", "."), "ws")))

HELP = """ws: web tools. Run with the bash tool, e.g. bash: ws search "query". Long output is saved to a file; the notice says where.
  ws search QUERY [-n 5] [--days d] [--sites a.com,b.org]   web search; d = day|week|month|year
  ws fetch URL [--start N] [--query Q] [--method chrome] [--as-of 2019]   read a page; Q returns only matching passages
  ws news QUERY [-n 5] [--days d]       recent news; d = day|week|month|year
  ws papers QUERY | ws paper-fetch ID   research papers; read one (arXiv id, DOI)
  ws images QUERY [-n 10]               pictures: page, image and thumbnail URLs
  ws reverse-image PICTURE [--match exact|similar] [-n 10]   search with a picture (link or ./file): what it shows, copies, lookalikes
  ws deep QUESTION                      multi-round cited research report (slow, minutes)
  ws knowledge QUERY [--sites a,b]      wikipedia github stackoverflow hackernews...
  ws media NAME [--category c] [--platform p] [--format f] [--sites a,b]   files: software games movies tv books...; p = android mac...
  ws media "SHOW s01e02" -c subtitles --language fr   subtitles from 21 sites, or for ./video.mkv (same computer)
  ws live KIND QUERY                    stock currency crypto weather flights sports economy
  ws reviews KIND QUERY                 ratings: product place film tv book game app employer
  ws social URL [-n 10]                 reddit, x, bluesky, telegram, instagram, @handle, r/subreddit, whole lists
  ws download TARGET [--format mp3] [--dir FOLDER]   save a book (md5 / Z-Library key), torrent (magnet, .torrent), video, any file link,
                   Drive/OneDrive/MediaFire/Dropbox share, photos of a post, subtitle (sub:...) or Telegram file (tg:...)
  ws download TORRENT --files list      what is inside; --files "1,3-5" or "s01e05" saves only those
  ws download VIDEO --subtitles --language hi [--playlist]   embed subtitles; save a whole playlist
  ws telegram_files '{"action":"bots"}'   Telegram book bots (bots, ask, click, find)
  ws transcript URL [--episode words]   text of a video or podcast episode
  ws prices PRODUCT [--country US] [--history]   prices across stores, or price history
  ws jobs QUERY [--in PLACE] [--sources linkedin,naukri,...] [--days 1]   jobs, newest first; boards and groups (india, remote, freelance, aitraining, experts, bounties, nontech): ws help jobs_search
  ws jobs --url JOB_URL [--follow]      one job in full; --follow also finds the company's own posting
  ws jobs ROLE --company NAME --salary  what the role pays there (levels.fyi, AmbitionBox)
  ws jobs SERVICE --salary              freelance rates: Topmate 1:1-call prices, AI-training hourly pay
  ws jobs ROLE --company NAME --interviews   interview rounds and questions there (AmbitionBox, Glassdoor)
  ws api learn URL --want TEXT | save NAME --request N --test q=WORD | NAME q=WORD   the API behind a site's page, called directly from then on (ws help api)
  ws browse open URL | state | click N | type N TEXT | read ...   the logged-in browser (ws help browse)
  ws browse upload N ./resume.pdf       attach a file from this computer to a form field
  ws files | ws files get NAME [DIR] | ws files put PATH   your files on the server: list, copy here, send one
  ws history push [--days 365]          send this computer's Chrome history + bookmarks to your server profile
  ws tools | ws help TOOL | ws find "need"   list tools, one tool's card (its arguments), search
  ws TOOL '{"arg": "value"}'            any tool by name with JSON arguments (same as ws call TOOL '{...}'), e.g.
      crawl_site, page_history, watch, setup, personal, server_status, telegram_files, browser
Quote special characters. Page output ending "start=N": use --start N. Screenshots are saved as files (path printed)."""

def die(message: str):
    print(f"ws: {message}", file=sys.stderr)
    sys.exit(2)


def post(body: dict, session: str = "") -> tuple[dict | None, str]:
    """One JSON-RPC POST. Returns (reply or None, session id)."""
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
               "X-WSM-Client": SESSION}  # the browser's tabs belong to this name, not to this call
    if session:
        headers["mcp-session-id"] = session
    if TOKEN:
        headers["Authorization"] = f"Bearer {TOKEN}"
    request = urllib.request.Request(MCP_URL, json.dumps(body).encode(), headers)
    with urllib.request.urlopen(request, timeout=300) as response:
        raw = response.read().decode()
        return (json.loads(raw) if raw.strip() else None), response.headers.get("mcp-session-id", session)


def end_session(session: str) -> None:
    """Close this command's MCP session (DELETE), so the server isn't left holding one per ws call."""
    if not session:
        return
    headers = {"mcp-session-id": session, **({"Authorization": f"Bearer {TOKEN}"} if TOKEN else {})}
    try:
        urllib.request.urlopen(urllib.request.Request(MCP_URL, headers=headers, method="DELETE"), timeout=5).close()
    except OSError:
        pass  # already gone; the server's idle timeout ends it anyway


def call_tool(name: str, arguments: dict) -> tuple[str, bool]:
    """MCP handshake (initialize, initialized), then tools/call. Returns (text, is_error)."""
    try:
        _, session = post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "ws", "version": "1"}}})
        post({"jsonrpc": "2.0", "method": "notifications/initialized"}, session)
        reply, _ = post({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                         "params": {"name": name, "arguments": arguments}}, session)
    except OSError as error:
        die(f"cannot reach the search server at {MCP_URL}: {error}")
    end_session(session)
    if "error" in reply:
        return reply["error"].get("message", str(reply["error"])), True
    result = reply["result"]
    parts = []
    for part in result.get("content", []):
        if part.get("type") == "image" and part.get("data"):  # a screenshot: saved here, since the server's copy may be on another machine
            parts.append(f"[image saved: {save_image(part['data'], part.get('mimeType', 'image/png'))} — open it with your file/image reader]")
        else:
            parts.append(part.get("text", ""))
    return "\n".join(parts), bool(result.get("isError"))


def _ui(path: str, data: bytes | None = None, headers: dict | None = None):
    """A call to the server's /ui/api (files): the same address and token as the MCP endpoint."""
    base = MCP_URL.rsplit("/mcp", 1)[0]
    head = {"x-requested-with": "web-search-ui", **(headers or {})}
    if TOKEN:
        head["Authorization"] = f"Bearer {TOKEN}"
    request = urllib.request.Request(base + "/ui/api/" + path, data, head, method="POST" if data is not None else "GET")
    try:
        return urllib.request.urlopen(request, timeout=300)
    except urllib.error.HTTPError as error:
        die(f"the server said {error.code}: {error.read().decode(errors='replace')[:200]}")
    except OSError as error:
        die(f"cannot reach the search server at {base}: {error}")


def _remote() -> bool:
    host = urllib.parse.urlparse(MCP_URL).hostname or ""
    return host not in ("127.0.0.1", "localhost", "::1")


def send_file(path: str) -> str:
    """A file on this computer, sent to the server for a form upload; returns its name there (files/NAME)."""
    local = Path(path).expanduser()
    data = local.read_bytes()
    reply = json.loads(_ui("files", data, {"x-file-name": urllib.parse.quote(local.name),
                                           "Content-Type": "application/octet-stream"}).read())
    return reply["saved"]


def send_uploads(args: dict) -> None:
    """The server can't read this account's files: what an upload names here is sent first, also inside a batch."""
    for step in [args, *(args.get("steps") or [])]:
        path = str(step.get("path") or "")
        if step.get("action") == "upload" and path and Path(path).expanduser().is_file():
            step["path"] = send_file(path)


def picture(where: str) -> str:
    """A picture on this computer as a data: link, so the server needs no access to this disk; a web link stays as it is."""
    local = Path(where).expanduser()
    if re.match(r"https?://|data:", where) or not where:
        return where
    if not local.is_file():
        die(f"no file {where}")
    if local.stat().st_size > 15_000_000:
        die(f"{where} is over 15 MB: make a smaller copy first")
    return "data:image/any;base64," + base64.b64encode(local.read_bytes()).decode()


def files(rest: list[str]) -> None:
    """ws files: list your files on the server; ws files get NAME [DEST]: copy one here; ws files put PATH: send one."""
    if rest[:1] == ["put"] and len(rest) == 2:
        if not Path(rest[1]).expanduser().is_file():
            die(f"no file {rest[1]}")
        print(f"sent: {send_file(rest[1])}")
        return
    if not rest:
        rows = json.loads(_ui("files").read())
        print("\n".join(f"{r['name']}  ({r['bytes']:,} bytes)" for r in rows) or "No files on the server yet.")
        return
    if rest[0] != "get" or len(rest) < 2:
        die("usage: ws files | ws files get NAME [DEST_FOLDER] | ws files put PATH")
    dest = Path(rest[2] if len(rest) > 2 else ".").expanduser() / Path(rest[1]).name
    with _ui("files?name=" + urllib.parse.quote(rest[1])) as response, open(dest, "wb") as out:
        out.write(response.read())
    print(f"saved {dest.resolve()}")

_BROWSERS = (("chrome", "Google/Chrome", "google-chrome", "Google/Chrome/User Data"),
             ("chromium", "Chromium", "chromium", "Chromium/User Data"),
             ("brave", "BraveSoftware/Brave-Browser", "BraveSoftware/Brave-Browser", "BraveSoftware/Brave-Browser/User Data"),
             ("edge", "Microsoft Edge", "microsoft-edge", "Microsoft/Edge/User Data"))


def _browser_dirs() -> list:
    """(browser, user-data folder) for each Chromium browser installed on this computer."""
    home = Path.home()
    found = []
    for name, mac, linux, windows in _BROWSERS:
        if sys.platform == "darwin":
            base = home / "Library/Application Support" / mac
        elif os.name == "nt":
            base = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData/Local"))) / windows
        else:
            base = home / ".config" / linux
        if base.is_dir():
            found.append((name, base))
    return found


def _slim_history(source: Path, days: int) -> bytes:
    """A small copy of Chrome's History: the urls table only (address, title, visits, last visit), the last `days`."""
    import shutil
    import sqlite3
    import tempfile
    import time

    work = Path(tempfile.mkdtemp(prefix="ws-hist-"))
    try:
        for suffix in ("", "-wal", "-journal"):  # Chrome keeps it open: read a copy
            if Path(str(source) + suffix).exists():
                shutil.copy2(str(source) + suffix, str(work / ("History" + suffix)))
        cutoff = int((time.time() - days * 86400 + 11644473600) * 1_000_000)
        out = work / "slim.sqlite"
        db = sqlite3.connect(str(out))
        db.execute("ATTACH DATABASE ? AS src", (str(work / "History"),))
        db.execute("CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT, visit_count INTEGER, "
                   "typed_count INTEGER, last_visit_time INTEGER, hidden INTEGER)")
        db.execute("INSERT INTO urls SELECT id, url, title, visit_count, typed_count, last_visit_time, hidden "
                   "FROM src.urls WHERE last_visit_time >= ? AND hidden = 0", (cutoff,))
        db.commit()
        db.execute("DETACH DATABASE src")
        db.execute("VACUUM")
        db.close()
        return out.read_bytes()
    finally:
        shutil.rmtree(str(work), ignore_errors=True)


def history(rest: list) -> None:
    """ws history push [--days 365]: this computer's Chrome history and bookmarks, to your profile on the server."""
    import gzip

    if rest[:1] != ["push"]:
        die("usage: ws history push [--days 365]   (sends your Chrome history and bookmarks to your server profile)")
    if not _remote():
        die("this server runs on this computer and reads its Chrome directly; nothing to push")
    words, options = parse(rest[1:], {"--days": "days"})
    days = int(options.get("days", "365")) if str(options.get("days", "365")).isdigit() else die("--days needs a number")
    sent = 0
    for browser, base in _browser_dirs():
        try:
            names = json.loads((base / "Local State").read_text(encoding="utf-8"))["profile"]["info_cache"]
        except (OSError, ValueError, KeyError):
            names = {}
        for folder in sorted(p for p in base.iterdir() if p.is_dir() and (p / "History").exists()):
            label = (browser if browser != "chrome" else "") + "-" + (names.get(folder.name, {}).get("name") or folder.name)
            label = re.sub(r"[^a-z0-9-]+", "-", label.lower()).strip("-")
            parts = []
            for kind, data in (("history", _slim_history(folder / "History", days)),
                               ("bookmarks", (folder / "Bookmarks").read_bytes() if (folder / "Bookmarks").exists() else b"")):
                if not data:
                    continue
                reply = json.loads(_ui("history", gzip.compress(data), {
                    "x-chrome-profile": label, "x-kind": kind, "Content-Type": "application/octet-stream"}).read())
                parts.append(f"{reply.get('pages', 0):,} pages" if kind == "history" else "bookmarks")
            print(f"{browser} {folder.name} -> {label}: " + ", ".join(parts))
            sent += 1
    print(f"sent {sent} browser profile(s); your agents read them with ws personal '{{\"source\":\"chrome_history\"}}'"
          if sent else "no Chrome, Chromium, Brave or Edge history found on this computer")

def save_image(data: str, mime: str) -> Path:
    """A base64 image from the server, written to WS_OUT_DIR (never overwriting another call's file)."""
    import base64
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    ext = {"image/jpeg": "jpg", "image/webp": "webp", "image/gif": "gif"}.get(mime, "png")
    number = len(list(OUT_DIR.glob("img-*"))) + 1
    while True:
        path = OUT_DIR / f"img-{number:04d}.{ext}"
        try:
            with open(path, "xb") as out:
                out.write(base64.b64decode(data))
            return path.resolve()
        except FileExistsError:
            number += 1


_POINTERS = (  # the server's tips name MCP calls; in a shell the same thing is a ws command
    (re.compile(r'jobs_search\(url=[^)]*\)'), "ws jobs --url LINK"),
    (re.compile(r'jobs_search\(query[^)]*\)'), 'ws jobs "ROLE" --in PLACE --days 1'),
    (re.compile(r'prices\(query=[^)]*\)'), 'ws prices "MODEL"'),
    (re.compile(r'reviews\(kind="([^"|]+)[^)]*\)'), r'ws reviews \1 "NAME"'),
    (re.compile(r'live_data\([^)]*\)'), "ws live KIND QUERY"),
    (re.compile(r'knowledge_search\([^)]*\)'), 'ws knowledge "QUERY" --sites a,b'),
)


_TOOL_NAMES = ("web_search", "news_search", "image_search", "reverse_image_search", "knowledge_search", "live_data", "reviews", "jobs_search",
               "paper_search", "paper_fetch", "fetch_page", "crawl_site", "page_history", "social_fetch", "deep_research",
               "media_search", "server_status", "download", "transcript", "prices", "watch", "setup", "personal",
               "telegram_files", "browser", "site_api")
_CALL = re.compile(r"(?<![\w.$])(?<!def )(" + "|".join(_TOOL_NAMES) + r")\(([^()\n]+)\)")
_FENCE = re.compile(r"--- page text ---.*?--- end page text ---", re.S)  # a page's own words are never rewritten
_BROWSE_FLAGS = {"text": "--find", "start": "--start", "query": "-q"}
_BROWSE_BOOLS = {"enter": "--enter", "slowly": "--slowly", "annotate": "--annotate", "full": "--full", "force": "--force",
                 "new_tab": "--new-tab", "all": "--all", "isolated": "--isolated"}


def _split_top(inner: str) -> list[str]:
    """'a=1, b=[2, 3], c="x, y"' -> ['a=1', 'b=[2, 3]', 'c="x, y"']"""
    parts, depth, quote, cur = [], 0, "", ""
    for ch in inner:
        if quote:
            quote = "" if ch == quote else quote
        elif ch in "'\"":
            quote = ch
        elif ch in "[{":
            depth += 1
        elif ch in "]}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(cur.strip())
            cur = ""
            continue
        cur += ch
    return [x for x in [*parts, cur.strip()] if x]


def _loose_args(inner: str) -> dict | None:
    """The k=v list of a tip like setup(action='connect', source=ID); None when it isn't one."""
    args = {}
    for part in _split_top(inner):
        key, eq, value = part.partition("=")
        key, value = key.strip(), value.strip()
        if not re.fullmatch(r"[a-z_]+", key):
            return None
        if not eq or value in ("...", "…"):
            args[key] = key.upper()  # a placeholder the agent fills in
        elif value in ("[...]", "[…]"):
            args[key] = ["..."]
        elif value[:1] in "'\"" and value[-1:] == value[:1]:
            args[key] = value[1:-1]
        elif value in ("True", "true", "False", "false"):
            args[key] = value.lower() == "true"
        elif re.fullmatch(r"-?\d+", value):
            args[key] = int(value)
        else:
            try:
                args[key] = json.loads(value.replace("'", '"'))
            except ValueError:
                args[key] = value  # ID, N, URL, <model>: kept as written
    return args or None


def _shell(word) -> str:
    word = str(word)
    return word if re.fullmatch(r"[\w./:@%+=,-]+", word) else '"' + word.replace('"', '\\"') + '"'


def _as_api(args: dict) -> str:
    """site_api(action='call', name='a.com/search', args={"q": "x"}) -> ws api call a.com/search q=x"""
    words = ["ws api", args.pop("action", "list"), *([_shell(args.pop("name"))] if "name" in args else []), *([_shell(args.pop("url"))] if "url" in args else [])]
    words += [_shell(f"{k}={v}") for k, v in (args.pop("args", None) or {}).items()]
    for key, value in args.items():
        if key in ("test", "params") and isinstance(value, dict):
            words += [w for k, v in value.items() for w in (f"--{key.rstrip('s')}", _shell(f"{k}={v}"))]
        elif isinstance(value, list):
            words += [w for v in value for w in (f"--{key}", _shell(v))]
        else:
            words += [f"--{key}", _shell(json.dumps(value) if isinstance(value, dict) else value)]
    return " ".join(words)


def _as_ws(match: re.Match) -> str:
    tool, args = match.group(1), _loose_args(match.group(2))
    if args is None:
        return match.group(0)
    browse_of = {action: sub for sub, (_, _, action) in reversed(list(BROWSE.items()))}  # screenshot -> shot
    if tool == "site_api":
        return _as_api(args)
    if tool == "browser" and args.get("action") in browse_of:
        sub = browse_of[args.pop("action")]
        names, words = BROWSE[sub][1], [sub]
        for name in names:
            if name in args:
                words.append(_shell(args.pop(name)))
        for key in list(args):
            if key in _BROWSE_FLAGS and not isinstance(args[key], bool):
                words += [_BROWSE_FLAGS[key], _shell(args.pop(key))]
            elif key in _BROWSE_BOOLS and args[key] is True:
                words.append(_BROWSE_BOOLS[key])
                args.pop(key)
        if not args:
            return "ws browse " + " ".join(words)
        args = {"action": BROWSE[sub][2], **args}
    blob = json.dumps(args, ensure_ascii=False).replace("'", "'\\''")
    prefix = "ws " if "_" in tool or tool in TOOL_WORDS else "ws call "
    return f"{prefix}{tool} '{blob}'"


def _rewrite(text: str) -> str:
    for pattern, command in _POINTERS:
        text = pattern.sub(command, text)
    text = _CALL.sub(_as_ws, text)
    text = re.sub(r"(?<![\w.])find\(need\)", 'ws find "NEED"', text)
    return re.sub(r"(?<![\w.])call\(tool, args\)", "ws call TOOL '{JSON}'", text)


def shell_words(text: str) -> str:
    """The text with the server's MCP-style pointers ("Tip: jobs_search(url=...)", "browser(action='state')") written
    as ws commands. Page text between the server's fences is left exactly as the page had it."""
    out, last = [], 0
    for fence in _FENCE.finditer(text):
        out += [_rewrite(text[last:fence.start()]), fence.group(0)]
        last = fence.end()
    return "".join(out) + _rewrite(text[last:])


def print_capped(text: str):
    """Print text; if too long print the head plus one notice line and save everything to a file."""
    text = shell_words(text)
    if len(text) <= MAX_CHARS:
        print(text)
        return
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    number = len(list(OUT_DIR.glob("*.txt"))) + 1
    while True:  # mode "x" fails if the file exists, so two parallel calls never share a name
        path = OUT_DIR / f"{number:04d}.txt"
        try:
            with open(path, "x") as out:
                out.write(text)
            break
        except FileExistsError:
            number += 1
    print(text[:MAX_CHARS])
    print(f"[full output: {len(text)} chars saved to {path} — explore with grep -n, sed -n 'A,Bp', head/tail]")


def parse(argv: list[str], flags: dict[str, str]) -> tuple[list[str], dict]:
    """Split argv into positional words and --flags. flags maps a flag (or alias) to its option name."""
    words, options, i = [], {}, 0
    while i < len(argv):
        arg = argv[i]
        if arg in flags:
            if i + 1 >= len(argv):
                die(f"{arg} needs a value")
            options[flags[arg]] = argv[i + 1]
            i += 2
        else:
            words.append(arg)
            i += 1
    return words, options


def budget() -> int:
    """max_chars to ask the MCP for, leaving room for its header, fences and paging line, so
    ordinary results fit under WS_MAX_CHARS and the overflow-to-file rule is for real outliers."""
    return max(1000, MAX_CHARS - 250)


def as_int(options: dict, key: str):
    if key in options:
        try:
            options[key] = int(options[key])
        except ValueError:
            die(f"{key} must be a number, got {options[key]!r}")


TOOL_OF = {"search": "web_search", "fetch": "fetch_page", "news": "news_search", "papers": "paper_search",
           "paper-fetch": "paper_fetch", "knowledge": "knowledge_search", "live": "live_data", "reviews": "reviews",
           "social": "social_fetch", "media": "media_search", "youtube": "transcript", "transcript": "transcript",
           "download": "download", "prices": "prices", "jobs": "jobs_search", "deep": "deep_research",
           "browse": "browser", "images": "image_search", "reverse-image": "reverse_image_search", "api": "site_api"}  # `ws help search` shows web_search's card
WINDOWED = {"web_search", "fetch_page", "paper_fetch"}  # tools with a max_chars argument
# ws browse SUBCOMMAND ...: the browser tools; the words after the subcommand fill these arguments in order
# `ws browse SUBCOMMAND ...`: every action of the merged browser tool; words fill arguments in order
BROWSE = {"open": ("browser", ["url"], "open"), "state": ("browser", [], "state"),
          "read": ("browser", [], "read"), "click": ("browser", ["ref"], "click"),
          "type": ("browser", ["ref", "text"], "type"), "select": ("browser", ["ref", "value"], "select"),
          "options": ("browser", ["ref"], "options"), "press": ("browser", ["key"], "press"),
          "hover": ("browser", ["ref"], "hover"), "drag": ("browser", ["ref", "to"], "drag"),
          "scroll": ("browser", ["amount"], "scroll"), "wait": ("browser", ["what", "value"], "wait"),
          "back": ("browser", [], "back"), "forward": ("browser", [], "forward"), "reload": ("browser", [], "reload"),
          "tabs": ("browser", [], "tabs"), "new-tab": ("browser", ["url"], "new_tab"),
          "switch": ("browser", ["value"], "switch_tab"), "close-tab": ("browser", ["value"], "close_tab"),
          "dialog": ("browser", ["value"], "dialog"), "network": ("browser", ["text"], "network"),
          "request": ("browser", ["value"], "request"), "console": ("browser", ["value"], "console"),
          "eval": ("browser", ["code"], "eval"), "cdp": ("browser", ["value", "code"], "cdp"),
          "inject": ("browser", ["code"], "inject"), "rewrite": ("browser", ["code"], "rewrite"), "shot": ("browser", [], "screenshot"), "screenshot": ("browser", [], "screenshot"),
          "pdf": ("browser", [], "pdf"), "device": ("browser", ["value"], "device"),
          "solve": ("browser", [], "solve"), "login": ("browser", ["value"], "login"),
          "block": ("browser", ["value"], "block"), "emulate": ("browser", ["value"], "emulate"),
          "handoff": ("browser", ["text"], "handoff"),
          "logins": ("browser", [], "logins"), "close": ("browser", [], "close"),
          "downloads": ("browser", [], "downloads"), "upload": ("browser", ["ref", "path"], "upload"),
          "procedure": ("browser", ["value", "code"], "procedure"), "help": ("browser", [], "help")}
# forms and batch take lists of objects: ws call browser '{"action": "form", "fields": [...]}'


BROWSE_HELP = """ws browse open URL | state [--find WORD | -q TOPIC] | read [-q QUERY] | click REF [--new-tab] [--force] | hover REF | X Y
  | type REF TEXT [--enter] [--slowly] | select REF VALUE | options REF | drag REF TO | press KEY
  | scroll [PIXELS|-q TEXT] | wait load|ms|text|selector [VALUE] | back | forward | reload
  | tabs | new-tab URL [--isolated] | switch T | close-tab [T] | dialog accept|dismiss | network [--all] | request N
  | block [ads images media fonts HOST|off] | emulate "tz=.. lang=.. geo=LAT,LON"|off | handoff "what the user does"
  | console [LEVEL] | eval CODE | cdp METHOD [JSON] | inject CODE|off | rewrite JSON|off | shot [--annotate|--full] | pdf | device mobile|desktop | solve
  | upload REF PATH | login [SITE] | logins | downloads | close | help     REF = the [number] from open/state.
  | procedure list | procedure "save NAME" ['{"params": {...}}'] | procedure "run NAME" ['{"param": "value"}'] | procedure "show NAME" | procedure start
Several fields at once, or several steps: ws call browser '{"action": "form", "fields": [{"ref": 3, "value": "Ada"}]}'
  or '{"action": "batch", "steps": [{"action": "type", "ref": 5, "text": "..."}, ...]}'. Close the tab when done."""


API_HELP = """ws api: use a site's page once, then get its data from the API behind it, without the browser. Reads only.
  ws api learn URL --want "TEXT ON THE PAGE" [--want "ITS PRICE"]   rank the page's requests by how much of the screen they hold
  ws api learn --want TEXT              the same for the page ws browse is on, after you searched or scrolled there
  ws api save NAME --request N --test q=OTHER   keep request N; OTHER proves it answers more than one question
       [--param VALUE=NAME]  another value of the request that callers may set
       [--fields '{"title": "path.in.row"}'] [--rows PATH] [--about "what it returns"]
  ws api NAME q=WORDS [-n 50] [--raw]   run it: one JSON object a line; -n reads more pages (NAME: search, or example.com/search)
  ws api | ws api show NAME | ws api check NAME | ws api remove NAME"""
API_ACTIONS = ("learn", "save", "call", "list", "show", "check", "remove")


def api_request(rest: list[str]) -> dict:
    """The site_api arguments of `ws api ...`."""
    def pair(text):
        key, eq, value = text.partition("=")
        return (key, value) if eq else die(f"expected NAME=VALUE, got {text!r}. Run: ws help api")
    rest = rest or ["list"]
    action, rest = (rest[0], rest[1:]) if rest[0] in API_ACTIONS else ("call", rest)
    args, words, i = {"action": action}, [], 0
    while i < len(rest):
        flag, i = rest[i], i + 1
        if flag == "--raw":
            args["raw"] = True
        elif flag in ("--want", "--test", "--param", "--request", "--fields", "--rows", "--about", "-n"):
            if i == len(rest):
                die(f"{flag} needs a value")
            value, i = rest[i], i + 1
            if flag == "--want":
                args.setdefault("want", []).append(value)
            elif flag in ("--test", "--param"):
                key, held = pair(value)
                args.setdefault("params" if flag == "--param" else "test", {})[key] = held
            elif flag == "--fields":
                args["fields"] = json.loads(value) if value.lstrip()[:1] in ("{", "[") else [f.strip() for f in value.split(",") if f.strip()]
            else:
                args["num_results" if flag == "-n" else flag[2:]] = value
        else:
            words.append(flag)
    if words:
        args["url" if action == "learn" else "name"] = words.pop(0)
    if action == "call":
        args.update(args=dict(pair(w) for w in words), max_chars=budget())
    elif words:
        die(f"unexpected {' '.join(words)!r}. Run: ws help api")
    if action not in ("learn", "list") and not args.get("name"):
        die("which one? Give its name. Run: ws help api")
    return args


TOOL_WORDS = {"download", "transcript", "prices", "watch", "setup", "personal", "browser", "find"}  # one-word tool names


def request_for(command: str, rest: list[str]) -> tuple[str, dict]:
    """Turn `ws COMMAND ...` into (tool name, arguments). Exits with a usage message when words are missing."""
    # A query may be given unquoted: "ws search how tall is Everest" works (words are joined).
    if command == "search":
        words, o = parse(rest, {"-n": "num_results", "--days": "recency", "--sites": "include_domains"})
        if "include_domains" in o:
            o["include_domains"] = [s.strip() for s in o["include_domains"].split(",") if s.strip()]
        tool, args, needed = "web_search", {"query": " ".join(words), "max_chars": budget(), **o}, bool(words)
    elif command == "fetch":
        words, o = parse(rest, {"--start": "start", "--query": "query", "-q": "query", "--method": "method",
                                "--as-of": "as_of", "--extract": "extract"})
        if len(words) > 1:  # an unquoted multi-word --query: the URL is the first word, the rest belongs to the query
            o["query"] = (o.get("query", "") + " " + " ".join(words[1:])).strip()
        tool, args, needed = "fetch_page", {"url": words[0] if words else "", "max_chars": budget(), **o}, bool(words)
    elif command == "news":
        words, o = parse(rest, {"-n": "num_results", "--days": "recency"})
        tool, args, needed = "news_search", {"query": " ".join(words), **o}, bool(words)
    elif command == "papers":
        words, o = parse(rest, {"-n": "num_results"})
        tool, args, needed = "paper_search", {"query": " ".join(words), **o}, bool(words)
    elif command == "paper-fetch":
        words, o = parse(rest, {"--start": "start"})
        tool, args, needed = "paper_fetch", {"ref": " ".join(words), "max_chars": budget(), **o}, bool(words)
    elif command == "knowledge":
        words, o = parse(rest, {"--sites": "sites", "-n": "num_results"})
        if "sites" in o:
            o["sites"] = [s.strip() for s in o["sites"].split(",") if s.strip()]
        tool, args, needed = "knowledge_search", {"query": " ".join(words), **o}, bool(words)
    elif command == "media":
        words, o = parse(rest, {"--category": "category", "-c": "category", "-n": "num_results",
                                "--platform": "platform", "--format": "format", "--sites": "sites", "--language": "language"})
        if "sites" in o:
            o["sites"] = [s.strip() for s in o["sites"].split(",") if s.strip()]
        if len(words) == 1 and os.path.isfile(words[0]):  # subtitles for a video file
            words = [os.path.abspath(words[0])]
        tool, args, needed = "media_search", {"query": " ".join(words), **o}, bool(words)
    elif command in ("live", "reviews"):
        words, o = parse(rest, {"-n": "num_results"} if command == "reviews" else {})
        tool = "live_data" if command == "live" else "reviews"
        args, needed = {"kind": words[0] if words else "", "query": " ".join(words[1:]), **o}, len(words) > 1
    elif command == "download":
        words, o = parse([w for w in rest if w not in ("--subtitles", "--playlist")],
                         {"--format": "format", "--dir": "save_dir", "--files": "files", "--language": "language"})
        o.update({name: True for name in ("subtitles", "playlist") if f"--{name}" in rest})
        tool, args, needed = "download", {"target": " ".join(words), **o}, bool(words)
    elif command == "images":
        words, o = parse(rest, {"-n": "num_results"})
        tool, args, needed = "image_search", {"query": " ".join(words), **o}, bool(words)
    elif command == "reverse-image":
        words, o = parse(rest, {"-n": "num_results", "--match": "match", "--sources": "sources"})
        if "sources" in o:
            o["sources"] = [s.strip() for s in o["sources"].split(",") if s.strip()]
        tool, args, needed = "reverse_image_search", {"image": picture(" ".join(words)), **o}, bool(words)
    elif command == "api":
        tool, args, needed = "site_api", api_request(rest), True
    elif command == "deep":
        words, o = parse(rest, {"--depth": "depth"})
        tool, args, needed = "deep_research", {"question": " ".join(words), **o}, bool(words)
    elif command in ("transcript", "youtube"):
        words, o = parse(rest, {"--episode": "episode", "--start": "start", "--lang": "lang"})
        tool, args, needed = "transcript", {"url": words[0] if words else "", **o}, bool(words)
    elif command == "prices":
        history = "--history" in rest
        words, o = parse([w for w in rest if w != "--history"], {"--country": "country"})
        tool, args, needed = "prices", {"query": " ".join(words), "history": history, **o}, bool(words)
    elif command == "jobs":  # ws jobs QUERY [--in PLACE] [--sources a,b] [--days N] [--sort relevance] | ws jobs --url JOB_URL [--follow]
        follow = "--follow" in rest
        words, o = parse([w for w in rest if w != "--follow"], {"--in": "location", "--location": "location", "--sources": "sources", "--days": "posted_within",
                                                                "-n": "num_results", "--url": "url", "--company": "company",
                                                                "--page": "page", "--start": "start", "--sort": "sort"})
        if "--interviews" in rest:
            words = [w for w in words if w != "--interviews"]
            o["interviews"] = True
        if "--salary" in rest:
            words = [w for w in words if w != "--salary"]
            o["salary"] = True
        if unknown := next((w for w in words if re.fullmatch(r"--?[a-z][a-z-]*", w)), ""):  # or it would be searched for as a word
            die(f"ws jobs has no {unknown}. It knows --in PLACE, --sources a,b, --days N, -n N, --page N, --sort relevance, --company NAME, --url URL [--follow], --salary, --interviews")
        if isinstance(o.get("sources"), str):
            o["sources"] = [x.strip() for x in o["sources"].split(",") if x.strip()]
        for key in ("posted_within", "page", "start"):
            if isinstance(o.get(key), str) and o[key].isdigit():
                o[key] = int(o[key])
        tool, args = "jobs_search", {"query": " ".join(words), **o, **({"follow": True} if follow else {})}
        needed = bool(words) or bool(o.get("url")) or bool(o.get("company"))
    elif command == "social":
        words, o = parse(rest, {"-n": "num_results", "--sort": "sort", "--window": "window"})
        tool, args, needed = "social_fetch", {"target": " ".join(words), **o}, bool(words)
    elif command == "tools":
        tool, args, needed = "find", {"need": "tools"}, True
    elif command == "find":
        words, o = parse(rest, {"-n": "num_results"})
        tool, args, needed = "find", {"need": " ".join(words), **o}, bool(words)
    elif command == "help":
        topic = " ".join(rest)
        tool, args, needed = "find", {"need": TOOL_OF.get(topic, topic)}, bool(rest)
    elif command == "call":
        if not rest:
            die("usage: ws call TOOL '{\"arg\": \"value\"}'")
        raw = " ".join(rest[1:]).strip() or "{}"
        try:
            args = json.loads(raw)
        except ValueError:
            die(f"the arguments must be one JSON object, e.g. ws call web_search '{{\"query\": \"x\"}}'. Got: {raw[:80]}")
        if not isinstance(args, dict):
            die("the arguments must be a JSON object, e.g. {\"query\": \"x\"}")
        tool, needed = rest[0], True
        if tool in WINDOWED:
            args.setdefault("max_chars", budget())
    elif command == "browse":
        if not rest or rest[0] not in BROWSE:
            die(f"usage: ws browse {'|'.join(BROWSE)} [words]. Run: ws help browse")
        words, o = parse(rest[1:], {"--find": "text", "--start": "start", "-q": "query"})
        tool, names, action = BROWSE[rest[0]]
        flags = {"--enter": "enter", "--slowly": "slowly", "--annotate": "annotate", "--full": "full", "--force": "force",
                 "--new-tab": "new_tab", "--all": "all", "--isolated": "isolated"}
        o.update({flags[w]: True for w in words if w in flags})
        words = [w for w in words if w not in flags]
        args = {"action": action, **{n: w for n, w in zip(names, words[:len(names)])}, **o}
        if action == "procedure":  # `ws browse procedure run apply-form '{"name": "Ada"}'`
            code = words[-1] if len(words) > 1 and words[-1].lstrip().startswith("{") else ""
            args = {"action": action, "value": " ".join(words[:-1] if code else words), **({"code": code} if code else {}), **o}
            words = []
        if len(words) > len(names) and names:  # unquoted text: the rest belongs to the last argument
            args[names[-1]] = " ".join(w for w in words[len(names) - 1:] if not w.startswith("--"))
        if len(words) > len(names) and not names:  # e.g. `ws browse read some question`: it is the query
            args["query"] = " ".join(words)
        if action == "click" and len(words) >= 2 and all(w.replace(".", "", 1).lstrip("-").isdigit() for w in words[:2]):
            args = {"action": "click", "x": float(words[0]), "y": float(words[1]), **o}
        if action == "hover" and len(words) == 2 and all(w.replace(".", "", 1).lstrip("-").isdigit() for w in words):
            args = {"action": "hover", "x": float(words[0]), "y": float(words[1])}
        for key in ("amount", "start", "timeout", "max_chars"):
            v = args.get(key)
            if isinstance(v, str) and v.lstrip("-").isdigit():
                args[key] = int(v)
        if isinstance(args.get("x"), str) or isinstance(args.get("y"), str):
            args["x"], args["y"] = float(args.get("x", 0)), float(args.get("y", 0))
        optional = {"scroll": {"amount"}, "login": {"value"}, "console": {"value"}, "network": {"text"},
                    "close_tab": {"value"}, "block": {"value"}, "cdp": {"code"}, "inject": {"code"},
                    "rewrite": {"code"}, "procedure": {"code"}}.get(action, set())
        if action == "scroll" and "query" in args:  # `ws browse scroll -q "phrase"` scrolls to the phrase
            args["text"] = args.pop("query")
        needed = all(n in args and args[n] != "" for n in names if n not in optional)
    elif re.fullmatch(r"[a-z][a-z0-9_]+", command) and "_" in command or command in TOOL_WORDS:
        # a tool's own name (ws server_status, ws crawl_site '{...}'): run it, as `ws call` would
        return request_for("call", [command, *rest])
    else:
        die(f"unknown command {command!r}. Run: ws --help")
    if not needed:
        die("missing argument. Run: ws --help")
    for key in ("num_results", "start"):
        as_int(args, key)
    return tool, args


def main():
    argv = sys.argv[1:]
    if not argv or argv[0] in ("-h", "--help") or argv == ["help"]:
        print(HELP)
        return
    if argv[:2] == ["help", "browse"]:
        print(BROWSE_HELP)
        return
    if argv[:2] == ["help", "api"]:
        print(API_HELP)
        return
    if argv[0] == "files":
        files(argv[1:])
        return
    if argv[0] == "history":
        history(argv[1:])
        return
    tool, args = request_for(argv[0], argv[1:])
    if tool == "browser" and (_remote() or TOKEN):  # another computer, or another account on this one (a token's own profile)
        send_uploads(args)
    text, is_error = call_tool(tool, args)
    print_capped(text)
    sys.exit(1 if is_error else 0)


if __name__ == "__main__":
    main()
