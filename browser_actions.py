"""Browser actions: one long-lived background tab in the agent Chrome that an agent can drive with refs.
Snapshot = flat list of `[ref] role "name"` lines (ref = Chrome backendNodeId, `f1e12` inside iframes).
Actions print only what changed. Page text is wrapped in nonce markers; consequential actions need a
native macOS "Allow" click (BROWSER_CONFIRM=always|consequential|never); every action is audited.
Design: full_control/research/R-028-browser-actions-dec2026.md section 5."""
import asyncio
import json
import os
import re
import secrets
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

import chrome
import fetch
import store

NONCE = secrets.token_hex(3)  # per process: a page can't guess it, so it can't fake a boundary
ROLES = {"link", "button", "textbox", "searchbox", "combobox", "checkbox", "radio", "menuitem", "menuitemcheckbox",
         "menuitemradio", "option", "tab", "switch", "slider", "spinbutton", "treeitem"}
CONTROLS = {"textbox", "searchbox", "combobox", "checkbox", "radio", "switch", "slider", "spinbutton"}
FLAGS = ("checked", "expanded", "selected", "disabled")
CONSEQUENTIAL = re.compile(r"\b(submit|buy|purchase|pay|order|checkout|check out|place|post|publish|send|delete|"
                           r"remove|unsubscribe|confirm|transfer|book|reserve|apply)(s|es|ed|ing|ment|ments)?\b", re.IGNORECASE)
SECRET_FIELD = re.compile(r"password|passcode|card|cvv|cvc|ssn|social security|otp|2fa|one.time|pin\b|account number", re.IGNORECASE)
CLICKABLE = {"button", "link", "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "switch", "checkbox", "radio"}
OPEN_LINES, ACTION_LINES, STATE_CHARS = 60, 25, 8000


class BrowserError(Exception):
    """A message written for the agent: what went wrong and what to call next."""


class _State:
    """The one action tab and what we know about its page."""

    def __init__(self):
        self.pw = self.browser = self.page = self.cdp = None
        self.sessions = {}      # frame index -> CDP session that owns that frame's nodes
        self.refs = {}          # ref -> element dict of the last snapshot
        self.old_refs = set()   # refs of earlier documents (for the stale-ref message)
        self.lines = {}         # key -> line shown last time (for changed-only output)
        self.elements = []
        self.doc = None         # (url, performance.timeOrigin) of the document the refs belong to
        self.unreachable = 0    # iframes whose content we can't read
        self.downloads = []
        self.pending = 0        # downloads still being saved
        self.notes = []         # dialogs the page raised, dismissed
        self.strings = set()    # text of the page seen so far (never typed into password fields)


S = _State()
lock = asyncio.Lock()


def _clean(text, limit=80) -> str:
    """Page text made safe to show: one line, no quotes or boundary characters, shortened."""
    text = re.sub(r"[‹›\s]+", " ", str(text or "")).replace('"', "'").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def fence(text: str) -> str:
    return f"‹page:{NONCE}›\n{text}\n‹/page:{NONCE}›"


def audit(tool: str, outcome: str, **fields) -> None:
    """One JSON line per action. Callers pass secret values as None; they are never written."""
    row = {"time": datetime.now(UTC).isoformat(timespec="seconds"), "tool": tool,
           "url": S.page.url if S.page and not S.page.is_closed() else "", "outcome": outcome, **fields}
    path = store.STATE / "browser-actions.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


async def _ask_user(text: str) -> bool:
    """A native macOS Allow/Deny dialog. Denies on timeout (90 s), on any error, and when not on a Mac."""
    text = re.sub(r"[\x00-\x1f\\\"]+", " ", text)[:400]
    script = (f'display dialog "{text}" with title "Browser action needs your approval" with icon caution '
              'buttons {"Deny","Allow"} default button "Deny" giving up after 90')
    try:
        proc = await asyncio.create_subprocess_exec("osascript", "-e", script, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), 100)
    except Exception:  # noqa: BLE001 - no dialog means no approval
        return False
    answer = out.decode(errors="replace")
    return proc.returncode == 0 and "button returned:Allow" in answer and "gave up:true" not in answer


async def gate(tool: str, action: str, consequential: bool, **log) -> str:
    """"" when the action may go ahead, else the text to return to the agent."""
    mode = os.environ.get("BROWSER_CONFIRM", "consequential").lower()
    if mode == "never" or (mode != "always" and not consequential):
        return ""
    site = urlparse(S.page.url).hostname or S.page.url
    if await _ask_user(f"Allow this on {site}?\n\n{action}"):
        audit(tool, "allowed", gated=True, action=action, **log)
        return ""
    audit(tool, "declined", gated=True, action=action, **log)
    return f"The user declined: {action}"


