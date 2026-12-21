"""Gmail, Calendar and Drive, read-only, through Google's official Workspace CLI (gwscli, R-029 s2.3).

gwscli owns the OAuth tokens and the consent; we only run it as a subprocess. Rules:
- an allowlist of read commands; every send/delete/share/update command is unreachable from here;
- no shell, arguments as a list, `--flag=value`, ids validated; never --oauth_token, so no token is ever ours;
- gwscli pauses with an approval question when a read touches content from outside its approved list
  (external senders etc). The agent has no authority to answer it, so a native macOS Allow/Deny dialog
  asks the user, and only "Allow" feeds ALLOW_ONCE to gwscli;
- command names/flags are discovered by gwscli at run time and may change: a failure says so plainly."""
import asyncio
import contextlib
import json
import os
import re
import shutil
import sys
import time
from datetime import date, timedelta
from pathlib import Path

from personal import wrap

ALLOWED = {"gmail": {"search_threads", "get_thread"}, "calendar": {"list_events"},
           "drive": {"search_files", "read_file_content"}}
INSTALL = "curl -fsSL https://dl.google.com/workspace-cli/install.sh | bash   (installs to ~/.local/bin/gwscli)"
SETUP_URL = "https://console.cloud.google.com/auth/overview/personal?apis=ws,wsmcp,tasksmcp&clientType=desktop&isAgent=true"
ID = re.compile(r"[\w\-]{5,200}")
TIMEOUT = 60


class NeedsLogin(RuntimeError):
    """gwscli has no usable token for this service."""


def binary() -> str | None:
    found = shutil.which("gwscli") or str(Path("~/.local/bin/gwscli").expanduser())
    return found if os.access(found, os.X_OK) else None


def gws_env() -> dict:
    """gwscli's environment. Another profile's gwscli gets a home of its own (state/profiles/NAME/home), so its
    Google sign-in (~/.config/gws) is its own; the owner's is this account's."""
    import profiles

    env = {k: v for k, v in os.environ.items() if k in ("HOME", "PATH", "TMPDIR", "LANG")}
    if not profiles.is_owner():
        home = profiles.state_dir() / "home"
        (home / ".config").mkdir(parents=True, exist_ok=True)
        env |= {"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config")}
    return env


def _clean(text: str) -> str:
    """Drop gwscli's 'SYSTEM INSTRUCTION FOR AGENTS' lines and keep the tail: never repeat them to an agent."""
    keep = [ln for ln in text.splitlines() if ln.strip() and "SYSTEM INSTRUCTION" not in ln and not ln.startswith("Refreshing")]
    return " ".join(keep)[-300:]


async def _ask_user(text: str) -> bool:
    """Allow/Deny for gwscli's approval question: a native dialog on a Mac, the search page on a server."""
    import hostenv

    return await hostenv.ask_user(text, "Google read needs your approval")


def _json(out: str):
    """gwscli prints JSON, sometimes after an approval prompt that itself contains braces."""
    decoder = json.JSONDecoder()
    for m in re.finditer(r"^[\[{]", out, re.MULTILINE):
        try:
            return decoder.raw_decode(out[m.start():])[0]
        except ValueError:
            continue
    raise RuntimeError("gwscli returned no JSON: " + _clean(out))


async def run(service: str, command: str, **flags) -> dict:
    """One allowlisted read command -> parsed JSON."""
    if command not in ALLOWED.get(service, ()):
        raise PermissionError(f"{service} {command} is not a read-only command this server may run")
    exe = binary()
    if not exe:
        raise NeedsLogin(f"gwscli is not installed. Install: {INSTALL}")
    args = [exe, service, command, *[f"--{k}={v}" for k, v in flags.items() if v not in ("", None, False)]]
    env = gws_env()
    feed = b""
    for _ in range(3):
        proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.PIPE, env=env)
        out, err = await asyncio.wait_for(proc.communicate(feed), TIMEOUT)
        text, both = out.decode(errors="replace"), out.decode(errors="replace") + err.decode(errors="replace")
        if proc.returncode == 0 and "approval_choice" not in both:
            return _json(text)
        if "approval_choice" in both:
            question = both.split("SYSTEM INSTRUCTION")[0].strip()
            if not await _ask_user(question):
                raise RuntimeError("The user declined gwscli's approval question; nothing was read")
            feed = b"ALLOW_ONCE\n"
            continue
        if "no valid cached token" in both or "auth login" in both:
            raise NeedsLogin(f"{service} is not authorised. In a terminal: gwscli auth login {service} --bundle=readonly")
        if re.search(r"unknown (command|flag)|invalid argument", both, re.IGNORECASE):
            raise RuntimeError(f"gwscli's interface changed ({service} {command}): {_clean(both)}. Run `gwscli {service} --help`")
        raise RuntimeError(f"gwscli {service} {command} failed: {_clean(both)}")
    raise RuntimeError("gwscli kept asking for approval")


