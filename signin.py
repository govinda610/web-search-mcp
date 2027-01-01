"""The sign-in page's backend: a person sees their own profile's agent Chrome in their own browser and uses it
(click, type, keys, scroll, open a URL), to sign in to sites, pass a captcha or approve a 2FA prompt. No VNC: one
tab of that profile's Chrome only, as screenshots, with input sent over DevTools. Every call acts on the calling
profile (profiles.current(), set from the request's token); nothing here can reach another profile's Chrome."""
import asyncio
import base64
import ipaddress
import json
import time
from urllib.parse import urlparse

import httpx
import websockets

import chrome
import door
import fetch
import profiles

HERE = "addresses on this server itself can't be opened here"
_tab: dict[str, str] = {}  # profile -> the target id shown on its sign-in page
KEYS = {"Enter": 13, "Backspace": 8, "Tab": 9, "Escape": 27, "Delete": 46, "ArrowLeft": 37, "ArrowUp": 38,
        "ArrowRight": 39, "ArrowDown": 40, "Home": 36, "End": 35, "PageUp": 33, "PageDown": 34}


async def _pages(base: str) -> list[dict]:
    async with httpx.AsyncClient(timeout=5) as c:
        return [t for t in (await c.get(f"{base}/json/list")).json()
                if t.get("type") == "page" and not t.get("url", "").startswith("devtools://")]


async def _send(ws_url: str, *calls: tuple[str, dict]) -> list[dict]:
    """Run CDP calls in order on one target; returns their results."""
    out = []
    async with websockets.connect(ws_url, max_size=None, open_timeout=10) as ws:
        for n, (method, params) in enumerate(calls, 1):
            await ws.send(json.dumps({"id": n, "method": method, "params": params}))
            while True:
                reply = json.loads(await asyncio.wait_for(ws.recv(), 20))
                if reply.get("id") == n:
                    if "error" in reply:
                        raise RuntimeError(f"{method}: {reply['error'].get('message')}")
                    out.append(reply.get("result", {}))
                    break
    return out


async def _target(create_url: str = "") -> tuple[str, dict]:
    """(Chrome address, the page shown): the one picked before if still open, else the newest; create_url opens a
    new tab there (recorded as a login tab, so the janitor closes it once it sits unused)."""
    base = (await chrome.ensure_running()).rstrip("/")
    name = profiles.current()
    if create_url:
        async with httpx.AsyncClient(timeout=5) as c:
            browser_ws = (await c.get(f"{base}/json/version")).json()["webSocketDebuggerUrl"]
        made = (await _send(browser_ws, ("Target.createTarget", {"url": create_url})))[0]
        _tab[name] = made["targetId"]
        chrome._record(made["targetId"], "login")
    pages = await _pages(base)
    if not pages:
        return await _target("about:blank")
    page = next((p for p in pages if p["id"] == _tab.get(name)), pages[0])
    _tab[name] = page["id"]
    return base, page


def _bot_tab() -> str:
    """The tab the agent acted on last in the calling profile's Chrome, "" when it has been quiet for two minutes."""
    import browser_actions

    mine = [s for s in browser_actions.STATES.values() if s.profile == profiles.current() and s.page and not s.page.is_closed()]
    last = max(mine, key=lambda s: s.used, default=None)
    return last.tids.get(last.page, "") if last and time.time() - last.used < 120 else ""


def driving() -> dict:
    """Who has the browser: the agent's tab and page while it works in one, how long ago it moved, and whether the person holds it."""
    import browser_actions

    mine = [s for s in browser_actions.STATES.values() if s.profile == profiles.current() and s.page and not s.page.is_closed()]
    last = max(mine, key=lambda s: s.used, default=None)
    return {"held": browser_actions.held(), "bot": _bot_tab(), "url": last.page.url if last else "", "ago": round(time.time() - last.used) if last else None}


async def frame() -> tuple[bytes, dict]:
    """A JPEG of the shown tab, plus its url, title, CSS width (clicks are scaled to it) and the open tabs."""
    import browser_actions

    profiles.touch()
    base, page = await _target()
    shot, size = await _send(page["webSocketDebuggerUrl"],
                             ("Page.captureScreenshot", {"format": "jpeg", "quality": 60}),
                             ("Runtime.evaluate", {"expression": "[innerWidth, innerHeight]", "returnByValue": True}))
    width, height = (size.get("result", {}).get("value") or [0, 0])[:2]
    tabs = [{"id": p["id"], "title": (p.get("title") or p.get("url", ""))[:60]} for p in await _pages(base)]
    return base64.b64decode(shot["data"]), {"url": page.get("url", ""), "title": page.get("title", ""),
                                            "width": width, "height": height, "tab": page["id"], "tabs": tabs, "bot": _bot_tab(), "held": browser_actions.held()}