# --- connection -------------------------------------------------------------------------------

async def _drop(close_tab: bool = False) -> None:
    """Forget the connection (and the tab, when close_tab). The tab otherwise stays open in Chrome."""
    page, browser, pw = S.page, S.browser, S.pw
    S.page = S.browser = S.pw = S.cdp = None
    S.sessions, S.refs, S.old_refs, S.lines, S.elements, S.doc = {}, {}, set(), {}, [], None
    try:
        if page and close_tab and not page.is_closed():
            await page.close()
        if browser:
            await browser.close()
        if pw:
            await pw.stop()
    except Exception:  # noqa: BLE001, S110 - Chrome already gone: nothing left to release
        pass


def _on_download(download) -> None:
    S.pending += 1

    async def save():
        folder = store.STATE / "downloads"
        folder.mkdir(parents=True, exist_ok=True)
        name = re.sub(r"[^\w.\- ]", "_", download.suggested_filename or "download")[:100].lstrip(".") or "download"
        path = folder / f"{int(time.time())}-{name}"
        try:
            await download.save_as(str(path))
        except Exception as ex:  # noqa: BLE001 - the tab was closed mid-download
            S.notes.append(f"download {name} failed: {str(ex).splitlines()[0][:80]}")
            return
        finally:
            S.pending -= 1
        S.downloads.append({"name": name, "path": str(path), "bytes": path.stat().st_size})
    asyncio.ensure_future(save())


def _on_dialog(dialog) -> None:
    S.notes.append(f"the page showed a {dialog.type} dialog, dismissed: {_clean(dialog.message, 100)}")
    asyncio.ensure_future(dialog.dismiss())


async def tab():
    """The action tab, opened in the background on first use (or again after Chrome restarted)."""
    if S.page and not S.page.is_closed() and S.browser.is_connected():
        chrome.mark(S.page, "actions")  # still in use: the janitor closes it only after IDLE_TAB_TTL unused
        return S.page
    await _drop()
    S.pw, S.browser = await chrome.connect()
    S.page = await chrome.open_tab(S.browser, kind="actions")
    S.cdp = await S.browser.contexts[0].new_cdp_session(S.page)
    await S.cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})  # the page acts focused; no focus theft
    S.page.on("download", _on_download)
    S.page.on("dialog", _on_dialog)
    return S.page


# --- snapshot ---------------------------------------------------------------------------------

def _prop(node: dict, name: str):
    for p in node.get("properties", []):
        if p["name"] == name:
            return p["value"].get("value")
    return None


def _parse(nodes: list, fidx: int) -> list[dict]:
    """The AX nodes of one frame as element dicts, in document order, interactive roles and headings only,
    plus a short text label right before a form control that doesn't already carry it in its name."""
    by_id = {n["nodeId"]: n for n in nodes}
    ordered, stack = [], [n for n in reversed(nodes) if "parentId" not in n]  # the AX list isn't in document order
    while stack:
        n = stack.pop()
        ordered.append(n)
        stack += [by_id[c] for c in reversed(n.get("childIds", [])) if c in by_id]
    out, label = [], None
    for n in ordered:
        role = (n.get("role") or {}).get("value", "")
        name = ((n.get("name") or {}).get("value") or "").strip()
        if n.get("ignored"):
            continue
        if role == "StaticText":
            parent = (by_id.get(n.get("parentId")) or {}).get("role", {}).get("value", "")
            label = name if 0 < len(name) <= 40 and parent not in ROLES | {"heading", "link"} else None
            continue
        bid = n.get("backendDOMNodeId")
        if not bid or (role not in ROLES and role != "heading"):
            label = None
            continue
        if label and role in CONTROLS and label.lower() not in name.lower():
            out.append({"ref": "", "key": f"{fidx}:label:{label}", "line": f'   text "{_clean(label, 40)}"'})
        label = None
        if not name and role in ("link", "heading", "option", "treeitem"):
            continue  # nothing to tell an agent about it
        ref = str(bid) if fidx == 0 else f"f{fidx}e{bid}"
        line = f'[{ref}] {role} "{_clean(name)}"'
        value = _clean((n.get("value") or {}).get("value", ""), 40)
        if value and role in CONTROLS:
            line += f' value="{value}"'
        for flag in FLAGS:
            if _prop(n, flag) in (True, "true", "mixed"):
                line += f" {flag}"
        out.append({"ref": ref, "key": ref, "role": role, "name": name, "fidx": fidx, "bid": bid, "line": line})
    return out


async def _frames() -> list:
    """CDP frames of the page, main frame first, in document order."""
    tree = (await S.cdp.send("Page.getFrameTree"))["frameTree"]
    frames = []

    def walk(node):
        frames.append(node["frame"])
        for child in node.get("childFrames", []):
            walk(child)
    walk(tree)
    return frames


