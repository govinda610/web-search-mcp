"""The logged-in agent Chrome (CHROME_CDP_URL, CHROME_PROFILE_DIR): start it if it is down, open
tabs in the background so they don't steal focus, and detect login walls. Read-only: callers
render and read pages, never post, like or follow."""
import asyncio
import contextlib
import fcntl
import json
import os
import random
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import weakref
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from urllib.parse import urlparse

import httpx

import hostenv
import profiles
import store

START_WAIT = 15 if sys.platform == "darwin" else 40  # seconds for a Chrome we started to open its debugging port
CONNECT_TIMEOUT = 30_000  # ms to attach over CDP: a Chrome with many tabs open takes up to ~25 s
PACE = (2.5, 5.0)  # seconds between page loads on one host: human-like, never a burst
_last_load: dict[str, float] = {}

# Paths that are a site's login screen rather than its content.
_LOGIN_PATH = re.compile(
    r"^/(login|log-in|signin|sign-in|sign_in|accounts/login|accounts/signin|i/flow/login|i/flow/signup"
    r"|uas/login|authwall|checkpoint|users/sign_in)\b", re.IGNORECASE)


class LoginRequired(Exception):
    """The site shows a login wall; a tab is left open at it for the user."""


def endpoint() -> str | None:
    """The calling profile's Chrome (profiles.py): the owner's is CHROME_CDP_URL, anyone else's a port of their own."""
    return profiles.chrome_url()


async def _up(url: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=2) as c:
            return (await c.get(url.rstrip("/") + "/json/version")).status_code == 200
    except httpx.HTTPError:
        return False