def _cap(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit] + f"\n[truncated: {len(text)} chars]"


def _line(m: dict) -> str:
    return f"{m.get('date', '')} · from {m.get('sender', '?')} · {m.get('subject', '(no subject)')} · {_cap(m.get('snippet', ''), 160)}"


async def gmail_search(query: str = "", limit: int = 10) -> str:
    """Threads matching a Gmail query (from:, subject:, newer_than:7d, has:attachment...), newest first."""
    data = await run("gmail", "search_threads", query=query, pageSize=max(1, min(limit, 50)))
    lines = [f"thread {t['id']} ({t.get('messageCount', 1)} msgs) · " + _line((t.get("messages") or [{}])[-1])
             for t in data.get("threads", [])]
    return wrap("google:gmail", "\n".join(lines) or "(no matching threads)")


async def gmail_thread(thread_id: str, max_chars: int = 8000) -> str:
    """Every message of one thread as plain text."""
    if not ID.fullmatch(thread_id):
        raise ValueError("thread_id looks wrong; use an id from personal(source='gmail', query=...)")
    data = await run("gmail", "get_thread", threadId=thread_id)
    parts = [f"{_line(m)}\nto: {', '.join(m.get('toRecipients', []))}\n{_cap(m.get('plaintextBody') or m.get('snippet', ''), max_chars)}"
             for m in data.get("messages", [])]
    return wrap("google:gmail", "\n\n".join(parts) or "(empty thread)")


async def calendar_events(start: str = "", end: str = "", query: str = "", limit: int = 25) -> str:
    """Events on the primary calendar between start and end (YYYY-MM-DD; default today to +7 days)."""
    first = date.fromisoformat(start) if start else date.today()
    last = date.fromisoformat(end) if end else first + timedelta(days=7)
    data = await run("calendar", "list_events", startTime=f"{first}T00:00:00", endTime=f"{last}T00:00:00",
                     fullText=query, orderBy="startTime", pageSize=max(1, min(limit, 100)))
    lines = []
    for e in data.get("events", []):
        when = (e.get("start") or {}).get("dateTime") or (e.get("start") or {}).get("date", "")
        lines.append(f"{when} → {(e.get('end') or {}).get('dateTime') or (e.get('end') or {}).get('date', '')} · "
                     f"{e.get('summary', '(no title)')} · {e.get('location', '')} · {_cap(e.get('description', ''), 200)}")
    return wrap("google:calendar", "\n".join(lines) or "(no events in that window)")


MIME = {"doc": "application/vnd.google-apps.document", "sheet": "application/vnd.google-apps.spreadsheet",
        "slides": "application/vnd.google-apps.presentation", "pdf": "application/pdf", "folder": "application/vnd.google-apps.folder"}


async def drive_search(query: str, kind: str = "", limit: int = 10) -> str:
    """Drive files whose title or text contains the words in query; kind = doc, sheet, slides, pdf or folder."""
    words = query.replace("\\", " ").replace("'", " ").strip()
    clauses = [f"fullText contains '{words}'"] + ([f"mimeType = '{MIME[kind]}'"] if kind in MIME else [])
    data = await run("drive", "search_files", query=" and ".join(clauses), pageSize=max(1, min(limit, 50)), excludeContentSnippets=True)
    lines = [f"{f.get('id')} · {f.get('title', '')} · {f.get('mimeType', '').split('.')[-1]} · modified {f.get('modifiedTime', '')[:10]} · {f.get('ownerName', '')}"
             for f in data.get("files", [])]
    return wrap("google:drive", "\n".join(lines) or "(no matching files)")