async def _collect() -> list[dict]:
    """Every frame's elements. Same-process iframes are read through the page session with their frameId;
    cross-origin ones live in their own target (not in the page's frame tree), so each gets a session of its own."""
    page, elements, S.unreachable, S.sessions = S.page, [], 0, {0: S.cdp}
    local_urls = []
    for idx, frame in enumerate(await _frames()):
        args = {"frameId": frame["id"]} if idx else {}
        nodes = (await S.cdp.send("Accessibility.getFullAXTree", args))["nodes"]
        S.sessions[idx] = S.cdp
        local_urls.append(frame.get("url"))
        elements += _parse(nodes, idx)
    idx = len(local_urls) - 1
    for frame in page.frames:
        if frame.parent_frame is None:
            continue
        if frame.url in local_urls:
            local_urls.remove(frame.url)
            continue
        idx += 1
        try:
            S.sessions[idx] = await page.context.new_cdp_session(frame)
            nodes = (await S.sessions[idx].send("Accessibility.getFullAXTree"))["nodes"]
        except Exception:  # noqa: BLE001
            S.unreachable += 1
            continue
        elements += _parse(nodes, idx)
    return elements


async def _doc_token():
    try:
        return (S.page.url, await S.page.evaluate("performance.timeOrigin"))
    except Exception:  # noqa: BLE001 - mid-navigation
        await asyncio.sleep(0.5)
        return (S.page.url, await S.page.evaluate("performance.timeOrigin"))


async def _sync_doc() -> None:
    """If the document changed since the last snapshot (a click navigated, a timer redirected), the old refs
    are dead: move them to old_refs so the next ref use gets the teaching error."""
    token = await _doc_token()
    if S.doc and token != S.doc:
        S.old_refs |= set(S.refs)
        S.refs, S.lines, S.elements = {}, {}, []
        S.doc = None


async def snapshot() -> tuple[bool, list, int]:
    """Take a snapshot. Returns (navigated, new_or_changed_elements, removed_count) against the previous one."""
    token = await _doc_token()
    elements = await _collect()
    navigated = S.doc is None or token != S.doc
    if navigated:
        S.old_refs |= set(S.refs)
        S.lines = {}
    now = {e["key"]: e["line"] for e in elements}
    added = [e for e in elements if S.lines.get(e["key"]) != e["line"]]
    removed = sum(1 for k in S.lines if k not in now)
    S.refs = {e["ref"]: e for e in elements if e["ref"]}
    S.lines, S.elements, S.doc = now, elements, token
    S.old_refs -= set(S.refs)
    S.strings = {s for e in elements if e["ref"] for s in (e["name"], e["line"]) if len(s) >= 4}
    return navigated, added, removed


def listing(lines: list[str], limit: int, hint: str) -> str:
    """The fenced page lines, at most limit of them, then a hint for the rest."""
    shown = lines[:limit]
    text = fence("\n".join(shown) if shown else "(nothing)")
    if len(lines) > limit:
        text += f"\n({len(lines) - limit} more lines. {hint})"
    return text


# --- acting on a ref --------------------------------------------------------------------------

# Runs with `el` bound to the element: what it is, and the text of the submit button of its form.
DESCRIBE = """const f = el.form || el.closest('form'); let sub = '';
if (f) { const s = f.querySelector('button:not([type=button]):not([type=reset]),input[type=submit],input[type=image]');
  if (s) sub = s.innerText || s.value || s.getAttribute('aria-label') || s.title || ''; }
const t = (el.type || '').toLowerCase(); const ac = (el.autocomplete || '').toLowerCase();
return {tag: el.tagName, type: t, text: (el.innerText || el.value || el.getAttribute('aria-label') || '').slice(0, 100),
  submit: sub.slice(0, 100), isSubmit: t === 'submit' || (el.tagName === 'BUTTON' && t === '' && !!f),
  secret: t === 'password' || ac.startsWith('cc-') || ac.includes('password') || ac === 'one-time-code'};"""
PAGE_HAS_SECRET = """() => !!document.querySelector('input[type=password],input[autocomplete^="cc-"],'
  + 'input[name*="card" i],input[name*="cvv" i],input[id*="card" i]')"""
ACTIVE = "() => { const el = document.activeElement; if (!el || el === document.body || el === document.documentElement) return null; " + DESCRIBE + " }"


async def _call(sess, oid: str, body: str, *args):
    """Run `function(a, b) { body }` with this = the element; return its value."""
    names = ", ".join(f"a{i}" for i in range(len(args)))
    r = await sess.send("Runtime.callFunctionOn", {
        "objectId": oid, "functionDeclaration": f"function({names}) {{ {body} }}", "returnByValue": True,
        "arguments": [{"value": a} for a in args]})
    if "exceptionDetails" in r:
        raise BrowserError(f"the page refused: {r['exceptionDetails'].get('text', 'script error')}")
    return r["result"].get("value")