async def ensure_running() -> str:
    """The CDP endpoint, starting the agent Chrome first when it is down and CHROME_PROFILE_DIR is set (macOS:
    the Google Chrome app; Linux: Chrome or Chromium, in a window on a virtual display when there is no screen)."""
    url = endpoint()
    if not url:
        raise RuntimeError("No agent Chrome on this server (CHROME_CDP_URL is not set). The browser tool, logged-in "
                           "sites and Z-Library downloads need the machine that runs the logged-in Chrome: use its "
                           "web-search MCP (on the Mac: http://127.0.0.1:8765/mcp).")
    profiles.touch()
    if await _up(url):
        return url
    if profiles.is_owner(profiles.current()) and os.environ.get("CHROME_SERVICE") == "1":  # a service of its own runs it: two starters fight over one profile
        return await _wait_up(url, "its service (wsm-chrome) did not start it")
    profile = profiles.chrome_dir()
    if not profile:
        raise RuntimeError(f"Chrome is not reachable at {url} and CHROME_PROFILE_DIR is not set to start it")
    host = urlparse(url).hostname or ""
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError(f"Chrome is not reachable at {url} (remote, so not starting it)")
    port = urlparse(url).port or 9222
    if hostenv.IS_MAC:
        # -g: don't bring the new Chrome to the foreground
        subprocess.Popen([  # noqa: ASYNC220 - returns at once; open(1) detaches Chrome
            "open", "-gna", "Google Chrome", "--args", f"--user-data-dir={os.path.expanduser(profile)}",
                          f"--remote-debugging-port={port}", "--no-first-run", "--no-default-browser-check"],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:  # Linux: Chrome/Chromium in a window on a real or virtual display, logged to state/chrome.log
        binary = hostenv.chrome_binary()
        if not binary:
            raise RuntimeError("no Chrome or Chromium found: install one, or run `uv run playwright install chromium`, "
                               "or set CHROME_BIN")
        argv, env = await asyncio.to_thread(hostenv.chrome_command, binary, profile, port)
        with open(profiles.state_dir() / "chrome.log", "ab") as out:  # noqa: ASYNC230 - opened once, handed to Chrome
            subprocess.Popen(argv, env=env, stdout=out, stderr=out, stdin=subprocess.DEVNULL,  # noqa: ASYNC220, S603
                             start_new_session=True)
    return await _wait_up(url, f"started with profile {profile}, but the port did not open")


async def _wait_up(url: str, problem: str) -> str:
    end = time.monotonic() + START_WAIT
    while time.monotonic() < end:
        await asyncio.sleep(1)
        if await _up(url):
            return url
    raise RuntimeError(f"Chrome is not reachable at {url} after {START_WAIT}s: {problem}")


# ---- tab bookkeeping. Every tab this server opens is recorded (shared by every process using this Chrome) until
# it is gone, so a tab left behind by a timeout, a cancelled call or a dropped connection is closed by sweep()
# instead of piling up and eating memory.
# One file for every process sharing this Chrome (tests use their own state/ dir, so not under it).
TABS_FILE = Path(tempfile.gettempdir()) / "web-search-mcp" / "chrome-tabs.json"  # the owner's Chrome; others: _tabs_file()
TAB_MAX_AGE = 20 * 60  # a working tab open longer than this is stuck (the longest download waits about 7 min)
LOGIN_TAB_TTL = 30 * 60  # a login page left open for the user
IDLE_TAB_TTL = 15 * 60  # the browser tool's tab, unused this long
BLANK_GRACE = 60  # an untracked blank tab seen this long ago (and still blank) is an orphan
SWEEP_EVERY = 60
MAX_TABS = int(os.environ.get("CHROME_MAX_TABS", "6"))  # working tabs one process keeps open at once
_tab_slots = asyncio.Semaphore(MAX_TABS)
_tab_ids: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()  # page -> target id
_blank_seen: dict[str, float] = {}
_last_sweep: dict[str, float] = {}  # Chrome address -> last sweep


def _tabs_file() -> Path:
    """The calling profile's tab records: one file per Chrome, so one Chrome's sweep never sees another's tabs."""
    if profiles.is_owner(profiles.current()):
        return TABS_FILE
    return TABS_FILE.with_name(f"chrome-tabs-{urlparse(endpoint() or '').port}.json")


@contextmanager
def _tabs_locked():
    """The shared tab records, read and written under a file lock (tests and scripts share this Chrome)."""
    path = _tabs_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        records = store.load_json(path)
        yield records
        store.save_json(path, records)


def _record(target_id: str, kind: str) -> None:
    with _tabs_locked() as records:
        records[target_id] = {"pid": os.getpid(), "kind": kind, "touched": time.time()}


def mark(page, kind: str) -> None:
    """Set a tab's kind (login: left open for the user) and restart its clock; also call it on every use of a
    long-lived tab so the janitor sees it is still in use."""
    target_id = _tab_ids.get(page)
    if target_id:
        try:
            _record(target_id, kind)
        except OSError:
            pass


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def sweep(force: bool = False) -> list[str]:
    """Close the agent Chrome's leftover tabs: ones whose process is gone, stuck working tabs, login pages
    nobody used, the browser tool's idle tab, and orphaned blank tabs. Never the user's own tabs (they are
    not recorded), and never the last tab. Returns the URLs closed."""
    base = (endpoint() or "").rstrip("/")
    now = time.time()
    if not base or (not force and now - _last_sweep.get(base, 0) < SWEEP_EVERY):
        return []
    _last_sweep[base] = now
    try:
        async with httpx.AsyncClient(timeout=3) as c:
            pages = {t["id"]: t for t in (await c.get(f"{base}/json/list")).json() if t.get("type") == "page"}
    except Exception:  # noqa: BLE001 - Chrome not running: nothing to sweep
        return []
    doomed = []
    with _tabs_locked() as records:
        for target_id in [t for t in records if t not in pages]:
            del records[target_id]  # closed already
        for target_id, r in list(records.items()):
            limit = {"login": LOGIN_TAB_TTL, "actions": IDLE_TAB_TTL}.get(r.get("kind"), TAB_MAX_AGE)
            gone = r.get("kind") != "login" and not _pid_alive(int(r.get("pid", 0)))
            if gone or now - r.get("touched", 0) > limit:
                doomed.append(target_id)
                del records[target_id]
        for target_id, t in pages.items():
            if target_id in records or target_id in doomed or t.get("url") not in ("about:blank", ""):
                _blank_seen.pop(target_id, None)
                continue
            if now - _blank_seen.setdefault(target_id, now) > BLANK_GRACE:
                doomed.append(target_id)
    doomed = doomed[:max(0, len(pages) - 1)]  # a Chrome with no tab at all breaks the next connection
    closed = []
    async with httpx.AsyncClient(timeout=3) as c:
        for target_id in doomed:
            try:
                await c.get(f"{base}/json/close/{target_id}")
                closed.append(pages[target_id].get("url", ""))
                _blank_seen.pop(target_id, None)
            except Exception:  # noqa: BLE001, S110 - closed meanwhile
                pass
    return closed


async def stop(url: str) -> None:
    """Close a Chrome (Browser.close over its DevTools socket): its profile folder keeps the logins."""
    import websockets  # installed with playwright

    async with httpx.AsyncClient(timeout=3) as c:
        ws_url = (await c.get(f"{url.rstrip('/')}/json/version")).json()["webSocketDebuggerUrl"]
    async with websockets.connect(ws_url, max_size=None) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.recv(), 5)