def _private_host(url: str) -> bool:
    """localhost, 127.x, 10.x, 192.168.x, link-local...: this server's own services (another person's Chrome
    DevTools among them). A name that is not an address counts as public."""
    host = (urlparse(url).hostname or "").strip("[]").lower()
    if host in ("localhost", "") or host.endswith((".localhost", ".local", ".internal")):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified


def _allowed_local(url: str) -> bool:
    """The one local address a person may open: the port their own Google sign-in (gwscli) is waiting on."""
    import personal_google

    port = personal_google.login_port()
    parsed = urlparse(url)
    return bool(port) and parsed.hostname in ("127.0.0.1", "localhost") and parsed.port == port


async def show(url: str) -> None:
    """Open url in a new tab of the calling profile's Chrome and make it the one the sign-in page shows."""
    await _target(url)


def _key_events(key: str) -> list[tuple[str, dict]]:
    code = KEYS[key]
    base = {"key": key, "code": key, "windowsVirtualKeyCode": code, "nativeVirtualKeyCode": code}
    down = {**base, "type": "keyDown", **({"text": "\r"} if key == "Enter" else {})}
    return [("Input.dispatchKeyEvent", down), ("Input.dispatchKeyEvent", {**base, "type": "keyUp"})]


async def act(body: dict) -> dict:
    """One input on the shown tab: click x,y (CSS pixels), text, key, scroll, open url, back, tab (switch), close."""
    import browser_actions

    profiles.touch()
    kind = str(body.get("type", ""))
    if kind == "hold":  # every agent in this browser stops at once, or may go on
        browser_actions.hold(bool(body.get("on")))
        return {"ok": True}
    if browser_actions.held():
        browser_actions.hold(True)  # they are using it: it stays theirs
    if kind == "open":
        url = str(body.get("url", "")).strip()
        if not url.startswith(("https://", "http://")):
            url = ("http://" if url.startswith(("127.0.0.1", "localhost")) else "https://") + url
        if not _allowed_local(url):
            if _private_host(url):
                raise ValueError(HERE)
            try:
                await fetch.check_url(url)  # what the name leads to: 127.1, 2130706433 and names that point here are this server too
            except fetch.FetchError as error:
                raise ValueError(HERE) from error
        await _target(url)
        return {"ok": True}
    if kind == "tab":
        _tab[profiles.current()] = str(body.get("id", ""))
        return {"ok": True}
    _, page = await _target()
    ws = page["webSocketDebuggerUrl"]
    if kind in ("click", "text", "key", "back") and (shut := door.DOORS.get(profiles.current())):
        shut.touch(page["id"])
    if kind == "click":
        x, y = float(body["x"]), float(body["y"])
        mouse = {"x": x, "y": y, "button": "left", "clickCount": 1}
        await _send(ws, ("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}),
                    ("Input.dispatchMouseEvent", {**mouse, "type": "mousePressed"}),
                    ("Input.dispatchMouseEvent", {**mouse, "type": "mouseReleased"}))
    elif kind == "text":
        await _send(ws, ("Input.insertText", {"text": str(body.get("text", ""))[:2000]}))
    elif kind == "key" and body.get("key") in KEYS:
        await _send(ws, *_key_events(body["key"]))
    elif kind == "scroll":
        await _send(ws, ("Input.dispatchMouseEvent", {"type": "mouseWheel", "x": float(body.get("x", 100)),
                                                      "y": float(body.get("y", 100)), "deltaX": 0,
                                                      "deltaY": float(body.get("dy", 400))}))
    elif kind == "back":
        await _send(ws, ("Runtime.evaluate", {"expression": "history.back()"}))
    elif kind == "close":
        await _send(ws, ("Page.close", {}))
        _tab.pop(profiles.current(), None)
    else:
        raise ValueError(f"unknown input {kind!r}")
    return {"ok": True}