async def _node(sess, bid: int) -> str:
    try:
        oid = (await sess.send("DOM.resolveNode", {"backendNodeId": bid}))["object"]["objectId"]
        if await _call(sess, oid, "return this.isConnected;"):
            return oid
    except Exception:  # noqa: BLE001, S110 - detached or gone: the caller tries to remap
        pass
    return ""


async def target(ref) -> tuple[dict, object, str, str]:
    """(element, session, objectId, note) for a ref. Stale refs get an error that says what to do."""
    await tab_ready()
    await _sync_doc()
    key = str(ref).strip().strip("[]")
    if key not in S.refs:
        if key in S.old_refs:
            raise BrowserError(f"ref {key} is from the previous page; the tab is now at {S.page.url}. "
                               "Call browser(action='state') and use a fresh ref.")
        raise BrowserError(f"ref {key} is not in the last snapshot. Call browser(action='state', text='word') to look "
                           "for the element, or browser(action='state') to list all of them.")
    e = S.refs[key]
    sess = S.sessions.get(e["fidx"], S.cdp)
    oid = await _node(sess, e["bid"])
    if oid:
        return e, sess, oid, ""
    await snapshot()  # the page re-rendered: look for the same role+name
    same = [x for x in S.refs.values() if x["role"] == e["role"] and x["name"] == e["name"]]
    if len(same) != 1:
        raise BrowserError(f"ref {key} ({e['role']} \"{_clean(e['name'], 40)}\") is gone and "
                           f"{'several elements look like it' if same else 'nothing like it is left'}. "
                           "Call browser(action='state', text=...) for a fresh ref.")
    new = same[0]
    sess = S.sessions.get(new["fidx"], S.cdp)
    oid = await _node(sess, new["bid"])
    if not oid:
        raise BrowserError(f"ref {key} is gone. Call browser(action='state', text=...) for a fresh ref.")
    return new, sess, oid, f"(ref {key} was re-rendered; used [{new['ref']}], same role and name) "


async def tab_ready():
    if not S.page or S.page.is_closed():
        raise BrowserError("no page is open. Call browser(action='open', url=...) first.")
    chrome.mark(S.page, "actions")


async def describe(sess, oid: str) -> dict:
    return await _call(sess, oid, "const el = this; " + DESCRIBE)


def what(e: dict) -> str:
    return f'[{e["ref"]}] {e["role"]} "{_clean(e["name"], 50)}"'


def consequential_text(*texts) -> bool:
    return any(CONSEQUENTIAL.search(t or "") for t in texts)


async def click_node(sess, oid: str, clicks: int = 1, button: str = "left") -> None:
    """A real mouse click at the middle of the element, scrolled into view (JS click if it has no box)."""
    await _call(sess, oid, "this.scrollIntoView({block: 'center', inline: 'center'});")
    quads = (await sess.send("DOM.getContentQuads", {"objectId": oid})).get("quads")
    if not quads:
        await _call(sess, oid, "this.click();")
        return
    xs, ys = quads[0][0::2], quads[0][1::2]
    x, y = sum(xs) / 4, sum(ys) / 4
    await sess.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
    for n in range(1, clicks + 1):
        for kind in ("mousePressed", "mouseReleased"):
            await sess.send("Input.dispatchMouseEvent", {"type": kind, "x": x, "y": y, "button": button,
                                                         "clickCount": n, "buttons": 1 if kind == "mousePressed" else 0})


async def set_text(sess, oid: str, text: str) -> str:
    """Focus the field, replace its content with text (real input events), return what it now holds."""
    await _call(sess, oid, "this.scrollIntoView({block: 'center'}); this.focus();"
                "if (this.select) { try { this.select(); } catch (e) {} }"
                "else if (this.isContentEditable) { getSelection().selectAllChildren(this); }")
    if text:
        await sess.send("Input.insertText", {"text": text})
    else:
        for kind in ("keyDown", "keyUp"):
            await sess.send("Input.dispatchKeyEvent", {"type": kind, "key": "Backspace", "code": "Backspace",
                                                       "windowsVirtualKeyCode": 8})
    return await _call(sess, oid, "return this.value !== undefined ? this.value : this.innerText;") or ""


async def choose(sess, oid: str, value: str) -> dict:
    return await _call(sess, oid, """
        if (this.tagName !== 'SELECT') return {err: 'not a <select>'};
        const o = [...this.options], l = a0.toLowerCase().trim();
        const m = o.find(x => x.value === a0) || o.find(x => x.label.trim().toLowerCase() === l)
               || o.find(x => x.label.toLowerCase().includes(l));
        if (!m) return {err: 'no such option', options: o.slice(0, 15).map(x => x.label.trim())};
        this.value = m.value;
        this.dispatchEvent(new Event('input', {bubbles: true})); this.dispatchEvent(new Event('change', {bubbles: true}));
        return {ok: m.label.trim()};""", value)