async def sweep_forever() -> None:
    """The HTTP server's background janitor: every profile's leftover tabs; a profile's Chrome (never the owner's)
    unused for PROFILE_IDLE_MINUTES is closed, and starts again on its next use."""
    while True:
        await asyncio.sleep(SWEEP_EVERY)
        for name in profiles.names():
            mark = profiles.PROFILE.set(name)
            try:
                url = endpoint()
                if not url or not await _up(url):
                    continue
                if not profiles.is_owner(name) and profiles.idle_for(name) > profiles.IDLE_MINUTES * 60:
                    await stop(url)
                    continue
                await sweep(force=True)
            except Exception:  # noqa: BLE001, S110 - a bad sweep must not stop the next one
                pass
            finally:
                profiles.PROFILE.reset(mark)


async def _ensure_page(url: str) -> None:
    """A Mac Chrome with every window closed keeps running with no browser context, and playwright's
    connect_over_cdp then fails ("Browser context management is not supported"). Give it one blank tab."""
    import websockets  # installed with playwright

    base = url.rstrip("/")
    async with httpx.AsyncClient(timeout=5) as c:
        if any(t.get("type") == "page" for t in (await c.get(f"{base}/json/list")).json()):
            return
        ws_url = (await c.get(f"{base}/json/version")).json()["webSocketDebuggerUrl"]
    # A minimized window, so nothing comes to the front (/json/new would raise the window).
    async with websockets.connect(ws_url, max_size=None) as ws:
        await ws.send(json.dumps({"id": 1, "method": "Target.createTarget", "params": {
            "url": "about:blank", "newWindow": True, "background": True, "windowState": "minimized"}}))
        await asyncio.wait_for(ws.recv(), 5)


async def _attach(p, url: str):
    """Playwright attached to a Chrome that is somebody's own window. no_defaults: otherwise it forces the light theme on
    every open tab and sends the person's own downloads to its temp folder for as long as it is attached. What our
    tabs need of those defaults, they get on their own (_act_focused, Downloads)."""
    return await p.chromium.connect_over_cdp(url, timeout=CONNECT_TIMEOUT, no_defaults=True)


async def _act_focused(page) -> None:
    """Make one of our background tabs behave as if it were in front. Without it Chrome treats the tab as hidden: it
    stops drawing, scrolling hangs, and lists that load as they scroll stay short. Lasts as long as the connection."""
    cdp = await page.context.new_cdp_session(page)
    await cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})


@asynccontextmanager
async def browser():
    """A playwright connection to the agent Chrome. Leaving the block only disconnects."""
    from playwright.async_api import async_playwright

    url = await ensure_running()
    await _ensure_page(url)
    await sweep()
    async with async_playwright() as p:
        b = await _attach(p, url)
        try:
            yield b
        finally:
            await b.close()


async def connect():
    """A playwright connection that stays open until the caller stops it (browser() disconnects on exit).
    Returns (playwright, browser); call browser.close() then playwright.stop() when done."""
    from playwright.async_api import async_playwright

    url = await ensure_running()
    await _ensure_page(url)
    p = await async_playwright().start()
    try:
        return p, await _attach(p, url)
    except BaseException:
        await p.stop()
        raise


async def open_tab(b, url: str = "about:blank", kind: str = "work"):
    """A new tab opened in the background (context.new_page() raises the window; Target.createTarget
    with background=true does not), recorded so sweep() closes it if nobody else does."""
    ctx = b.contexts[0]
    session = await b.new_browser_cdp_session()
    marker = f"about:blank#wsm-{secrets.token_hex(6)}"  # tells our tab apart from one another caller opens meanwhile
    async with ctx.expect_page(lambda p: p.url == marker, timeout=30_000) as info:
        created = await session.send("Target.createTarget", {"url": marker, "background": True})
        try:
            _record(created["targetId"], kind)
        except (OSError, KeyError):
            pass
    page = await info.value
    _tab_ids[page] = created.get("targetId")
    await _act_focused(page)
    if url != "about:blank":
        await page.goto(url, wait_until="commit")
    return page