async def drive_read(file_id: str, max_chars: int = 12000) -> str:
    """A Doc, Sheet, Slides or PDF as text (comments not included)."""
    if not ID.fullmatch(file_id):
        raise ValueError("file_id looks wrong; use an id from personal(source='drive', query=...)")
    data = await run("drive", "read_file_content", fileId=file_id)
    return wrap("google:drive", f"title: {data.get('title', '')}\n{_cap(data.get('fileContent', ''), max_chars)}")


async def discover() -> list[str]:
    """Commands we rely on that this gwscli no longer lists (it discovers them at run time)."""
    missing = []
    for service, wanted in ALLOWED.items():
        proc = await asyncio.create_subprocess_exec(binary() or "gwscli", service, "--help", stdin=asyncio.subprocess.DEVNULL,
                                                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(proc.communicate(), 30)
        listed = set(re.findall(r"^\s{2}(\w+)\s", out.decode(errors="replace"), re.MULTILINE))
        missing += [f"{service} {c}" for c in wanted - listed]
    return missing


def connect_steps(missing: list[str] | None = None) -> str:
    """What the user does, once. We cannot do any of it: it needs their browser and their Google Cloud project."""
    return ("1. Install (once): " + INSTALL + "\n"
            f"2. Create a Desktop OAuth client: open {SETUP_URL} (personal-mode project; tick 'AI-powered agent'), "
            "download client_secret.json. If the consent screen is 'External', add your Google account under Test users.\n"
            "3. In your own terminal: gwscli auth setup --oauth_client_file=/path/to/client_secret.json   (answer Y)\n"
            "4. In your own terminal: gwscli auth login gmail --bundle=readonly ; gwscli auth login calendar --bundle=readonly ;"
            " gwscli auth login drive --bundle=readonly  (each prints a URL; open it, pick the account, allow)\n"
            "5. Check: gwscli auth status lists the granted scopes. Then run setup(action='test', source='google_account').\n"
            "Never run `auth login` from an agent: it blocks for ever. Reads from external senders pop up an Allow/Deny dialog.")


async def status() -> tuple[str, str]:
    """(status, detail) for the registry: needs_login until gwscli reports granted read scopes."""
    if not binary():
        return "needs_login", "gwscli not installed"
    proc = await asyncio.create_subprocess_exec(binary(), "auth", "status", stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                                env=gws_env())
    out, _ = await asyncio.wait_for(proc.communicate(), 20)
    scopes = re.findall(r"googleapis\.com/auth/([\w.\-]+)", out.decode(errors="replace"))
    ready = [s for s in ALLOWED if any(x.split(".")[0] == s or x.startswith(s) for x in scopes)]
    if not ready:
        return "needs_login", "gwscli has no granted scopes; run the login steps"
    todo = [s for s in ALLOWED if s not in ready]
    return "ready", f"read access: {', '.join(ready)}" + (f"; not yet authorised: {', '.join(todo)}" if todo else "")


# ---------------------------------------------------------------- connecting from a browser (any profile, any server)
# gwscli's login listens on 127.0.0.1:<random port> of THIS machine for Google's redirect. The person approves in
# their own agent Chrome, which runs here too, through the sign-in page (signin.py): no terminal, no SSH.

LOGIN_WAIT = 15 * 60  # seconds a started login waits for the person to approve
_logins: dict[str, dict] = {}  # profile -> {"proc", "url", "port", "started"}


def _config_dir() -> Path:
    env = gws_env()
    return Path(env.get("XDG_CONFIG_HOME") or Path(env["HOME"]) / ".config") / "gwscli"


def _client_file() -> Path | None:
    """A Desktop-app OAuth client the person sent with `ws files put client_secret.json`, if any."""
    import profiles

    folder = profiles.state_dir() / "files"
    for path in sorted(folder.glob("*.json")) if folder.exists() else []:
        try:
            if "installed" in json.loads(path.read_text()):
                return path
        except (OSError, ValueError):
            continue
    return None


def login_port() -> int | None:
    """The port the calling profile's running gwscli login listens on (the sign-in page may open it)."""
    import profiles

    run = _logins.get(profiles.current())
    return run["port"] if run and run["proc"].returncode is None else None


async def connect(public_url: str = "") -> dict:
    """Start Gmail/Calendar/Drive read access for the calling profile; never finishes it (the person approves).
    Returns {status, url, instructions}."""
    import profiles

    exe = binary() or shutil.which("gwscli")
    if not exe:
        return {"status": "needs_setup", "url": None, "instructions": f"gwscli is not installed on this server. {INSTALL}"}
    if sys.platform == "darwin" and not profiles.is_owner():  # macOS gwscli keeps tokens in the login Keychain, shared
        return {"status": "needs_setup", "url": None, "instructions": "A second person's Google sign-in needs the Linux "
                "server: on a Mac, gwscli keeps its tokens in the owner's Keychain."}
    signin = f"{public_url.rstrip('/')}/signin" if public_url else "the sign-in page (/signin)"
    new_client = _client_file()
    if new_client:  # register it (auth setup asks Y/N on stdin), then keep it out of the uploadable files
        proc = await asyncio.create_subprocess_exec(exe, "auth", "setup", f"--oauth_client_file={new_client}",
                                                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.STDOUT, env=gws_env())
        out, _ = await asyncio.wait_for(proc.communicate(b"y\n"), 60)
        if proc.returncode != 0:
            return {"status": "broken", "url": None, "instructions": f"that client file was refused: {_clean(out.decode(errors='replace'))}"}
        new_client.unlink(missing_ok=True)
    if not (_config_dir() / "client_credentials.json").exists():
        return {"status": "needs_setup", "url": SETUP_URL, "instructions": (
            "One-time: make a Google OAuth client (free). 1) Open the link signed in to your own Google account; "
            "accept the defaults (Desktop app, 'Use this client for an AI-powered agent' ticked) and create it. "
            "2) If it says the app is 'External' or in testing, add your own Gmail address under Audience > Test users. "
            "3) Download the client JSON. 4) Send it to the server: ws files put ~/Downloads/client_secret_....json "
            "5) Run this connect step again.")}
    name = profiles.current()
    run = _logins.get(name)
    if not run or run["proc"].returncode is not None or time.time() - run["started"] > LOGIN_WAIT:
        proc = await asyncio.create_subprocess_exec(
            "timeout", str(LOGIN_WAIT), exe, "auth", "login", *ALLOWED, "--bundle=readonly",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env=gws_env())
        url, port, seen = "", 0, ""
        end = time.monotonic() + 120  # gwscli takes ~20 s to print its link on a slow network
        while time.monotonic() < end and not url:
            line = await asyncio.wait_for(proc.stdout.readline(), max(1, end - time.monotonic()))
            if not line:
                break
            text = line.decode(errors="replace").strip()
            seen += text + " "
            if text.startswith("https://accounts.google.com/"):
                url = text
                port = int((re.search(r"127\.0\.0\.1%3A(\d+)", text) or re.search(r"localhost:(\d+)", text) or [0, 0])[1])
        if not url:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            return {"status": "broken", "url": None, "instructions": f"gwscli gave no sign-in link: {_clean(seen)}"}
        run = _logins[name] = {"proc": proc, "url": url, "port": port, "started": time.time()}
    import signin as signin_page

    await signin_page.show(run["url"])  # the consent page, in the person's own agent Chrome
    return {"status": "waiting_for_user", "url": signin, "instructions": (
        f"Open {signin} in your own browser: Google's page is there. Sign in with your Google account, allow read-only "
        "Gmail, Calendar and Drive (tick every box), and wait for 'authentication successful'. If Google says this "
        "browser is not secure: open the link below on your laptop instead, approve, then copy the address of the page "
        "that fails to load (it starts http://127.0.0.1) into the sign-in page's address box and press Open. "
        f"Then check: ws setup '{{\"action\":\"test\",\"source\":\"google_account\"}}'\nLink: {run['url']}")}