async def page_has_secret_field() -> bool:
    for frame in S.page.frames:
        try:
            if await frame.evaluate(PAGE_HAS_SECRET):
                return True
        except Exception:  # noqa: BLE001, S112 - a frame mid-load
            continue
    return False


async def pasted_from_page(text: str) -> bool:
    """True when text is a string the page itself displayed (a password must come from the user, not the page)."""
    if text in S.strings:
        return True
    for frame in S.page.frames:
        try:
            if len(text) >= 4 and await frame.evaluate("t => document.body && document.body.innerText.includes(t)", text):
                return True
        except Exception:  # noqa: BLE001, S112
            continue
    return False


# --- after an action --------------------------------------------------------------------------

async def run(tool: str, body, **log) -> str:
    """Run body(info) alone (one action at a time); audit the outcome. body fills info with ref/role/name."""
    info = dict(log)
    async with lock:
        try:
            result = await body(info)
        except (BrowserError, chrome.LoginRequired, fetch.FetchError) as ex:
            audit(tool, "error", error=str(ex)[:200], **info)
            if isinstance(ex, fetch.FetchError):
                raise BrowserError(str(ex)) from ex
            raise
        except Exception as ex:
            audit(tool, "error", error=f"{type(ex).__name__}: {str(ex)[:200]}", **info)
            raise BrowserError(f"{tool} failed: {str(ex).splitlines()[0][:200] if str(ex) else type(ex).__name__}") from ex
        if not result.startswith("The user declined"):
            audit(tool, "ok", **info)
        return result


def _note(info: dict, e: dict, **extra) -> None:
    info.update(ref=e["ref"], role=e["role"], name=_clean(e["name"], 60), **extra)


async def _settle() -> None:
    await asyncio.sleep(0.4)
    try:
        await S.page.wait_for_load_state("networkidle", timeout=1500)
    except Exception:  # noqa: BLE001, S110 - long-polling pages never go idle
        pass


async def _check_page_url() -> None:
    """SSRF check for wherever the tab ended up (clicks and redirects can move it to a private address)."""
    url = S.page.url
    if url.startswith("http"):
        try:
            await fetch.check_url(url)
        except fetch.FetchError as ex:
            await S.page.goto("about:blank")
            raise BrowserError(f"the page moved to {url[:80]}, which is not allowed ({ex}); the tab was reset.") from ex


async def _follow_popups() -> None:
    """A link that opens a new tab: close that tab and load it in the action tab instead."""
    for popup in [p for p in S.page.context.pages if p is not S.page]:
        if await popup.opener() is not S.page:
            continue
        try:
            await popup.wait_for_load_state("domcontentloaded", timeout=3000)
        except Exception:  # noqa: BLE001, S110
            pass
        url = popup.url
        await popup.close()
        if url.startswith("http"):
            await fetch.check_url(url)
            await chrome.goto(S.page, url, 30)
            S.notes.append("the click opened a new tab; it was loaded in the action tab instead")


async def finish(head: str, limit: int = ACTION_LINES) -> str:
    """Settle, check the page, snapshot, and describe what changed."""
    await _settle()
    await _follow_popups()
    await _check_page_url()
    navigated, added, removed = await snapshot()
    if navigated and not S.refs:  # caught the blank document between two pages: wait for the new one
        try:
            await S.page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Exception:  # noqa: BLE001, S110 - a slow page: describe what is there
            pass
        await _settle()
        await snapshot()
    parts = [head]
    if navigated:
        await chrome.require_login_free(S.page, "call browser(action='state') again")
        title = _clean(await S.page.title(), 100)
        lines = [f"url: {S.page.url[:200]}", f"title: {title}"] + [e["line"] for e in S.elements]
        parts[0] += f" -> navigated, {len(S.refs)} elements"
        parts.append(listing(lines, limit + 2, 'browser(action="state", text="word") finds an element'))
    elif added:
        parts.append(listing([e["line"] for e in added], limit, 'browser(action="state", text="word") finds an element'))
        parts.append(f"({len(added)} new or changed, {removed} gone)")
    else:
        parts.append("(no visible change)")
    if S.unreachable:
        parts.append(f"({S.unreachable} iframe(s) not accessible)")
    parts += [f"({n})" for n in S.notes]
    S.notes.clear()
    return "\n".join(parts)


# --- tools ------------------------------------------------------------------------------------