async def open_isolated(b, bcdp, context_id: str = ""):
    """A background tab in a browser context of its own: no cookies, logins or storage from the agent Chrome, and
    none carried back (browsing logged out, comparing prices, a clean session). Returns (page, context id); pass the
    id again for more tabs in the same clean context. The context goes with bcdp (disposeOnDetach)."""
    if not context_id:
        context_id = (await bcdp.send("Target.createBrowserContext", {"disposeOnDetach": True}))["browserContextId"]
    marker = f"about:blank#wsm-{secrets.token_hex(6)}"
    created = await bcdp.send("Target.createTarget", {"url": marker, "browserContextId": context_id, "background": True})
    try:
        _record(created["targetId"], "actions")
    except (OSError, KeyError):
        pass
    for _ in range(300):  # Playwright learns of the new context and page a moment later
        for ctx in b.contexts:
            for page in ctx.pages:
                if page.url == marker:
                    _tab_ids[page] = created.get("targetId")
                    await _act_focused(page)
                    return page, context_id
        await asyncio.sleep(0.1)
    raise RuntimeError("the isolated tab did not appear in Chrome")


def _their_folder() -> Path:
    """Where this Chrome saves the person's downloads."""
    kept = store.load_json(Path(os.path.expanduser(profiles.chrome_dir() or "")) / "Default" / "Preferences")
    named = kept.get("download", {}).get("default_directory") or kept.get("savefile", {}).get("default_directory")
    return Path(named) if named and Path(named).is_dir() else Path.home() / "Downloads"


_errands: set[asyncio.Task] = set()  # keeps the tasks that outlive a connection from being collected


