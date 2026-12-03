"""The logged-in agent Chrome (CHROME_CDP_URL, CHROME_PROFILE_DIR): start it if it is down, open
tabs in the background so they don't steal focus, and detect login walls. Read-only: callers
render and read pages, never post, like or follow."""
import asyncio
import json
import os
import random
import re
import subprocess
import time
from contextlib import asynccontextmanager
from urllib.parse import urlparse

import httpx

START_WAIT = 15  # seconds to wait for a Chrome we just started to open its debugging port
PACE = (2.5, 5.0)  # seconds between page loads on one host: human-like, never a burst
_last_load: dict[str, float] = {}
_pace_lock = asyncio.Lock()

# Paths that are a site's login screen rather than its content.
_LOGIN_PATH = re.compile(
    r"^/(login|log-in|signin|sign-in|sign_in|accounts/login|accounts/signin|i/flow/login|i/flow/signup"
    r"|uas/login|authwall|checkpoint|users/sign_in)\b", re.IGNORECASE)


class LoginRequired(Exception):
    """The site shows a login wall; a tab is left open at it for the user."""


def endpoint() -> str | None:
    return os.environ.get("CHROME_CDP_URL") or None


async def _up(url: str) -> bool:
    try:
        async with httpx.AsyncClient(timeout=2) as c:
            return (await c.get(url.rstrip("/") + "/json/version")).status_code == 200
    except httpx.HTTPError:
        return False


async def ensure_running() -> str:
    """The CDP endpoint, starting the agent Chrome first when it is down and CHROME_PROFILE_DIR is set."""
    url = endpoint()
    if not url:
        raise RuntimeError("CHROME_CDP_URL not set")
    if await _up(url):
        return url
    profile = os.environ.get("CHROME_PROFILE_DIR")
    if not profile:
        raise RuntimeError(f"Chrome is not reachable at {url} and CHROME_PROFILE_DIR is not set to start it")
    host = urlparse(url).hostname or ""
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise RuntimeError(f"Chrome is not reachable at {url} (remote, so not starting it)")
    port = urlparse(url).port or 9222
    # -g: don't bring the new Chrome to the foreground
    subprocess.Popen([  # noqa: ASYNC220 - returns at once; open(1) detaches Chrome
        "open", "-gna", "Google Chrome", "--args", f"--user-data-dir={os.path.expanduser(profile)}",
                      f"--remote-debugging-port={port}", "--no-first-run", "--no-default-browser-check"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    end = time.monotonic() + START_WAIT
    while time.monotonic() < end:
        await asyncio.sleep(1)
        if await _up(url):
            return url
    raise RuntimeError(f"started Chrome with profile {profile} but port {port} did not open within {START_WAIT}s")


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


@asynccontextmanager
async def browser():
    """A playwright connection to the agent Chrome. Leaving the block only disconnects."""
    from playwright.async_api import async_playwright

    url = await ensure_running()
    await _ensure_page(url)
    async with async_playwright() as p:
        b = await p.chromium.connect_over_cdp(url, timeout=5000)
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
        return p, await p.chromium.connect_over_cdp(url, timeout=5000)
    except BaseException:
        await p.stop()
        raise


async def open_tab(b, url: str = "about:blank"):
    """A new tab opened in the background (context.new_page() raises the window; Target.createTarget
    with background=true does not)."""
    ctx = b.contexts[0]
    session = await b.new_browser_cdp_session()
    async with ctx.expect_page() as info:
        await session.send("Target.createTarget", {"url": url, "background": True})
    return await info.value


async def pace(host: str) -> None:
    """Wait so loads on one host are a few seconds apart, with jitter."""
    async with _pace_lock:
        wait = _last_load.get(host, 0) + random.uniform(*PACE) - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        _last_load[host] = time.monotonic()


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
    try:
        await page.bring_to_front()
    except Exception:  # noqa: BLE001, S110 - a tab that can't be raised is still open
        pass
    raise LoginRequired(f"Not logged in to {host}. A tab is open at its login page in the agent Chrome: ask the "
                        f"user to log in there, then {retry_hint}.")


async def goto(page, url: str, timeout: int = 20) -> None:
    await page.goto(url, wait_until="domcontentloaded", timeout=timeout * 1000)
    try:
        await page.wait_for_load_state("networkidle", timeout=5000)
    except Exception:  # noqa: BLE001, S110 - long-polling pages never go idle; content is fine
        pass


async def render(url: str, timeout: int = 20, retry_hint: str = "call again", settle: float = 1.5,
                 js: str = "", scrolls: int = 0):
    """Open url in a background tab and return (final_url, html, text). text is innerText, or the
    result of js when given; scrolls pages down that many times first (human-paced) to load more.
    A login wall raises LoginRequired and leaves the tab open; otherwise the tab is closed."""
    host = urlparse(url).hostname or ""
    await pace(host)
    async with browser() as b:
        page = await open_tab(b)
        try:
            await goto(page, url, timeout)
            await asyncio.sleep(settle)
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
    async with browser() as b:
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