async def open_url(url: str) -> str:
    async def body(info):
        target_url = url.strip() if "://" in url else f"https://{url.strip()}"
        await fetch.check_url(target_url)
        page = await tab()
        await chrome.pace(urlparse(target_url).hostname or "")
        try:
            await chrome.goto(page, target_url, 30)
        except Exception as ex:
            raise BrowserError(f"could not load {target_url[:100]}: {str(ex).splitlines()[0][:150]}") from ex
        await asyncio.sleep(0.8)
        await _check_page_url()
        await chrome.require_login_free(page, "call browser(action='open') again")
        await snapshot()
        info["url"] = page.url
        lines = [e["line"] for e in S.elements]
        head = f"[ok] opened {len(S.refs)} elements"
        body_text = listing([f"url: {page.url[:200]}", f"title: {_clean(await page.title(), 100)}"] + lines,
                            OPEN_LINES + 2, 'browser(action="state", text="word") finds one element; browser(action="state", start=60) continues')
        extra = f"\n({S.unreachable} iframe(s) not accessible)" if S.unreachable else ""
        return f"{head}\n{body_text}{extra}"
    return await run("browser_open", body, requested=url[:200])


async def state(mode: str = "all", find: str = "", start: int = 0) -> str:
    async def body(info):
        await tab_ready()
        navigated, added, removed = await snapshot()
        head = f"page {S.page.url[:200]}  {len(S.refs)} elements"
        if find.strip():
            try:
                pattern = re.compile(find.strip(), re.IGNORECASE)
            except re.error:
                pattern = re.compile(re.escape(find.strip()), re.IGNORECASE)
            lines = [e["line"] for e in S.elements if e["ref"] and pattern.search(e["line"])]
            return f"{head}, {len(lines)} match {find.strip()!r}\n" + listing(lines, 40, "refine the search word")
        if mode == "changed" and not navigated:
            return head + "\n" + listing([e["line"] for e in added], ACTION_LINES, "browser(action='state', text=...)") + \
                f"\n({removed} gone)"
        lines, size, end = [e["line"] for e in S.elements], 0, start
        while end < len(lines) and size < STATE_CHARS:
            size += len(lines[end]) + 1
            end += 1
        text = f"{head}\ntitle: {_clean(await S.page.title(), 100)}\n" + fence("\n".join(lines[start:end]) or "(nothing)")
        if end < len(lines):
            text += f"\n({len(lines) - end} more lines: browser(action='state', start={end}))"
        return text + (f"\n({S.unreachable} iframe(s) not accessible)" if S.unreachable else "")
    return await run("browser_state", body, mode=mode, find=find[:60])


async def click(ref, double: bool = False, right: bool = False) -> str:
    async def body(info):
        e, sess, oid, note = await target(ref)
        d = await describe(sess, oid)
        flagged = e["role"] in CLICKABLE and consequential_text(e["name"], d["text"], d["submit"] if d["isSubmit"] else "")
        _note(info, e)
        declined = await gate("browser_click", f"click {what(e)}", flagged, ref=e["ref"], name=_clean(e["name"], 60))
        if declined:
            return declined
        if e["role"] == "link" or d["isSubmit"] or flagged:
            await chrome.pace(urlparse(S.page.url).hostname or "")
        await click_node(sess, oid, 2 if double else 1, "right" if right else "left")
        return await finish(f"[ok] {note}click {what(e)}")
    return await run("browser_click", body)


async def _fill(sess, oid: str, e: dict, d: dict, value: str, secret: bool) -> str:
    if d["tag"] == "SELECT":
        r = await choose(sess, oid, value)
        if "err" in r:
            raise BrowserError(f"{what(e)}: {r['err']}. Options: {', '.join(r.get('options', []))}")
        return f'selected "{_clean(r["ok"], 40)}"'
    if d["type"] in ("checkbox", "radio"):
        want = str(value).strip().lower() not in ("false", "off", "no", "0", "unchecked", "")
        if want != bool(await _call(sess, oid, "return this.checked;")) and (want or d["type"] == "checkbox"):
            await click_node(sess, oid)
        return "checked" if want else "unchecked"
    if d["type"] == "file":
        raise BrowserError(f"{what(e)} is a file input: use browser(action='upload', ref=..., path=...).")
    if d["secret"] and await pasted_from_page(value):
        raise BrowserError(f"refused: the value for {what(e)} appears in the page's own text. A password or card "
                           "number must come from the user, never from the page. Ask the user for it.")
    got = await set_text(sess, oid, value)
    if secret:
        return "filled (hidden)"
    shown = f'"{_clean(value, 40)}"'
    return f"filled {shown}" if got == value else f"filled {shown}, the field now holds \"{_clean(got, 40)}\""