class Downloads:
    """The downloads our tabs start in a Chrome a person uses too. Where Chrome saves is one setting for all its tabs, and
    the person may have it ask them each time, which would leave us waiting for their answer. So for the moments
    when one of our tabs may start a download (expect), files go to a folder of ours, and then the setting is theirs again.
    A file the person downloads in such a moment is moved to their own folder, under its name.

    tabs() gives our open tabs as {target id: their CDP session}. begun(download id, tab's target id, file name) is called
    when one of them starts a download, ended(download id, path or None) when it is saved or failed."""

    FOLDER = TABS_FILE.parent / "downloads"

    def __init__(self, tabs, begun, ended):
        self.tabs, self.begun, self.ended = tabs, begun, ended
        self.session = self.holding = None
        self.until = 0.0
        self.parent: dict[str, str] = {}  # a tab or cross-site frame -> the tab that opened it or holds it
        self.found: dict[str, asyncio.Task] = {}  # download id -> which of our tabs it belongs to (None: the person's)
        self.names: dict[str, str] = {}

    async def start(self, b) -> "Downloads":
        """Watch, for as long as b stays connected."""
        self.FOLDER.mkdir(parents=True, exist_ok=True)
        self.theirs = _their_folder()
        self.session = await b.new_browser_cdp_session()
        self.session.on("Target.targetCreated", self._on_target)
        self.session.on("Browser.downloadWillBegin", lambda e: self.found.setdefault(e["guid"], asyncio.ensure_future(self._claim(e))))
        self.session.on("Browser.downloadProgress", lambda e: e["state"] != "inProgress" and asyncio.ensure_future(self._finish(e)))
        await self.session.send("Target.setDiscoverTargets", {"discover": True})
        await self._save_to_ours(False)
        return self

    async def _save_to_ours(self, ours: bool) -> None:
        where = {"behavior": "allowAndName", "downloadPath": str(self.FOLDER)} if ours else {"behavior": "default"}
        await self.session.send("Browser.setDownloadBehavior", {**where, "eventsEnabled": True})

    async def expect(self, seconds: float = 30) -> None:
        """One of our tabs may start a download within these seconds."""
        self.until = time.monotonic() + seconds
        if not self.holding or self.holding.done():
            await self._save_to_ours(True)
            self.holding = asyncio.create_task(self._hold())

    async def _hold(self) -> None:
        with contextlib.suppress(Exception):  # Chrome or the connection went away: the setting went with it
            while time.monotonic() < self.until:
                await asyncio.sleep(1)
                await self._save_to_ours(True)  # another program that detaches from this Chrome resets it
            await self._save_to_ours(False)

    def _on_target(self, e: dict) -> None:
        info = e["targetInfo"]
        if up := info.get("openerId") or info.get("parentFrameId"):
            self.parent[info["targetId"]] = up
            store.trim(self.parent, 500)

    async def _claim(self, e: dict) -> bool:
        self.names[e["guid"]] = name = e.get("suggestedFilename") or "download"
        if tab := await self._owner(e["frameId"]):
            self.begun(e["guid"], tab, name)
        return bool(tab)

    async def _owner(self, frame: str) -> str | None:
        ours, seen = self.tabs(), frame
        for _ in range(5):  # a link that opens a new tab only to download: follow it back to our tab
            if seen in ours:
                return seen
            seen = self.parent.get(seen, "")
        for tab, cdp in ours.items():
            with contextlib.suppress(Exception):  # the tab may close meanwhile
                if f'"{frame}"' in json.dumps((await cdp.send("Page.getFrameTree"))["frameTree"]):
                    return tab
        return None

    async def _finish(self, e: dict) -> None:
        task, name = self.found.pop(e["guid"], None), self.names.pop(e["guid"], "")
        path = Path(e["filePath"]) if e["state"] == "completed" and e.get("filePath") else None
        if not task:
            return
        if await task:
            self.ended(e["guid"], path)
        elif path:
            await self._give_back(e["guid"], name)

    async def _give_back(self, guid: str, name: str) -> None:
        """Move a download of the person's that Chrome is saving (or has saved) to our folder to theirs."""
        path = self.FOLDER / guid
        if name.endswith(".crx"):  # an extension Chrome is installing: it reads the file where it is
            return
        await asyncio.sleep(3)  # another agent's: that one moves it at once
        while not path.exists() and path.with_name(f"{guid}.crdownload").exists():
            await asyncio.sleep(2)
        if path.exists():
            target, n = self.theirs / Path(name).name, 1
            while target.exists():
                target, n = self.theirs / f"{Path(name).stem} ({n}){Path(name).suffix}", n + 1
            await asyncio.to_thread(shutil.move, path, target)

    async def cancel(self, guids) -> None:
        for guid in guids:
            with contextlib.suppress(Exception):  # finished meanwhile
                await self.session.send("Browser.cancelDownload", {"guid": guid})

    async def stop(self) -> None:
        if self.holding:
            self.holding.cancel()
        for guid, task in self.found.items():
            if task.done() and not task.cancelled() and not task.result():  # the person's, still under way: see it home
                job = asyncio.create_task(self._give_back(guid, self.names[guid]))
                _errands.add(job)
                job.add_done_callback(_errands.discard)
        with contextlib.suppress(Exception):
            await self.session.detach()  # Chrome's setting goes back with it


async def save_download(page, url: str, save_to: Path, timeout: float = 300) -> str:
    """Start a download from one of our tabs (with that page's cookies) and move the file to save_to. Returns the file's
    own name."""
    names: dict[str, str] = {}
    done = asyncio.get_running_loop().create_future()

    def begun(guid: str, _tab: str, name: str) -> None:
        names[guid] = name
        downloads.until = 0  # Chrome has its place for this one: the setting can go back

    def ended(guid: str, path: Path | None) -> None:
        if not done.done():
            done.set_result((names[guid], path))
    cdp = await page.context.new_cdp_session(page)
    downloads = await Downloads(lambda: {_tab_ids[page]: cdp}, begun, ended).start(page.context.browser)
    try:
        await downloads.expect(timeout)
        await page.evaluate("u => { location.href = u; }", url)
        name, path = await asyncio.wait_for(done, timeout)
    except TimeoutError as e:
        raise RuntimeError(f"no file after {timeout:.0f}s ({'the download did not finish' if names else 'it never started'})") from e
    finally:
        if not done.done() or done.cancelled():
            await downloads.cancel(names)
        await downloads.stop()
    if not path:
        raise RuntimeError(f"Chrome could not finish the download of {name}")
    await asyncio.to_thread(shutil.move, path, save_to)
    return name


@asynccontextmanager
async def clean_session(url: str, timeout: int = 45, settle: float = 5):
    """A background tab loaded at url in a clean browser context of the agent Chrome: no cookies or login. The user's own
    session is untouched and the context is thrown away afterwards."""
    await pace(urlparse(url).hostname or "")
    async with _tab_slots, browser() as b:
        bcdp = await b.new_browser_cdp_session()
        try:
            page, context_id = await open_isolated(b, bcdp)
            try:
                await goto(page, url, timeout)
                await asyncio.sleep(settle)
                await dismiss_consent(page)
                yield page
            finally:
                with contextlib.suppress(Exception):
                    await page.close()
                with contextlib.suppress(Exception):
                    await bcdp.send("Target.disposeBrowserContext", {"browserContextId": context_id})
        finally:
            with contextlib.suppress(Exception):
                await bcdp.detach()


async def render_clean(url: str, js: str, timeout: int = 45, settle: float = 5, scrolls: int = 0) -> str:
    """What `js` returns on `url` read in a clean context (clean_session). For a site whose signed-in pages stop doing
    what is needed (Naukri's premium layout ignores the search words)."""
    async with clean_session(url, timeout, settle) as page:
        for _ in range(scrolls):
            await page.mouse.wheel(0, random.randint(1400, 2200))
            await asyncio.sleep(random.uniform(1.2, 2.6))
        return await page.evaluate(js)


async def pace(host: str) -> None:
    """Wait so loads on one host are a few seconds apart, with jitter. Each call reserves its slot at once (no
    lock held while sleeping), so waiting for one host never delays loads on another."""
    now = time.monotonic()
    slot = max(now, _last_load.get(host, 0) + random.uniform(*PACE)) if host in _last_load else now
    _last_load[host] = slot
    if slot > now:
        await asyncio.sleep(slot - now)


async def is_login_wall(page) -> bool:
    """A login URL, or a visible password field on a page with little else on it."""
    u = urlparse(page.url)
    if _LOGIN_PATH.match(u.path or "/"):
        return True
    try:
        return await page.evaluate("""() => {
            const pw = [...document.querySelectorAll('input[type=password]')].some(e => e.offsetParent !== null);
            return pw && document.body.innerText.length < 1500;
        }""")
    except Exception:  # noqa: BLE001 - a page mid-navigation: treat as no wall and let the caller see the content
        return False


async def require_login_free(page, retry_hint: str) -> None:
    """Raise LoginRequired when page is a login wall: the tab stays open and is brought to the front
    so the user can log in there."""
    if not await is_login_wall(page):
        return
    hostname = urlparse(page.url).hostname or ""
    host = hostname.removeprefix("www.") or "this site"
    # One login tab per site: a repeat call reuses the tab already waiting for the user.
    waiting = [p for p in page.context.pages if p is not page and urlparse(p.url).hostname == hostname
               and _LOGIN_PATH.match(urlparse(p.url).path or "/")]
    if waiting:
        await page.close()
        page = waiting[0]
    mark(page, "login")  # kept open for the user, for LOGIN_TAB_TTL
    try:
        await page.bring_to_front()
    except Exception:  # noqa: BLE001, S110 - a tab that can't be raised is still open
        pass
    raise LoginRequired(f"Not logged in to {host}. A tab is open at its login page in the agent Chrome: ask the "
                        f"user to log in there, then {retry_hint}.")


async def goto(page, url: str, timeout: int = 20) -> None:
    """Load url in the tab. Only public addresses: this browser carries the user's logins, so it must never
    be steered at a service on this machine or network (the same check fetch_page applies)."""
    import fetch  # here, not at the top: fetch imports this module lazily too

    await fetch.check_url(url)
    await page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
    try:
        await page.wait_for_load_state("networkidle", timeout=5000)
    except Exception:  # noqa: BLE001, S110 - long-polling pages never go idle; content is fine
        pass