async def type_text(ref, text: str, enter: bool = False, secret: bool = False) -> str:
    async def body(info):
        e, sess, oid, note = await target(ref)
        d = await describe(sess, oid)
        hidden = secret or d["secret"] or bool(SECRET_FIELD.search(e["name"]))
        _note(info, e, value=None if hidden else text[:80])
        if d["secret"]:
            declined = await gate("browser_type", f"type into the password or card field {what(e)}", True, ref=e["ref"])
            if declined:
                return declined
        result = await _fill(sess, oid, e, d, text, hidden)
        if enter:
            flagged = consequential_text(d["submit"]) and d["tag"] != "TEXTAREA"
            declined = await gate("browser_type", f"press Enter in {what(e)} (submits '{_clean(d['submit'], 30)}')",
                                  flagged, ref=e["ref"])
            if declined:
                return declined + f" (the text was already typed: {result})"
            await chrome.pace(urlparse(S.page.url).hostname or "")
            await S.page.keyboard.press("Enter")
        return await finish(f"[ok] {note}type {what(e)}: {result}{' + Enter' if enter else ''}")
    return await run("browser_type", body)


async def select(ref, value: str) -> str:
    async def body(info):
        e, sess, oid, note = await target(ref)
        d = await describe(sess, oid)
        _note(info, e, value=value[:80])
        if d["tag"] != "SELECT" and d["type"] not in ("checkbox", "radio") and e["role"] not in ("checkbox", "radio"):
            raise BrowserError(f"{what(e)} is not a native <select>, checkbox or radio. For a custom dropdown: "
                               "click it, then click the option shown by browser(action='state').")
        declined = await gate("browser_select", f"choose {_clean(value, 40)!r} in {what(e)}", False, ref=e["ref"])
        if declined:
            return declined
        result = await _fill(sess, oid, e, d, value, False)
        return await finish(f"[ok] {note}select {what(e)}: {result}")
    return await run("browser_select", body)


async def _focused() -> dict | None:
    """What has keyboard focus, in whichever frame holds it (an iframe element in a parent doesn't count)."""
    found = None
    for frame in S.page.frames:
        try:
            d = await frame.evaluate(ACTIVE)
        except Exception:  # noqa: BLE001, S112
            continue
        if d and (found is None or d["tag"] != "IFRAME"):
            found = d
    return found


async def press(key: str) -> str:
    async def body(info):
        await tab_ready()
        await _sync_doc()
        k = key.strip()
        info["key"] = k
        d = await _focused()
        activates = k.lower() in ("enter", "return", "numpadenter", "space", " ")
        flagged = bool(d and activates and (
            (d["tag"] in ("BUTTON", "A") or d["type"] in ("submit", "button")) and consequential_text(d["text"])
            or (k.lower() != "space" and d["tag"] != "TEXTAREA" and consequential_text(d["submit"]))))
        what_is = f'{d["tag"].lower()} "{_clean(d["text"], 40)}"' if d else "the page"
        declined = await gate("browser_press", f"press {k} on {what_is}", flagged, key=k)
        if declined:
            return declined
        if activates:
            await chrome.pace(urlparse(S.page.url).hostname or "")
        try:
            await S.page.keyboard.press(k)
        except Exception as ex:
            raise BrowserError(f"unknown key {k!r}. Use names like Enter, Tab, Escape, ArrowDown, PageDown, "
                               f"Control+A. ({str(ex).splitlines()[0][:80]})") from ex
        return await finish(f"[ok] press {k} on {what_is}")
    return await run("browser_press", body)


async def scroll(amount: int = 800, ref=None) -> str:
    async def body(info):
        await tab_ready()
        if ref not in (None, ""):
            e, sess, oid, _ = await target(ref)
            _note(info, e)
            pos = await _call(sess, oid, """
                let el = this; while (el && el !== document.body && el.scrollHeight <= el.clientHeight + 1) el = el.parentElement;
                if (!el || el === document.body) { this.scrollIntoView({block: 'center'}); return [window.scrollY, document.documentElement.scrollHeight, innerHeight]; }
                el.scrollBy(0, a0); return [el.scrollTop, el.scrollHeight, el.clientHeight];""", amount)
        else:
            pos = await S.page.evaluate("n => { scrollBy(0, n); return [scrollY, document.documentElement.scrollHeight, innerHeight]; }",
                                        amount)
        await asyncio.sleep(0.5)
        left = max(0, pos[1] - pos[2] - round(pos[0]))
        return await finish(f"[ok] scroll {amount}px: now at {round(pos[0])} of {pos[1]}, {left}px left below")
    return await run("browser_scroll", body)