# Finds a cookie/consent banner (only inside a dialog or an element named for consent) and returns its button to press:
# "reject / necessary only" first, "accept / agree / ok" if there is nothing else. Never clicks outside such a container.
_CONSENT_JS = r"""() => {
  const boxes = [...document.querySelectorAll('[role=dialog],[aria-modal=true],[id*=consent i],[class*=consent i],[id*=cookie i],' +
    '[class*=cookie i],[id*=gdpr i],[class*=gdpr i],[id*=onetrust i],[class*=cmp i],[id*=privacy i],[class*=privacy-banner i]')]
    .filter(b => b.offsetParent !== null && /cookie|consent|privacy|gdpr/i.test(b.innerText || ''));
  const want = [/^(reject|decline|deny|refuse|disagree)( all| non-essential| optional)?/i, /(necessary|essential) (only|cookies)|only (necessary|essential)/i,
                /^(accept|allow|agree|ok|okay|got it|i agree|continue)( all| cookies)?\b/i];
  for (const re of want) for (const b of boxes) {
    const btn = [...b.querySelectorAll('button,[role=button],a')].find(x => x.offsetParent !== null && re.test((x.innerText || x.getAttribute('aria-label') || '').trim()));
    if (btn) { btn.click(); return (btn.innerText || '').trim().slice(0, 40); }
  }
  return ''; }"""


async def dismiss_consent(page) -> str:
    """Press the cookie banner's "reject"/"necessary only" button (else its accept) so the page behind it can be read.
    For page reads only: the browser tool never does this on its own. CONSENT_DISMISS=0 turns it off. Returns what was pressed."""
    if os.environ.get("CONSENT_DISMISS", "1") == "0":
        return ""
    try:
        pressed = await page.evaluate(_CONSENT_JS)
        if pressed:
            await asyncio.sleep(1.5)
        return pressed or ""
    except Exception:  # noqa: BLE001 - a page that won't run it is read as it is
        return ""


async def render(url: str, timeout: int = 20, retry_hint: str = "call again", settle: float = 1.5,
                 js: str = "", scrolls: int = 0):
    """Open url in a background tab and return (final_url, html, text). text is innerText, or the
    result of js when given; scrolls pages down that many times first (human-paced) to load more.
    A login wall raises LoginRequired and leaves the tab open; otherwise the tab is closed."""
    host = urlparse(url).hostname or ""
    await pace(host)
    async with _tab_slots, browser() as b:  # at most MAX_TABS working tabs at once
        page = await open_tab(b)
        try:
            await goto(page, url, timeout)
            await asyncio.sleep(settle)
            await dismiss_consent(page)
            await require_login_free(page, retry_hint)
            for _ in range(scrolls):
                await page.mouse.wheel(0, random.randint(1400, 2200))
                await asyncio.sleep(random.uniform(1.2, 2.6))
            text = await page.evaluate(js or "document.body ? document.body.innerText : ''")
            result = (page.url, await page.content(), text)
        except LoginRequired:
            raise  # the tab stays open for the user
        except BaseException:
            await page.close()
            raise
        await page.close()
        return result


@asynccontextmanager
async def session(url: str, retry_hint: str = "call again", settle: float = 1.5, timeout: int = 40):
    """A background tab loaded at url, login-checked, for callers that drive the DOM themselves.
    The tab closes on exit, except when a login wall was found (it stays open for the user)."""
    await pace(urlparse(url).hostname or "")
    async with _tab_slots, browser() as b:  # at most MAX_TABS working tabs at once
        page = await open_tab(b)
        try:
            await goto(page, url, timeout)
            await asyncio.sleep(settle)
            await require_login_free(page, retry_hint)
            yield page
        except LoginRequired:
            raise
        except BaseException:
            await page.close()
            raise
        await page.close()


if __name__ == "__main__":
    # `python chrome.py`: run the agent Chrome in the foreground, as a service would (deploy/linux/wsm-chrome.service):
    # CHROME_CDP_URL's port, CHROME_PROFILE_DIR, a window on $DISPLAY (or a virtual one), headless only without one.
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).with_name(".env"))
    binary = hostenv.chrome_binary()
    if not binary:
        raise SystemExit("no Chrome or Chromium found: run `uv run playwright install chromium` or set CHROME_BIN")
    argv, env = hostenv.chrome_command(binary, os.environ.get("CHROME_PROFILE_DIR") or "~/.web-search-chrome",
                                       urlparse(os.environ.get("CHROME_CDP_URL") or "http://127.0.0.1:9333").port or 9333)
    # One Chrome per profile. When one runs already (the server started it), a second would only open another empty window
    # in it and end, and the service would start the next: wait for the first to end instead.
    while asyncio.run(_up(os.environ.get("CHROME_CDP_URL") or "http://127.0.0.1:9333")):
        time.sleep(3)
    os.execvpe(argv[0], argv, env)  # noqa: S606 - becomes Chrome, so the service manager supervises it directly