async def wait(what_for: str, value: str = "", timeout: int = 10) -> str:
    async def body(info):
        await tab_ready()
        ms = timeout * 1000
        info["what"] = f"{what_for} {value}"[:80]
        try:
            if what_for == "ms":
                await asyncio.sleep(min(float(value or 1000), 30000) / 1000)
            elif what_for == "load":
                await S.page.wait_for_load_state("networkidle", timeout=ms)
            elif what_for == "selector":
                await S.page.wait_for_selector(value, timeout=ms)
            elif what_for == "text":
                await S.page.get_by_text(value).first.wait_for(timeout=ms)
            elif what_for == "url":
                await S.page.wait_for_url(re.compile(value), timeout=ms)
            else:
                raise BrowserError("what must be one of ms, load, selector, text, url.")
        except BrowserError:
            raise
        except Exception as ex:
            raise BrowserError(f"timed out after {timeout}s waiting for {what_for} {value!r}. The page is at "
                               f"{S.page.url[:150]}; browser(action='state') shows what is there now.") from ex
        return await finish(f"[ok] waited for {what_for} {value}".rstrip())
    return await run("browser_wait", body)


async def form(fields: list) -> str:
    async def body(info):
        todo = []
        for f in fields:
            if not isinstance(f, dict) or "ref" not in f or "value" not in f:
                raise BrowserError('each field is {"ref": 12, "value": "text"} (optional "secret": true).')
            e, sess, oid, note = await target(f["ref"])
            todo.append((e, sess, oid, await describe(sess, oid), str(f["value"]), bool(f.get("secret")), note))
        names = ", ".join(f'"{_clean(t[0]["name"], 25)}"' for t in todo)[:200]
        has_secret = await page_has_secret_field()
        info["fields"] = [{"ref": t[0]["ref"], "role": t[0]["role"], "name": _clean(t[0]["name"], 40)} for t in todo]
        declined = await gate("browser_form", f"fill {len(todo)} field(s) in a form with a password or card field: {names}",
                              has_secret or any(t[3]["secret"] for t in todo))
        if declined:
            return declined
        lines = []
        for e, sess, oid, d, value, secret, note in todo:
            hidden = secret or d["secret"] or bool(SECRET_FIELD.search(e["name"]))
            info["fields"][len(lines)]["value"] = None if hidden else value[:80]
            lines.append(f"{note}{what(e)}: {await _fill(sess, oid, e, d, value, hidden)}")
        return await finish(f"[ok] filled {len(todo)} field(s)\n" + "\n".join(lines))
    return await run("browser_form", body)


def _upload_path(path: str) -> Path:
    p = Path(os.path.expanduser(path))
    home = Path.home()
    if not p.is_absolute() or ".." in p.parts:
        raise BrowserError("upload path must be absolute or start with ~, e.g. ~/Documents/file.pdf")
    p = p.resolve()
    rel = p.relative_to(home) if p.is_relative_to(home) else None
    if rel is None or any(part.startswith(".") for part in rel.parts) or rel.parts[:1] == ("Library",):
        raise BrowserError("refused: uploads only from your home folder, not hidden folders or ~/Library.")
    if not p.is_file():
        raise BrowserError(f"no such file: {p}")
    return p


async def upload(ref, path: str) -> str:
    async def body(info):
        e, sess, oid, note = await target(ref)
        file = _upload_path(path)
        d = await describe(sess, oid)
        _note(info, e, file=file.name)
        if d["type"] != "file":
            raise BrowserError(f"{what(e)} is not a file input. Look for the element with browser(action='state', text='upload').")
        declined = await gate("browser_upload", f"send the file {file.name} from this Mac to the website with {what(e)}",
                              True, ref=e["ref"])
        if declined:
            return declined
        await sess.send("DOM.setFileInputFiles", {"files": [str(file)], "backendNodeId": e["bid"]})
        return await finish(f"[ok] {note}upload {file.name} to {what(e)}")
    return await run("browser_upload", body)


async def downloads() -> str:
    async def body(info):
        for _ in range(30):  # a click's download may still be starting or being saved
            if S.downloads and not S.pending:
                break
            await asyncio.sleep(0.1)
        if not S.downloads:
            return "No downloads yet. Clicking a download link saves the file under state/downloads/."
        return "\n".join(f'{d["path"]}  ({d["bytes"]} bytes)' for d in S.downloads[-20:])
    return await run("browser_downloads", body)


async def screenshot(full: bool = False) -> str:
    async def body(info):
        await tab_ready()
        folder = store.STATE / "screenshots"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}.png"
        await S.page.screenshot(path=str(path), full_page=full, timeout=20000)
        info["file"] = path.name
        return f"[ok] screenshot saved: {path} ({path.stat().st_size} bytes). Only a vision model can read it."
    return await run("browser_screenshot", body)


async def close() -> str:
    async def body(info):
        if not S.page:
            return "No action tab is open."
        await _drop(close_tab=True)
        return "[ok] closed the action tab"
    return await run("browser_close", body)
