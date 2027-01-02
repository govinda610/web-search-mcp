"""Browser actions: one long-lived background tab in the agent Chrome that an agent can drive with refs.
Snapshot = flat list of `[ref] role "name"` lines (ref = Chrome backendNodeId, `f1e12` inside iframes).
Actions print only what changed. Page text is wrapped in nonce markers; consequential actions need a
native macOS "Allow" click (BROWSER_CONFIRM=always|consequential|never); every action is audited.
Design: full_control/research/R-028-browser-actions-dec2026.md section 5."""
import asyncio
import contextlib
import contextvars
import hashlib
import json
import os
import re
import secrets
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlparse

import chrome
import fetch
import hostenv
import procedures
import profiles
import store

NONCE = secrets.token_hex(8)
OBJECTS = "wsm-browser"  # Chrome keeps every node we resolve until this group is released (each action starts by it)  # per process: a page can't guess it, so it can't fake a boundary
ROLES = {"link", "button", "textbox", "searchbox", "combobox", "checkbox", "radio", "menuitem", "menuitemcheckbox",
         "menuitemradio", "option", "tab", "switch", "slider", "spinbutton", "treeitem"}
CONTROLS = {"textbox", "searchbox", "combobox", "checkbox", "radio", "switch", "slider", "spinbutton"}
FLAGS = ("checked", "pressed", "expanded", "selected", "required", "disabled")
CONSEQUENTIAL = re.compile(r"\b(submit|buy|purchase|pay|order|checkout|check out|place|post|publish|send|delete|"
                           r"remove|unsubscribe|confirm|transfer|book|reserve|apply)(s|es|ed|ing|ment|ments)?\b"
                           r"|\b((?:ab)?senden|bewerb(?:en|ung)|kaufen|bestellen|envoyer|postuler|soumettre|acheter|enviar|postular|solicitar|"
                           r"comprar|invia(?:re)?|candidati|verzenden|solliciteren|versturen)\b|(送信|応募|提出|購入|提交|申请|申請|购买|發送|发送|지원하기|제출)", re.IGNORECASE)
SECRET_FIELD = re.compile(r"password|passcode|card ?(?:number|num|no\b)|credit card|debit card|cvv|cvc|ssn|social security|otp|2fa|one.time|pin\b|account number", re.IGNORECASE)
CLICKABLE = {"button", "link", "menuitem", "menuitemcheckbox", "menuitemradio", "tab", "switch", "checkbox", "radio",
             "clickable"}
OPEN_LINES, ACTION_LINES, STATE_CHARS, NEW_TEXT_LINES, EVAL_SHOWN = 60, 25, 8000, 8, 3000


class BrowserError(Exception):
    """A message written for the agent: what went wrong and what to call next."""


class _State:
    """One client's tabs and what we know about its current page. Every agent (a pi session, a Claude Code
    window, a `ws` shell, an Agent-tab run) has its own, so one agent's tabs, element numbers and dialogs never
    disturb another's. What they share is Chrome itself, its logins and the one connection to it."""

    def __init__(self, key: str):
        self.key = key
        self.profile = profiles.current()  # whose Chrome its tabs are in
        self.lock = asyncio.Lock()   # one action at a time per client; different clients run in parallel
        self.used = time.time()
        self.page = self.cdp = None
        self.tabs = {}          # tab id ("t1") -> Page; the agent's own tabs, never the user's
        self.cdps = {}          # Page -> its CDP session
        self.tids = {}          # Page -> Chrome target id (to recognise tabs our tabs open)
        self.recs = {}          # Page -> browser_devtools.Recorder (network and console log)
        self.isolated = set()   # tab ids opened without the logins (browser(action='new_tab', isolated=true))
        self.context_id = ""    # the browser context those tabs live in
        self.cur = ""           # id of the current tab
        self.next_tab = 1
        self.sessions = {}      # frame index -> CDP session that owns that frame's nodes
        self.refs = {}          # ref -> element dict of the last snapshot
        self.old_refs = set()   # refs of earlier documents (for the stale-ref message)
        self.lines = {}         # key -> line shown last time (for changed-only output)
        self.elements = []
        self.doc = None         # (url, performance.timeOrigin) of the document the refs belong to
        self.mutations = -1     # the page's DOM-change counter when the refs were taken
        self.unreachable = 0    # iframes whose content we can't read
        self.downloads = []
        self.pending = 0        # downloads still being saved
        self.notes = []         # dialogs the page raised, tabs it opened
        self.strings = set()    # text of the page seen so far (never typed into password fields)
        self.dialog_plan = None  # {"accept": bool, "text": str, "at": time}: the answer for the next dialog
        self.last_dialog = ""   # the last dialog's message, for the approval question when accepting one
        self.opener = {}        # tab id -> the tab that opened it (closing it goes back there)
        self.text_before = None  # the visible text lines then
        self.checked_url = ""   # the last URL that passed the address check
        self.answering = []     # dialog answers still being sent
        self.blocks = ""        # what the tabs block: "ads", "images", host patterns (browser(action='block'))
        self.injected = {}      # tab id -> ids of the scripts injected into its new documents (browser(action='inject'))
        self.rewriters = {}     # tab id -> the Rewriter changing that tab's responses (browser(action='rewrite'))
        self.recording = {}     # tab id -> the steps run on it since its open or procedure start (procedure save keeps them)


class _Shared:
    """Shared by every client: the one Playwright connection to Chrome, the passwords filled so far (scrubbed from
    everything any client sees) and the popups already handled."""

    def __init__(self):
        self.pw = self.browser = self.bcdp = None
        self.saver = None  # chrome.Downloads: the files the agents' tabs download
        self.downloading = {}  # download id -> (the client whose tab started it, file name)
        self.secrets = set()
        self.foreign = set()
        self.active = 0   # actions running now, all clients: the connection is released only when none is
        self.connect_lock = asyncio.Lock()


class _SharedView:
    """`SH`: the calling profile's _Shared. Each profile (profiles.py) has a Chrome of its own, so a connection of its own."""

    def __getattr__(self, name):
        return getattr(_SHARED.setdefault(profiles.current(), _Shared()), name)

    def __setattr__(self, name, value):
        setattr(_SHARED.setdefault(profiles.current(), _Shared()), name, value)


_SHARED: dict[str, _Shared] = {}
SH = _SharedView()
STATES: dict[str, _State] = {}
CLIENT: contextvars.ContextVar[str] = contextvars.ContextVar("wsm_browser_client", default="default")
_SHARED_NAMES = frozenset(vars(_Shared()))
ACTION_TIMEOUT = int(os.environ.get("BROWSER_ACTION_TIMEOUT", "720"))  # longest: a handoff waits 600 s for the person
LOCK_WAIT = int(os.environ.get("BROWSER_LOCK_WAIT", "120"))  # an action waits this long for the client's previous one
CLIENT_IDLE_FORGET = 3600  # a client with no tabs, unused this long, is forgotten
EVICT_IDLE = int(os.environ.get("BROWSER_EVICT_IDLE", "300"))  # seconds quiet before another agent may take its tabs


HOLD_FOR = 30 * 60  # seconds after the person's last touch: a browser somebody forgot to give back works again
HELD: dict[str, float] = {}  # profile -> until when the person keeps their browser to themselves (state/holds.json, so a restart keeps it)
# "linkedin-send" in BROWSER_OFF_LIMITS: the Send button, the message box, and a script or raw call that could press them
LINKEDIN_SEND = (r'linkedin\.com/\S* .*(button "Send"|"Write a message)|linkedin\.com/\S* (run this script|call the Chrome DevTools|change what)'
                 r"[\s\S]*(\.click\b|submit\b|dispatchEvent|(Keyboard|Mouse|Pointer|Input)Event|\bInput\.|fetch\(|XMLHttpRequest|sendBeacon|execCommand)")
OFF_LIMITS = os.environ.get("BROWSER_OFF_LIMITS", "").replace("linkedin-send", LINKEDIN_SEND)  # a pattern on 'ADDRESS ACTION': steps no agent may take, whatever BROWSER_CONFIRM says


def hold(on: bool) -> None:
    """The person stops every agent in their browser, or lets them go on (the sign-in page, Kabootar's Stop)."""
    name, until = profiles.current(), time.time() + HOLD_FOR if on else 0
    if on and until - _holds().get(name, 0) < 30:
        return  # noted a moment ago: their every click comes here
    HELD[name] = until
    store.save_json(store.STATE / "holds.json", {n: u for n, u in HELD.items() if u > time.time()})


def _holds() -> dict[str, float]:
    if not HELD:
        HELD.update(store.load_json(store.STATE / "holds.json") or {"": 0})  # "": read, and nobody holds one
    return HELD


def held() -> bool:
    return _holds().get(profiles.current(), 0) > time.time()


def _require_free() -> None:
    if held():
        raise BrowserError("STOPPED: the person has taken over this browser. Do nothing more in it and don't try again: end this piece of work, "
                           "say in one line where you stopped, and wait until they give it back.")


def _agents_tabs(profile: str) -> dict:
    """Chrome id of every tab an agent has open in this profile -> the client's state."""
    return {tid: st for st in list(STATES.values()) if st.profile == profile for tid in list(st.tids.values())}


def _door():
    """This profile's door (door.py), started on first use; None when it has none."""
    import door

    profile = profiles.current()

    def tell(tab: str, text: str) -> None:
        st = _agents_tabs(profile).get(tab) or max((st for st in STATES.values() if st.profile == profile), key=lambda st: st.used, default=None)
        if st:
            st.notes.append(text)
    return door.of(profile, chrome.endpoint() or "", tabs=lambda: _agents_tabs(profile), tell=tell)


async def _door_shut() -> bool:
    """Whether the door holds what leaves now. A profile that should have one never works without it."""
    door = _door()
    if door is None:
        return False
    for _ in range(100):
        if door.up:
            return True
        await asyncio.sleep(0.1)
    raise BrowserError("NOT DONE: the check on what leaves this browser isn't up yet. Nothing ran; try again in a minute.")


async def _door_answers() -> None:
    """Wait until what this client's tabs are sending has been let out or held back, so the answer of a step says which."""
    door = _door()
    if door and door.busy(list(S.tids.values())):
        for _ in range(600):
            await asyncio.sleep(0.1)
            if not door.busy(list(S.tids.values())):
                await asyncio.sleep(0.5)  # the page takes it in
                return


def _state() -> _State:
    """The calling client's state (the client is set by the tool layer from the request)."""
    key = CLIENT.get()
    st = STATES.get(key)
    if st is None:
        now = time.time()
        for old in [k for k, v in STATES.items() if not _open_count(v) and now - v.used > CLIENT_IDLE_FORGET]:
            del STATES[old]
        st = STATES[key] = _State(key)
    st.used = time.time()
    return st


class _View:
    """`S`: attribute access goes to the calling client's _State, except the shared parts (_Shared)."""

    def __getattr__(self, name):
        return getattr(SH if name in _SHARED_NAMES else _state(), name)

    def __setattr__(self, name, value):
        setattr(SH if name in _SHARED_NAMES else _state(), name, value)


S = _View()
MAX_ACTION_TABS = int(os.environ.get("BROWSER_MAX_TABS", "5"))             # per client
MAX_TABS_TOTAL = int(os.environ.get("BROWSER_MAX_TABS_TOTAL", "12"))      # across every client


def _clean(text, limit=80) -> str:
    """Page text made safe to show: one line, no quotes or boundary characters, shortened."""
    text = re.sub(r"[‹›\s]+", " ", str(text or "")).replace('"', "'").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def fence(text: str) -> str:
    """Page-controlled text between nonce markers; the page can't write a marker of its own (‹› are replaced)."""
    text = str(text).replace("‹", "<").replace("›", ">")
    return f"‹page:{NONCE}›\n{text}\n‹/page:{NONCE}›"


def audit(tool: str, outcome: str, **fields) -> None:
    """One JSON line per action. Callers pass secret values as None; they are never written."""
    row = {"time": datetime.now(UTC).isoformat(timespec="seconds"), "client": CLIENT.get(), "tool": tool,
           "url": S.page.url if S.page and not S.page.is_closed() else "", "outcome": outcome, **fields}
    path = profiles.state_dir() / "browser-actions.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


async def _ask_user(text: str) -> bool | None:
    """Allow/Deny from the user: a native dialog on a Mac, an approval on the search page on a server (see
    hostenv.ask_or_pending). None = not answered yet (the question stays open); denies on any error."""
    return await hostenv.ask_or_pending(text, "Browser action needs your approval")


# A page that only signs somebody in or makes an account: a password box, or nothing to fill in but an email address, and
# nowhere to put a file or a longer text. The approvals audit needs to tell its "Submit" from an application's.
ACCOUNT_FORM = """() => {
  const seen = [...document.querySelectorAll('input, textarea, select')].filter(e => e.offsetParent && !['hidden', 'checkbox', 'radio', 'submit', 'button', 'search', 'image'].includes(e.type));
  if (!seen.length || seen.length > 5 || document.querySelector('input[type=file]') || seen.some(e => e.tagName === 'TEXTAREA')) return false;
  const mail = e => e.type === 'email' || /e-?mail|user-?name/i.test([e.name, e.id, e.autocomplete, e.placeholder, e.getAttribute('aria-label')].join(' '));
  return seen.some(e => e.type === 'password') || seen.every(mail);
}"""


async def _account_form() -> bool:
    with contextlib.suppress(Exception):
        return bool(await S.page.evaluate(ACCOUNT_FORM))
    return False


async def gate(tool: str, action: str, consequential: bool, force: bool = False, words: set | None = None, **log) -> str:
    """"" when the action may go ahead, else the text to return to the agent. force: ask even under
    BROWSER_CONFIRM=never (scripts have their own switch, BROWSER_EVAL). words: what made it consequential; when they
    are only delete/remove and the page shows no sign of a signed-in user, it goes ahead (see ACCOUNT_ONLY).
    BROWSER_CONFIRM=never is the owner's choice for the owner's agents: any other profile's person is still asked."""
    _require_free()  # a step of several parts stops before the part that counts
    if OFF_LIMITS and re.search(OFF_LIMITS, f"{S.page.url if S.page else ''} {action}", re.IGNORECASE):
        audit(tool, "off_limits", action=action, **log)
        raise BrowserError(f"NOT DONE: {action} is off limits for agents on this site (BROWSER_OFF_LIMITS). Ask through the way your instructions name for it.")
    if tool != "browser_rewrite" and await _door_shut():  # what it sends is looked at on the way out, so a name decides nothing here
        await _door().step(S.tids.get(S.page, ""), action)
        if consequential:
            audit(tool, "door", gated=False, action=action, **log)
        return ""
    mode = os.environ.get("BROWSER_CONFIRM", "consequential").lower()
    if mode == "never" and not profiles.is_owner():
        mode = "consequential"
    if not force and (mode == "never" or (mode != "always" and not consequential)):
        if consequential:  # nobody is asked; logged so an approvals audit can compare it with what was approved
            log.update({"account": True} if await _account_form() else {})
            audit(tool, "unasked", gated=False, action=action, **({"words": sorted(words)} if words else {}), **log)
        return ""
    if not force and mode != "always" and words and words <= ACCOUNT_ONLY and not _BIG_DELETE.search(action):
        log["signed_in"] = await signed_in_here()
        if not log["signed_in"]:
            audit(tool, "allowed", gated=False, action=action, reason="signed out: nothing of the user's to delete", **log)
            return ""
    if not force and mode != "always" and tool in ("browser_click", "browser_press") and await _account_form():
        audit(tool, "allowed", gated=False, action=action, reason="signing in", account=True, **log)  # a sign-in sends nothing of theirs
        return ""
    site = urlparse(S.page.url).hostname or S.page.url
    answer = await _ask_user(f"Allow this on {site}?\n\n{action}")
    _require_free()  # they may have taken the browser while this waited for its answer
    if answer:
        audit(tool, "allowed", gated=True, action=action, **log)
        return ""
    if answer is None:
        audit(tool, "pending", gated=True, action=action, **log)
        return ("NOT DONE: this needs the user's approval and they haven't answered yet (they were asked "
                + ("in a dialog on the Mac" if hostenv.IS_MAC and hostenv._approval_mode() == "dialog" else "on the search page")
                + "). Nothing ran. Carry on without it (read, state and network show the page), or tell the user what "
                "you are waiting for; once they allow it, the same call with exactly the same arguments goes through. "
                f"Waiting for: {action[:200]}")
    audit(tool, "declined", gated=True, action=action, **log)
    return f"The user declined: {action}"


# --- connection -------------------------------------------------------------------------------

# Counts the page's DOM changes, so an action that can't change the document (scroll, hover, wait) can skip
# re-reading the whole accessibility tree: 4.5 s on a page with thousands of links.
CHANGE_COUNTER = """(() => { if (window.__wsm) return; window.__wsm = {n: 0};
try { new MutationObserver(ms => { for (const m of ms) {  // restyling (class, style: a sticky header while scrolling) isn't a change
  if (m.type !== 'attributes' || (m.attributeName !== 'class' && m.attributeName !== 'style')) { window.__wsm.n++; break; } } })
  .observe(document, {subtree: true, childList: true, attributes: true, characterData: true}); } catch (e) {} })();"""

BLOCK_SETS = {
    "images": [f"*.{ext}*" for ext in ("png", "jpg", "jpeg", "gif", "webp", "avif", "svg", "ico", "bmp")],
    "media": [f"*.{ext}*" for ext in ("mp4", "webm", "m3u8", "mpd", "mp3", "ogg", "m4a")],
    "fonts": [f"*.{ext}*" for ext in ("woff", "woff2", "ttf", "otf")],
    "ads": [f"*://*.{host}/*" for host in (
        "doubleclick.net", "googlesyndication.com", "googleadservices.com", "google-analytics.com",
        "googletagmanager.com", "googletagservices.com", "adnxs.com", "adsrvr.org", "amazon-adsystem.com",
        "taboola.com", "outbrain.com", "criteo.com", "criteo.net", "scorecardresearch.com", "quantserve.com",
        "hotjar.com", "mixpanel.com", "segment.io", "segment.com", "fullstory.com", "optimizely.com",
        "facebook.net", "ads-twitter.com", "snap.licdn.com", "px.ads.linkedin.com", "pubmatic.com",
        "rubiconproject.com", "openx.net", "casalemedia.com", "media.net", "bing.com/bat", "clarity.ms",
        "newrelic.com", "nr-data.net", "sentry.io", "branch.io", "adform.net", "moatads.com")],
}


def block_patterns(spec: str) -> list[str]:
    """The URL patterns a block spec stands for: "ads images", "fonts,tracker.example.com", "" = nothing."""
    out = []
    for word in re.split(r"[\s,]+", (spec or "").strip().lower()):
        if word in BLOCK_SETS:
            out += BLOCK_SETS[word]
        elif "." in word and "/" not in word.strip("*."):
            host = word.lstrip("*.").split(":")[0]
            out += [f"*://{host}/*", f"*://*.{host}/*"]
        elif word and word not in ("off", "none", "clear"):
            raise BrowserError(f"can't block {word!r}: use ads, images, media, fonts, or a host like tracker.example.com "
                               "(off clears)")
    return out


async def _apply_blocks(cdp, spec: str) -> None:
    patterns = block_patterns(spec)
    try:
        await cdp.send("Network.setBlockedURLs", {"urlPatterns": [{"urlPattern": p, "block": True} for p in patterns]})
    except Exception:  # noqa: BLE001 - an older Chrome knows only the plain list
        await cdp.send("Network.setBlockedURLs", {"urls": patterns})


def _host_matches(host: str, pattern: str) -> bool:
    pattern = pattern.strip().lower().lstrip("*.")
    return bool(pattern) and (host == pattern or host.endswith("." + pattern))


def _host_policy(url: str) -> None:
    """BROWSER_ALLOW_HOSTS (only these sites and their subdomains) and BROWSER_DENY_HOSTS (never these): a rail for
    a shared or public server, on top of the private-address check."""
    host = (urlparse(url).hostname or "").lower()
    if not host or not url.startswith("http"):
        return
    allow = [h for h in os.environ.get("BROWSER_ALLOW_HOSTS", "").split(",") if h.strip()]
    deny = [h for h in os.environ.get("BROWSER_DENY_HOSTS", "").split(",") if h.strip()]
    if any(_host_matches(host, d) for d in deny):
        raise BrowserError(f"{host} is on this server's deny list (BROWSER_DENY_HOSTS); the browser tool won't go there.")
    if allow and not any(_host_matches(host, a) for a in allow):
        raise BrowserError(f"{host} is not on this server's allowed sites (BROWSER_ALLOW_HOSTS: "
                           f"{', '.join(h.strip() for h in allow)[:150]}); the browser tool only visits those.")


async def _vet(url: str) -> None:
    """Whether the browser tool may go to url: not a private address, and within the host rules."""
    await fetch.check_url(url)
    _host_policy(url)


def _forget_snapshot() -> None:
    """The refs belong to one tab's document; after a switch they are stale."""
    S.old_refs |= set(S.refs)
    S.refs, S.lines, S.elements, S.doc, S.sessions, S.mutations = {}, {}, [], None, {}, -1


def _reset_tabs(st: _State) -> None:
    st.page = st.cdp = None
    st.tabs, st.cdps, st.tids, st.recs, st.cur, st.opener, st.isolated, st.context_id = {}, {}, {}, {}, "", {}, set(), ""
    st.refs, st.old_refs, st.lines, st.elements, st.doc, st.sessions, st.mutations = {}, set(), {}, [], None, {}, -1
    st.dialog_plan = None
    st.recording = {}


async def _release_connection() -> None:
    """Let go of Chrome. Every client's tabs are forgotten with it (they are only valid on this connection)."""
    browser, pw, bcdp = SH.browser, SH.pw, SH.bcdp
    SH.browser = SH.pw = SH.bcdp = None
    if browser and browser.contexts:  # location grants made for emulate(geo=...) must not outlive the agents
        with contextlib.suppress(Exception):
            await browser.contexts[0].clear_permissions()
    for st in _mine():
        _reset_tabs(st)
    saver, unfinished = SH.saver, dict(SH.downloading)
    SH.saver = None
    SH.downloading.clear()
    for st, name in unfinished.values():
        st.pending -= 1
        st.notes.append(f"download {name} was stopped: its tab was closed before it finished")
    try:
        if saver:
            await saver.cancel(unfinished)
            await saver.stop()
        if bcdp:
            await bcdp.detach()  # its isolated browser contexts go with it (disposeOnDetach)
        if browser:
            await browser.close()
        if pw:
            await pw.stop()
    except Exception:  # noqa: BLE001, S110 - Chrome already gone: nothing left to release
        pass


async def _connect() -> None:
    """The shared connection to Chrome, made once however many clients ask at the same moment."""
    async with SH.connect_lock:
        if SH.browser and SH.browser.is_connected():
            return
        await _release_connection()  # a dead connection: forget what belonged to it
        SH.pw, SH.browser = await chrome.connect()
        SH.saver = await _keep_downloads(_SHARED[profiles.current()])
        await SH.saver.expect()


async def _drop(close_tab: bool = False) -> None:
    """Forget this client's tabs (and close them, when close_tab). The connection is released once no client has
    a tab left, so an idle server holds no Playwright process."""
    st, pages, cid = _state(), list(S.tabs.values()), S.context_id
    _reset_tabs(st)
    for page in pages if close_tab else []:
        with contextlib.suppress(Exception):
            if not page.is_closed():
                await page.close()
    if cid and SH.bcdp:
        with contextlib.suppress(Exception):
            await SH.bcdp.send("Target.disposeBrowserContext", {"browserContextId": cid})
    if SH.active <= 1 and not any(_open_count(s) for s in _mine()):  # 1 = this very action
        await _release_connection()


def _mine() -> list[_State]:
    """The calling profile's clients (another profile's tabs are in another Chrome)."""
    return [s for s in STATES.values() if s.profile == profiles.current()]


def _open_count(st: _State) -> int:
    return sum(1 for p in st.tabs.values() if not p.is_closed())


def _total_tabs() -> int:
    """Live tabs across every client (a closed page still in a client's table doesn't count)."""
    return sum(_open_count(s) for s in STATES.values())


def _known_pages() -> set:
    return {p for s in STATES.values() for p in s.cdps}


async def _keep_downloads(shared: _Shared) -> chrome.Downloads:
    """Move the files the agents' tabs download to state/downloads."""
    profile, folder = profiles.current(), profiles.state_dir() / "downloads"

    def tabs() -> dict:
        return {tid: s.cdps[p] for s in STATES.values() if s.profile == profile for p, tid in s.tids.items() if p in s.cdps}

    def begun(guid: str, tab: str, name: str) -> None:
        st = next((s for s in STATES.values() if s.profile == profile and tab in s.tids.values()), None)
        if st:
            st.pending += 1
            shared.downloading[guid] = st, re.sub(r"[^\w.\- ]", "_", name)[:100].lstrip(".") or "download"

    def ended(guid: str, saved: Path | None) -> None:
        if guid in shared.downloading:
            asyncio.ensure_future(keep(*shared.downloading.pop(guid), saved))

    async def keep(st: _State, name: str, saved: Path | None) -> None:
        path = folder / f"{int(time.time())}-{name}"
        try:
            if not saved:
                raise OSError("Chrome stopped it")
            folder.mkdir(parents=True, exist_ok=True)
            await asyncio.to_thread(shutil.move, saved, path)
            st.downloads.append({"name": name, "path": str(path), "bytes": path.stat().st_size})
        except OSError as ex:
            st.notes.append(f"download {name} failed: {str(ex).splitlines()[0][:80]}")
        finally:
            st.pending -= 1
    return await chrome.Downloads(tabs, begun, ended).start(shared.browser)


def _on_dialog(st: _State, dialog) -> None:
    """alert/confirm/prompt: answered the way browser(action='dialog') armed, else dismissed (the safe answer).
    A "leave this page?" check is accepted: the agent asked to navigate. The note is written here, at once, so
    the action that raised the dialog reports it; only an accept that needs the user's OK waits for them."""
    if dialog.type == "beforeunload":  # before the plan is taken: it is meant for the dialog the agent expects
        st.notes.append("the page asked to confirm leaving it; accepted")
        asyncio.ensure_future(dialog.accept())
        return
    msg, plan = _clean(dialog.message, 150), st.dialog_plan
    if plan and time.time() - plan["at"] <= 300 and plan["accept"] and consequential_text(msg) and msg != plan.get("approved"):
        st.answering.append(asyncio.ensure_future(_answer(st, dialog)))  # an accept the user hasn't approved: ask first
        return
    st.dialog_plan = None
    if not plan or time.time() - plan["at"] > 300:
        st.last_dialog = msg
        st.notes.append(f"the page showed a {dialog.type} dialog \"{msg}\": dismissed. To accept it instead, call "
                        f"browser(action='dialog', value='accept'{', text=ANSWER' if dialog.type == 'prompt' else ''}) "
                        "and repeat the action")
        st.answering.append(asyncio.ensure_future(dialog.dismiss()))
        return
    st.notes.append(f"the page showed a {dialog.type} dialog \"{msg}\": {'accepted' if plan['accept'] else 'dismissed'} as asked")
    st.answering.append(asyncio.ensure_future((dialog.accept(plan["text"]) if dialog.type == "prompt" else dialog.accept())
                                              if plan["accept"] else dialog.dismiss()))


async def _answer(st: _State, dialog) -> None:
    """An armed accept for a consequential dialog the user didn't approve: ask, then answer."""
    CLIENT.set(st.key)  # this runs outside the action's task: the approval question is about this client's page
    profiles.PROFILE.set(st.profile)
    msg, kind = _clean(dialog.message, 150), dialog.type
    plan, st.dialog_plan = st.dialog_plan, None
    try:
        accept = not await gate("browser_dialog", f"accept the page's dialog \"{msg}\"", True)
        if accept:
            await (dialog.accept(plan["text"]) if kind == "prompt" else dialog.accept())
        else:
            await dialog.dismiss()
        st.notes.append(f"the page showed a {kind} dialog \"{msg}\": "
                        f"{'accepted' if accept else 'dismissed'}{' as asked' if accept == plan['accept'] else ' (the user declined)'}")
    except Exception:  # noqa: BLE001, S110 - the page or tab went away with the dialog open
        pass


async def _setup(page) -> str:
    """Make page one of this client's tabs: its CDP session, handlers, network/console log. Returns its id."""
    st = _state()
    await _door_shut()  # no page of an agent's before what it sends is held
    cdp = await page.context.new_cdp_session(page)
    await cdp.send("Emulation.setFocusEmulationEnabled", {"enabled": True})  # acts focused; no focus theft
    tid = (await cdp.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
    chrome._tab_ids[page] = tid
    chrome.mark(page, "actions")  # recorded: the janitor closes it once the agent forgets it
    page.on("dialog", lambda d: _on_dialog(st, d))
    st.cdps[page], st.tids[page] = cdp, tid
    try:
        import browser_devtools
        st.recs[page] = await browser_devtools.attach(cdp)
    except Exception:  # noqa: BLE001 - logging is a bonus; the tab works without it
        pass
    with contextlib.suppress(Exception):  # counts DOM changes, so a scroll that changed nothing needn't re-read the page
        await cdp.send("Page.enable")  # without it, Chrome keeps the script but never runs it
        await cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": CHANGE_COUNTER})
        await cdp.send("Runtime.evaluate", {"expression": CHANGE_COUNTER})
        if st.blocks:
            await _apply_blocks(cdp, st.blocks)
    name = f"t{st.next_tab}"
    st.next_tab += 1
    st.tabs[name] = page
    return name


def _use(name: str) -> None:
    """Make tab `name` the one actions apply to."""
    S.page, S.cur = S.tabs[name], name
    S.cdp = S.cdps[S.page]
    _forget_snapshot()


def _live_tabs() -> dict:
    """This client's open tabs, after forgetting the ones that were closed (by the page, the user or the janitor)."""
    for name in [n for n, p in S.tabs.items() if p.is_closed()]:
        page = S.tabs.pop(name)
        S.isolated.discard(name)
        S.recording.pop(name, None)
        for table in (S.cdps, S.tids, S.recs):
            table.pop(page, None)
    return S.tabs


def _next_tab(gone: str) -> str:
    """Where to carry on when tab `gone` closes: the tab that opened it if still open, else the newest."""
    back = S.opener.get(gone)
    return back if back in S.tabs else list(S.tabs)[-1]


def _carry_on() -> bool:
    """The current tab was closed but others are open: continue in its opener or the newest one."""
    if not (S.page and S.page.is_closed() and _live_tabs()):
        return False
    gone = S.cur
    _use(_next_tab(gone))
    S.notes.append(f"tab {gone} was closed; now on tab {S.cur}")
    return True


async def tab():
    """The current action tab, opened in the background on first use (or again after Chrome restarted)."""
    if SH.browser and SH.browser.is_connected():
        if S.page and not S.page.is_closed():
            chrome.mark(S.page, "actions")  # still in use: the janitor closes it only after IDLE_TAB_TTL unused
            return S.page
        if _carry_on():  # the page closed its own tab (window.close)
            return S.page
    await _connect()
    await _room_for_tab()
    page = await chrome.open_tab(SH.browser, kind="actions")
    _use(await _setup(page))
    return S.page


async def _room_for_tab() -> None:
    """Tabs are capped per client and across all of them (every one is a Chrome renderer). At the total cap, the tabs
    of agents that went quiet for EVICT_IDLE seconds are closed to make room (a run that ended without closing)."""
    if len(_live_tabs()) >= MAX_ACTION_TABS:
        raise BrowserError(f"{MAX_ACTION_TABS} tabs are open already; close one with browser(action='close_tab', "
                           "value='t1') first, or open the page in this tab with action='open'.")
    if _total_tabs() >= MAX_TABS_TOTAL:
        now, me = time.time(), _state()
        for other in sorted((s for s in STATES.values() if s is not me and _open_count(s) and now - s.used > EVICT_IDLE),
                            key=lambda s: s.used):
            for page in list(other.tabs.values()):
                with contextlib.suppress(Exception):
                    await page.close()
            _reset_tabs(other)
            other.notes.append("your browser tabs were closed to make room for another agent (you were idle for "
                               f"{EVICT_IDLE // 60}+ minutes); browser(action='open') starts again")
            if _total_tabs() < MAX_TABS_TOTAL:
                return
        raise BrowserError(f"{MAX_TABS_TOTAL} browser tabs are open across all agents, all in use in the last "
                           f"{EVICT_IDLE // 60} minutes; close some (browser(action='close_tab')) or try again shortly.")


# --- snapshot ---------------------------------------------------------------------------------

def _prop(node: dict, name: str):
    for p in node.get("properties", []):
        if p["name"] == name:
            return p["value"].get("value")
    return None


def _parse(nodes: list, fidx: int) -> list[dict]:
    """The AX nodes of one frame as element dicts, in document order, interactive roles and headings only,
    plus the question of a form control (or of a pair of Yes/No buttons, or a group of choices) that its own name doesn't carry."""
    by_id = {n["nodeId"]: n for n in nodes}
    ordered, stack = [], [n for n in reversed(nodes) if "parentId" not in n]  # the AX list isn't in document order
    while stack:
        n = stack.pop()
        ordered.append(n)
        stack += [by_id[c] for c in reversed(n.get("childIds", [])) if c in by_id]
    out, label, question = [], None, ""
    for n in ordered:
        role = (n.get("role") or {}).get("value", "")
        name = ((n.get("name") or {}).get("value") or "").strip()
        if n.get("ignored"):
            continue
        if role == "StaticText":
            parent = (by_id.get(n.get("parentId")) or {}).get("role", {}).get("value", "")
            label = name if 0 < len(name) <= 40 and parent not in ROLES | {"heading", "link"} else None
            if parent in ("LabelText", "Legend"):
                question = question + name if name == "*" else name
            continue
        if role in ("group", "radiogroup") and name:
            question = name
        bid = n.get("backendDOMNodeId")
        if not bid or (role not in ROLES and role != "heading"):
            label = None
            continue
        either = role == "button" and _prop(n, "pressed") is not None  # one of several buttons that answer a question
        if (role in ("textbox", "combobox", "radio") or either) and question:
            label = question if len(question) > len(label or "") or either else label
            question = ""
        if label and (role in CONTROLS or either) and label.lower() not in name.lower() and not (role == "radio" and out and out[-1].get("role") == "radio"):
            out.append({"ref": "", "key": f"{fidx}:label:{label}", "line": f'   text "{_clean(label, 200)}"'})
        label = None
        if not name and role in ("link", "heading", "option", "treeitem"):
            continue  # nothing to tell an agent about it
        ref = str(bid) if fidx == 0 else f"f{fidx}e{bid}"
        line = f'[{ref}] {role} "{_clean(name, 200 if role in CONTROLS else 80)}"'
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


# Runs in the page: elements that act like controls but have no role, so the accessibility tree skips them
# (draggable cards, <div onclick>, pointer-cursor tiles). Visible ones only, at most 60, not inside a real control.
EXTRA = """() => { const out = [], seen = new Set();
const real = 'a,button,input,select,textarea,summary,label,[contenteditable=true],' + ['button', 'link', 'menuitem',
  'menuitemcheckbox', 'menuitemradio', 'option', 'tab', 'checkbox', 'radio', 'switch', 'treeitem', 'slider', 'combobox',
  'textbox', 'searchbox', 'gridcell'].map(r => `[role=${r}]`).join(',');
for (const el of document.body ? document.body.querySelectorAll('*') : []) {
  if (out.length >= 60) break;
  const drag = el.getAttribute('draggable') === 'true';
  if (!drag && !el.hasAttribute('onclick') && !(el.childElementCount <= 3 && getComputedStyle(el).cursor === 'pointer')) continue;
  if (el.matches(real) || el.closest(real) || [...seen].some(s => s.contains(el))) continue;
  const r = el.getBoundingClientRect(); if (r.width < 4 || r.height < 4) continue;
  const text = (el.getAttribute('aria-label') || el.innerText || el.title || el.getAttribute('alt') || '').trim().replace(/\\s+/g, ' ');
  if (!drag && !text) continue;
  if (!drag && el.parentElement && getComputedStyle(el.parentElement).cursor === 'pointer' && !el.hasAttribute('onclick')) continue;
  seen.add(el); out.push(el);
} return out; }"""


async def _extra_controls(known: set) -> list[dict]:
    """Element dicts for EXTRA's finds in the main document (role "draggable" or "clickable"): one script, then one
    describeNode per find, sent together."""
    try:
        res = await S.cdp.send("Runtime.evaluate", {"expression": f"(() => {{ const els = ({EXTRA})(); return {{els, "
                               "info: JSON.stringify(els.map(e => [e.getAttribute('draggable') === 'true', (e.getAttribute("
                               "'aria-label') || e.innerText || e.title || e.getAttribute('alt') || '').trim().replace(/\\s+/g, "
                               "' ').slice(0, 80)]))}; })()", "objectGroup": OBJECTS})
        oid = res["result"].get("objectId")
        if not oid:
            return []
        props = {p["name"]: p.get("value") or {} for p in
                 (await S.cdp.send("Runtime.getProperties", {"objectId": oid, "ownProperties": True}))["result"]}
        info = json.loads(props["info"]["value"])
        if not info:
            return []
        items = (await S.cdp.send("Runtime.getProperties", {"objectId": props["els"]["objectId"], "ownProperties": True}))["result"]
        objs = [p["value"]["objectId"] for p in sorted((p for p in items if p["name"].isdigit()), key=lambda p: int(p["name"]))]
        nodes = await asyncio.gather(*[S.cdp.send("DOM.describeNode", {"objectId": o}) for o in objs], return_exceptions=True)
    except Exception:  # noqa: BLE001 - mid-navigation: the accessibility list still stands
        return []
    out = []
    for node, (drag, name) in zip(nodes, info, strict=False):
        if isinstance(node, BaseException):
            continue
        bid = node["node"]["backendNodeId"]
        if str(bid) in known:
            continue
        role, ref = "draggable" if drag else "clickable", str(bid)
        out.append({"ref": ref, "key": ref, "role": role, "name": name, "fidx": 0, "bid": bid,
                    "line": f'[{ref}] {role} "{_clean(name)}"'})
    return out


async def _collect() -> list[dict]:
    """Every frame's elements. Same-process iframes are read through the page session with their frameId;
    cross-origin ones live in their own target (not in the page's frame tree), so each gets a session of its own."""
    page, elements, S.unreachable, S.sessions = S.page, [], 0, {0: S.cdp}
    local_urls = []
    for idx, frame in enumerate(await _frames()):
        args = {"frameId": frame["id"]} if idx else {}
        try:
            nodes = (await S.cdp.send("Accessibility.getFullAXTree", args))["nodes"]
        except Exception:  # noqa: BLE001 - the page is just changing (after a click that worked): it is there in a moment
            await asyncio.sleep(1)
            nodes = (await S.cdp.send("Accessibility.getFullAXTree", {}))["nodes"] if not idx else []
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
    return elements + await _extra_controls({e["ref"] for e in elements if e["ref"]})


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


async def _mutations() -> int:
    """How many DOM changes the page has made (-1: unknown, e.g. frames are involved or the counter isn't there)."""
    if len(S.page.frames) > 1:
        return -1
    try:
        return await asyncio.wait_for(S.page.evaluate("window.__wsm ? window.__wsm.n : -1"), 3)
    except Exception:  # noqa: BLE001 - mid-navigation
        return -1


async def snapshot(cheap: bool = False) -> tuple[bool, list, int]:
    """Take a snapshot. Returns (navigated, new_or_changed_elements, removed_count) against the previous one.
    cheap: for actions that can't change the document (scroll, hover, wait): when the page made no DOM change since
    the last snapshot, the elements are the same, so the tree is not read again."""
    token = await _doc_token()
    count = await _mutations()
    if cheap and count >= 0 and count == S.mutations and S.doc is not None and S.doc == token:
        return False, [], 0
    elements = await _collect()
    S.mutations = count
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
const c = el.closest('button,a,[role=button],[role=link],[role=menuitem],input,[onclick]') || el;
if (f) { const s = f.querySelector('button:not([type=button]):not([type=reset]),input[type=submit],input[type=image]');
  if (s) sub = s.innerText || s.value || s.getAttribute('aria-label') || s.title || ''; }
const t = (el.type || '').toLowerCase(); const ac = (el.autocomplete || '').toLowerCase();
return {tag: el.tagName, type: t, text: (c.innerText || (t === 'password' ? '' : c.value) || c.getAttribute('aria-label') || c.title || '').slice(0, 100),
  card: ac.startsWith('cc-') || /card.?(number|num|no\\b)|cc.?num|cvv|cvc|csc|security.?code/i.test((el.name || '') + ' ' + (el.id || '') + ' ' + (el.getAttribute('aria-label') || '')),
  chat: el.isContentEditable || (el.tagName === 'TEXTAREA' && !f),
  submit: sub.slice(0, 100), isSubmit: !!f && ['submit', 'image'].includes((c.type || '').toLowerCase()),
  secret: t === 'password' || ac.startsWith('cc-') || ac.includes('password') || ac === 'one-time-code'};"""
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
        oid = (await sess.send("DOM.resolveNode", {"backendNodeId": bid, "objectGroup": OBJECTS}))["object"]["objectId"]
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
    _carry_on()
    if not S.page or S.page.is_closed():
        raise BrowserError("no page is open. Call browser(action='open', url=...) first.")
    await _check_page_url()  # the page may have moved on its own (a timer, a script) since the last check
    await _follow_popups(switch=False)  # a tab it opened late (after a timer)
    chrome.mark(S.page, "actions")


async def describe(sess, oid: str) -> dict:
    return await _call(sess, oid, "const el = this; " + DESCRIBE)


def what(e: dict) -> str:
    return f'[{e["ref"]}] {e["role"]} "{_clean(e["name"], 50)}"'


def consequential_text(*texts) -> bool:
    return any(CONSEQUENTIAL.search(t or "") for t in texts)


def consequential_words(*texts) -> set:
    return {(m.group(1) or m.group(0)).lower() for t in texts for m in CONSEQUENTIAL.finditer(t or "")}


# Words that can only touch the user's own things (their data on that site). Signed out, a "Remove" or "Delete" acts on
# a page's own widgets or on nothing of theirs, so it needn't wait for the user. Money, sending, posting and submitting
# stay gated everywhere: they reach out (or spend) whether or not anyone is signed in.
ACCOUNT_ONLY = {"delete", "remove"}
_BIG_DELETE = re.compile(r"account|profile|workspace|repositor|project|organi[sz]ation|team|\ball\b|everything|permanent", re.I)
_SIGNED_IN_JS = """() => {
  const words = /\\b(log ?out|sign ?out|my account|your account|account settings)\\b/i;
  for (const el of document.querySelectorAll('a, button, [role=button], [role=menuitem]')) {
    const t = (el.innerText || el.getAttribute('aria-label') || '').trim();
    if ((t.length < 40 && words.test(t)) || /log_?out|sign_?out/i.test(el.getAttribute('href') || '')) return 'logout control';
  }
  for (const store of [localStorage, sessionStorage]) {
    try { for (let i = 0; i < store.length; i++) if (/token|auth|jwt|session|credential/i.test(store.key(i))) return 'stored token'; }
    catch (e) {}
  }
  return '';
}"""
_AUTH_COOKIE = re.compile(r"sess|auth|token|login|logged|remember|li_at|c_user|ds_user|_at$", re.I)
_BOT_COOKIE = re.compile(r"^(__cf_bm|cf_clearance|_cfuvid|__cflb|ak_bmsc|bm_|incap_|visid_incap|nlbi_|reese84|datadome|"
                         r"awsalb|_dd_s)", re.I)  # bot checks and load balancers: set for every visitor


async def signed_in_here() -> str:
    """Why the page looks like it belongs to a signed-in user, or "" when nothing suggests it. Any doubt (an error) counts
    as signed in. Signs: a token-bearing link (an emailed 'manage' link acts as you), a log-out control or account link,
    a token in the page's storage, a persistent cookie the server set (httpOnly, not a bot-check cookie) or one named
    like a login (nauk_at, auth_token). Deliberately broad: a miss lets a Delete through on the user's account, a
    false alarm only asks. Trackers' cookies (optimizelyEndUserId) are written by scripts, so they aren't httpOnly."""
    try:
        url = S.page.url
        if re.search(r"[?&](token|key|auth|code|sig|signature|hash)=|[?&][^=&]+=[A-Za-z0-9_-]{24,}", url, re.I):
            return "a token in the address"
        why = await S.page.evaluate(_SIGNED_IN_JS)
        if why:
            return why
        cookies = (await S.cdp.send("Network.getCookies", {"urls": [url]})).get("cookies", [])
        for c in cookies:
            name = c.get("name", "")
            if (c.get("expires") or -1) > time.time() and (
                    (c.get("httpOnly") and not _BOT_COOKIE.search(name)) or _AUTH_COOKIE.search(name)):
                return f"a cookie the site keeps ({name})"
        return ""
    except Exception:  # noqa: BLE001 - can't tell: treat it as the user's page
        return "unknown"


# Runs with this = the element, scrolled into view: what covers its middle (a cookie banner, a modal), or null.
COVER = """const r = this.getBoundingClientRect(); if (!r.width || !r.height) return null;
const x = r.left + r.width / 2, y = r.top + r.height / 2;
let h = this.ownerDocument.elementFromPoint(x, y);
while (h && h.shadowRoot) { const d = h.shadowRoot.elementFromPoint(x, y); if (!d || d === h) break; h = d; }
if (!h) return null;
const me = this, inside = (a, b) => { for (let n = a; n; n = n.parentNode || n.host) if (n === b) return true; return false; };
if (inside(h, me) || inside(me, h)) return null;
const lab = h.closest && h.closest('label'); if (lab && (lab.control === me || inside(me, lab))) return null;
if (me.labels && [...me.labels].some(l => inside(h, l))) return null;
const c = (h.closest && h.closest('[role=dialog],[role=alertdialog],dialog,[aria-modal=true]')) || h;
const name = (c.getAttribute('aria-label') || c.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 70);
return c.tagName.toLowerCase() + (c.id ? '#' + c.id : '') + (name ? ' "' + name + '"' : '');"""
MODIFIER_BITS = {"alt": 1, "option": 1, "control": 2, "ctrl": 2, "meta": 4, "cmd": 4, "command": 4, "shift": 8}


def modifier_mask(modifiers: str) -> int:
    """"Control+Shift" (or "ctrl, shift") as CDP's modifier bit mask."""
    mask = 0
    for word in re.split(r"[+,\s]+", (modifiers or "").strip().lower()):
        if word and word not in MODIFIER_BITS:
            raise BrowserError(f"unknown modifier {word!r}: use Control, Shift, Alt, Meta (Cmd on a Mac)")
        mask |= MODIFIER_BITS.get(word, 0)
    return mask


class Covered(BrowserError):
    """The element's middle is under another element: a real click would hit that instead."""


async def center(sess, oid: str) -> tuple[float, float] | None:
    """The middle of the element's first box after scrolling it into view, or None when it has no box."""
    await _call(sess, oid, "this.scrollIntoView({block: 'center', inline: 'center'});")
    return await _quad_center(sess, oid)


async def _quad_center(sess, oid: str) -> tuple[float, float] | None:
    """The middle of the element's first box where it is now (viewport coordinates), or None."""
    quads = (await sess.send("DOM.getContentQuads", {"objectId": oid})).get("quads")
    if not quads:
        return None
    xs, ys = quads[0][0::2], quads[0][1::2]
    return sum(xs) / 4, sum(ys) / 4


async def mouse_click(sess, x: float, y: float, clicks: int = 1, button: str = "left", modifiers: int = 0) -> None:
    _require_free()
    await sess.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "modifiers": modifiers})
    for n in range(1, clicks + 1):
        for kind in ("mousePressed", "mouseReleased"):
            await sess.send("Input.dispatchMouseEvent", {
                "type": kind, "x": x, "y": y, "button": button, "clickCount": n, "modifiers": modifiers,
                "buttons": {"left": 1, "right": 2, "middle": 4}[button] if kind == "mousePressed" else 0})


async def click_node(sess, oid: str, clicks: int = 1, button: str = "left", modifiers: int = 0,
                     force: bool = False) -> None:
    """A real mouse click at the middle of the element, scrolled into view (a script click if it has no box, or
    with force). Raises Covered when something else sits on top of it, instead of clicking that by mistake."""
    point = await center(sess, oid)
    if point is None or force:
        await _call(sess, oid, "this.click();")
        return
    cover = await _call(sess, oid, COVER)
    if cover:
        raise Covered(cover)
    await mouse_click(sess, *point, clicks, button, modifiers)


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


PLACEHOLDER = re.compile(r"\{\{\s*(username|password|new_password)\s*(?::\s*([^}\s]+)\s*)?\}\}", re.IGNORECASE)
CARD_FIELD = re.compile(r"card ?(?:number|num|no\b)|credit card|debit card|cvv|cvc|security code|expir", re.IGNORECASE)


def _forms(secret: str) -> set[str]:
    """A secret as it may appear in an answer: as typed, URL-encoded (a form post), JSON-escaped, base64."""
    import base64
    from urllib.parse import quote, quote_plus
    raw = base64.b64encode(secret.encode()).decode()
    return {f for f in (secret, quote(secret, safe=""), quote_plus(secret), json.dumps(secret)[1:-1],
                        raw, raw.rstrip("=")) if len(f) >= 4}


def scrub(text: str) -> str:
    """Every password filled in this session replaced by [redacted], wherever it shows up (page text, a script's
    result, a request body): the model must never see one."""
    for form in sorted({f for secret in SH.secrets for f in _forms(secret)}, key=len, reverse=True):
        text = text.replace(form, "[redacted]")
    return text


def _hidden(e: dict, d: dict, value: str, secret: bool) -> bool:
    """Whether a typed value is kept out of answers and the audit log: the agent said so, a password-like field,
    or a saved login."""
    return secret or d["secret"] or bool(SECRET_FIELD.search(e["name"])) or bool(PLACEHOLDER.search(value or ""))


def _stored(text: str, d: dict, e: dict, hidden: bool) -> str:
    """The value a recorded step keeps: as typed, unless it is hidden. A password is never kept: {{password}}, which a
    replay fills from the saved login, as login does. Any other hidden value becomes a param named after its field."""
    if not hidden or PLACEHOLDER.search(text or "") and "new_password" not in text.lower():
        return text
    if d["type"] == "password":
        return "{{password}}"
    return "{{" + procedures.slug(e["name"]) + "}}"


def _secrets_mode() -> str:
    """BROWSER_SECRETS: allow (default) = a password the agent types itself needs no approval; ask = it does."""
    return os.environ.get("BROWSER_SECRETS", "allow").lower()


def _new_login(host: str, username: str | None, safe: bool, d: dict) -> str:
    """Make up and save a login for a site that has none yet. Returns the site it is saved for."""
    import credentials

    site = credentials._norm(host)
    if not username or username in ("EMAIL", "USERNAME", "NAME"):  # the word from the help text, not theirs
        raise BrowserError("say whose account it is, with their real address: {{new_password:nora@example.com}}")
    if not safe or d["type"] != "password":
        raise BrowserError("refused: {{new_password}} only goes into a password field on an HTTPS page")
    known = credentials.sites().get(site)
    if known is None:
        credentials.save(site, username, credentials.invent())
    elif known.lower() != username.lower():
        raise BrowserError(f"there is a saved login for {site} already, as {known}: sign in with browser(action='login')")
    return site


async def _resolve(value: str, sess, oid: str, d: dict) -> tuple[str, str]:
    """Fill {{username}} / {{password}} (or {{password:site}}) from the saved logins. Returns (value, site) with
    site "" when there was no placeholder. A login is used only on its own site, over HTTPS, and a password only
    goes into a password field: a lookalike page, an iframe from elsewhere or a comment box never gets it.
    {{new_password:EMAIL}} is for a new account: a password made up here, saved for this site under that name before it is
    typed, and never shown. Typing it again (the "repeat password" box, a second try) gives the same one."""
    if not PLACEHOLDER.search(value or ""):
        return value, ""
    import credentials

    where, posts_to = await _call(sess, oid, "return [this.ownerDocument.location.href, this.form ? this.form.action : ''];") \
        or [S.page.url, ""]
    url = urlparse(where)
    host = (url.hostname or "").lower()
    loopback = host in ("127.0.0.1", "localhost", "::1") and os.environ.get("FETCH_ALLOW_PRIVATE") == "1"
    used = set()

    def fill(m):
        kind, wanted = m.group(1).lower(), m.group(2)
        if kind == "new_password":
            kind, wanted = "password", _new_login(host, wanted, url.scheme == "https" or loopback, d)
        site = credentials._norm(wanted) if wanted else credentials.match(host)
        if not site or site not in credentials.sites():
            saved = ", ".join(credentials.sites()) or "none yet"
            raise BrowserError(f"no saved login for {wanted or host}. Saved: {saved}. The user adds one in a "
                               f"terminal: uv run setup_cli.py login-save {wanted or host}")
        if not credentials.covers(site, host):
            raise BrowserError(f"refused: the saved login for {site} is only filled on {site}, and this field is on "
                               f"{host or where[:60]}. Open the real {site} login page.")
        if url.scheme != "https" and not loopback:
            raise BrowserError(f"refused: {host} is not using HTTPS, so the login for {site} is not filled in.")
        action = urlparse(posts_to)
        if posts_to and not (credentials.covers(site, action.hostname or "")
                             and (action.scheme == "https" or loopback)):  # a form that sends it elsewhere
            raise BrowserError(f"refused: this form sends what is typed to {action.hostname or posts_to[:60]}, not to "
                               f"{site}, so the login for {site} is not filled in.")
        if kind == "password" and d["type"] != "password":
            raise BrowserError("refused: {{password}} only goes into a password field (type=password), and this is "
                               f"a {d['tag'].lower()} {d['type'] or ''}. Use {{{{username}}}} here.")
        entry = credentials.get(site)
        if not entry:
            raise BrowserError(f"the saved login for {site} could not be read (Keychain locked?)")
        used.add(site)
        secret = entry[1] if kind == "password" else entry[0]
        if kind == "password":
            SH.secrets.add(secret)
        return secret
    return PLACEHOLDER.sub(fill, value), ",".join(sorted(used))


async def logins() -> str:
    """The saved logins (site and username, never a password) and whether the current page is one of them."""
    import credentials

    async def body(info):
        saved = credentials.sites()
        here = credentials.match(urlparse(S.page.url).hostname or "") if S.page and not S.page.is_closed() else None
        if not saved:
            return ("No saved logins. The user adds one in a terminal (the password never goes through the agent): "
                    "uv run setup_cli.py login-save SITE")
        lines = [f"{'*' if s == here else ' '} {s}  ({u or 'no username'})" for s, u in sorted(saved.items())]
        tail = (f"\nThe current page is {here}: browser(action='login') signs in." if here else
                "\nOn a saved site's login page: browser(action='login'), or type {{username}} / {{password}}.")
        return f"{len(saved)} saved login(s):\n" + "\n".join(lines) + tail
    return await run("browser_logins", body)


# Runs with this = a text input: how much it looks like a username field (0 = no sign; a search box scores below 0)
USERISH = """const a = [this.autocomplete, this.name, this.id, this.placeholder, this.getAttribute('aria-label'), this.type]
  .join(' ').toLowerCase(); const f = this.form || this.closest('form');
if (/search|query|\\bq\\b/.test(a) || this.type === 'search') return -5;
let s = 0; if (/username|email|e-mail|login|user|phone|mobile|account|identifier/.test(a)) s += 3;
if (this.type === 'email' || this.type === 'tel') s += 2;
if (f && f.querySelector('input[type=password]')) s += 2;
return s;"""


async def login(site: str = "", submit: bool = True) -> str:
    """Sign in on the current page with a saved login: finds the username and password fields, fills them from
    the vault and submits. Two-step logins (username first, then a password page) take two calls."""
    async def body(info):
        await tab_ready()
        await _sync_doc()
        await snapshot()
        tag = f":{site.strip()}" if site.strip() else ""
        pw, users = None, []
        for e in S.elements:
            if not e["ref"] or e["role"] not in ("textbox", "combobox"):  # never a searchbox
                continue
            sess = S.sessions.get(e["fidx"], S.cdp)
            oid = await _node(sess, e["bid"])
            if not oid:
                continue
            d = await describe(sess, oid)
            if d["type"] == "password":
                pw = pw or (e, sess, oid, d)
            elif d["tag"] == "INPUT" and d["type"] in ("text", "email", "tel", "") and not pw:
                users.append((await _call(sess, oid, USERISH), (e, sess, oid, d)))
        # the username: the field that looks most like one, and only if it clearly is one (in the password's form,
        # or named like a username): a search box or newsletter field is never filled and submitted
        best = max(users, key=lambda u: u[0], default=None)
        user = best[1] if best and best[0] >= (2 if pw else 3) else None
        if not pw and not user:
            raise BrowserError("no login fields on this page. Open the site's sign-in page first "
                               "(browser(action='state', text='sign in|log in') finds the link).")
        lines = []
        for found, kind in ((user, "username"), (pw, "password")):
            if not found:
                continue
            e, sess, oid, d = found
            value, used = await _resolve(f"{{{{{kind}{tag}}}}}", sess, oid, d)
            await set_text(sess, oid, value)
            info["site"] = used
            lines.append(f"{what(e)}: filled {kind} (saved login for {used})")
        if submit:
            await chrome.pace(urlparse(S.page.url).hostname or "")
            await S.page.keyboard.press("Enter")
        step = ("" if pw else "\n(only a username field here: this site asks for the password on the next page. "
                "Press Next if Enter did not, then call browser(action='login') again.)")
        _record(info, {"action": "login", "args": {"site": site, "submit": submit}})
        return await finish(f"[ok] signed in with the saved login{' and pressed Enter' if submit else ''}\n"
                            + "\n".join(lines) + step, OPEN_LINES)
    return await run("browser_login", body)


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
    profiles.touch()  # the profile's Chrome is in use: not idle
    lock = S.lock
    try:  # one action at a time per client; a caller never queues for ever behind one that hung
        await asyncio.wait_for(lock.acquire(), LOCK_WAIT)
    except TimeoutError:
        raise BrowserError(f"your previous browser action is still running after {LOCK_WAIT}s; wait, or start again "
                           "with browser(action='close')") from None
    try:
        _require_free()
    except BrowserError:
        lock.release()
        raise
    SH.active += 1
    try:
        return await asyncio.wait_for(_run_locked(tool, body, info), ACTION_TIMEOUT)
    except TimeoutError:
        audit(tool, "error", error=f"stopped after {ACTION_TIMEOUT}s", **info)
        raise BrowserError(f"the browser action took over {ACTION_TIMEOUT}s and was stopped; the tab may be stuck: "
                           "browser(action='reload'), or close it and open the page again") from None
    finally:
        SH.active -= 1
        lock.release()


async def _run_locked(tool: str, body, info: dict):
    live = S.page and not S.page.is_closed() and SH.browser and SH.browser.is_connected()
    if live:  # objects the previous action resolved: let Chrome free them (long-lived app tabs would grow)
        for sess in {id(x): x for x in (S.cdp, *S.sessions.values()) if x}.values():
            with contextlib.suppress(Exception):
                await sess.send("Runtime.releaseObjectGroup", {"objectGroup": OBJECTS})
    if live and SH.saver:
        await SH.saver.expect()  # any step may start a download, a wait for one included
    if live and tool in _CHANGES_PAGE and await _door_shut():
        await _door().step(S.tids.get(S.page, ""), tool.removeprefix("browser_"))
    S.text_before = await _visible_lines() if tool in _CHANGES_PAGE and live else None
    info["page"] = procedures.page_of(S.page.url) if S.page and not S.page.is_closed() else ""  # where the step runs
    try:
        result = await body(info)
    except (BrowserError, chrome.LoginRequired, fetch.FetchError) as ex:
        audit(tool, "error", error=scrub(str(ex))[:200], **info)
        if SH.secrets and scrub(str(ex)) != str(ex):
            raise BrowserError(scrub(str(ex))) from None
        if isinstance(ex, fetch.FetchError):
            raise BrowserError(str(ex)) from ex
        raise
    except Exception as ex:
        audit(tool, "error", error=f"{type(ex).__name__}: {scrub(str(ex))[:200]}", **info)
        said = scrub(str(ex).splitlines()[0][:200]) if str(ex) else type(ex).__name__
        raise BrowserError(f"{tool} failed: {said}") from None
    if S.notes and isinstance(result, str | tuple):  # notes no answer has shown yet (a late popup, a closed tab)
        extra = "".join(f"\n({note})" for note in S.notes)
        S.notes.clear()
        if isinstance(result, str):
            result += extra
        else:  # (url, title, text) of read: on the text; (text, file) of screenshot: on the text
            at = 2 if tool == "browser_read" else 0
            result = (*result[:at], result[at] + extra, *result[at + 1:])
    if isinstance(result, str):
        result = scrub(result)
    elif isinstance(result, tuple) and result and isinstance(result[0], str):  # (text, file) of a screenshot
        result = (scrub(result[0]), *result[1:])
    if not (isinstance(result, str) and result.startswith("The user declined")):
        audit(tool, "ok", **info)
    return result


def _note(info: dict, e: dict, **extra) -> None:
    info.update(ref=e["ref"], role=e["role"], name=_clean(e["name"], 60), **extra)


def _record(info: dict, step: dict) -> None:
    """Add a step that just succeeded to this tab's log (procedure save keeps it). info["page"] is where it ran."""
    S.recording.setdefault(S.cur, []).append({**step, "page": info.get("page", "")})


async def _settle() -> None:
    await asyncio.sleep(0.4)
    await _door_answers()
    try:
        await S.page.wait_for_load_state("networkidle", timeout=1500)
    except Exception:  # noqa: BLE001, S110 - long-polling pages never go idle
        pass


async def _check_page_url() -> None:
    """SSRF check for wherever the tab ended up (clicks and redirects can move it to a private address)."""
    url = S.page.url
    if url == S.checked_url:
        return
    if url.startswith("http"):
        try:
            await _vet(url)
        except (fetch.FetchError, BrowserError) as ex:
            await S.page.goto("about:blank")
            raise BrowserError(f"the page moved to {url[:80]}, which is not allowed ({ex}); the tab was reset.") from ex
    S.checked_url = url


async def _follow_popups(switch: bool = True) -> None:
    """Tabs our tabs opened (target=_blank links, window.open, sign-in popups), whenever they appeared, become agent
    tabs; the newest is made current so a sign-in popup can still talk to its opener. One browser-level call
    lists every target with its openerId (set even for rel=noopener); the user's own tabs are never touched."""
    if not SH.browser or not SH.browser.is_connected():
        return
    await _browser_cdp()
    ours = {tid: name for name, p in _live_tabs().items() for tid in [S.tids.get(p)] if tid}
    infos = (await SH.bcdp.send("Target.getTargets"))["targetInfos"]
    fresh = {t["targetId"]: ours[t["openerId"]] for t in infos if t.get("type") == "page"
             and t.get("openerId") in ours and t["targetId"] not in ours and t["targetId"] not in SH.foreign}
    if not fresh:
        return
    known = _known_pages()  # every client's tabs: another agent's are never adopted here
    for popup in [p for p in S.page.context.pages if p not in known]:
        try:
            cdp = await popup.context.new_cdp_session(popup)
            tid = (await cdp.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
            await cdp.detach()
        except Exception:  # noqa: BLE001, S112 - closed again already
            continue
        if tid not in fresh:
            continue
        SH.foreign.add(tid)  # handled, whatever happens next
        try:
            await popup.wait_for_load_state("domcontentloaded", timeout=5000)
        except Exception:  # noqa: BLE001, S110 - a slow page: take it as it is
            pass
        url = popup.url
        if url.startswith("http"):
            try:
                await _vet(url)
            except (fetch.FetchError, BrowserError) as ex:
                await popup.close()
                S.notes.append(f"a tab opened at {url[:80]}, which is not allowed ({ex}); it was closed")
                continue
        if len(_live_tabs()) >= MAX_ACTION_TABS or _total_tabs() >= MAX_TABS_TOTAL:
            await popup.close()
            if url.startswith("http"):
                await chrome.goto(S.page, url, 30)
            S.notes.append(f"a new tab opened; {MAX_ACTION_TABS} tabs are open already, so it was loaded in this "
                           "tab instead (browser(action='close_tab') frees one)")
            continue
        name = await _setup(popup)
        S.opener[name] = fresh[tid]
        if switch:  # right after the action that opened it
            _use(name)
            S.notes.append(f"tab {fresh[tid]} opened a new tab {name}, now the current tab "
                           f"(browser(action='switch_tab', value='{fresh[tid]}') goes back)")
        else:  # it appeared later: say so, but don't move the agent off the tab its refs belong to
            S.notes.append(f"tab {fresh[tid]} opened a new tab {name} ({_clean(popup.url, 100)}): "
                           f"browser(action='switch_tab', value='{name}') goes there")


# actions whose answer reports new page text ("Added to cart", "Wrong password"): only they read it first
_CHANGES_PAGE = {"browser_click", "browser_type", "browser_select", "browser_options", "browser_press", "browser_hover",
                 "browser_drag", "browser_scroll", "browser_wait", "browser_form", "browser_upload", "browser_login",
                 "browser_solve"}


async def _visible_lines() -> set | None:
    """The page's visible text lines, to report the text an action adds ("Added to cart", "Wrong password")."""
    try:
        text = await asyncio.wait_for(S.page.evaluate("document.body ? document.body.innerText : ''"), 3)
    except Exception:  # noqa: BLE001 - mid-navigation or a frozen page
        return None
    return {line.strip() for line in text.splitlines() if line.strip()}


async def _new_text(shown: list[str]) -> list[str]:
    """Lines of visible text that appeared with the action and aren't already in the element lines."""
    before = S.text_before
    if before is None:
        return []
    try:
        text = await asyncio.wait_for(S.page.evaluate("document.body ? document.body.innerText : ''"), 3)
    except Exception:  # noqa: BLE001 - mid-navigation or a frozen page
        return []
    seen, out = " ".join(shown), []
    for line in (raw.strip() for raw in text.splitlines()):
        if line and line not in before and len(line) > 1 and _clean(line, 60) not in seen and line not in out:
            out.append(line)
    return [_clean(line, 160) for line in out[:NEW_TEXT_LINES]] + (
        [f"(+{len(out) - NEW_TEXT_LINES} more new lines: browser(action='read'))"] if len(out) > NEW_TEXT_LINES else [])


async def _is_pdf() -> bool:
    """Whether the tab shows a PDF (Chrome's viewer: the page itself has nothing to list)."""
    try:
        return await asyncio.wait_for(S.page.evaluate("document.contentType"), 3) == "application/pdf"
    except Exception:  # noqa: BLE001 - mid-navigation
        return False


async def _login_note() -> None:
    """Hints about the page just opened: a PDF is read with `read`; a sign-in page says how to sign in. (The fetch
    pipeline treats a login page as a wall; for the browser tool it is just a page to act on.)"""
    if await _is_pdf():
        S.notes.append("this tab shows a PDF: browser(action='read') extracts its text (scanned pages are OCRed; "
                       "query= finds the passages about a question)")
        return
    if not await chrome.is_login_wall(S.page):
        return
    import credentials

    host = (urlparse(S.page.url).hostname or "").removeprefix("www.")
    if credentials.match(host):
        S.notes.append(f"this is a sign-in page; a login for {credentials.match(host)} is saved: browser(action='login')")
    else:
        S.notes.append(f"this is a sign-in page and no login for {host} is saved. Ask the user to sign in in the "
                       f"agent Chrome (or to save one: uv run setup_cli.py login-save {host}), or type credentials "
                       "the user gave you with secret=true")


async def finish(head: str, limit: int = ACTION_LINES, cheap: bool = False) -> str:
    """Settle, check the page, snapshot, and describe what changed (cheap: see snapshot)."""
    await _settle()
    if S.answering:  # a dialog the action raised: its answer first (the user may be deciding), then the page's reaction
        pending, S.answering = S.answering, []
        await asyncio.wait(pending, timeout=200)
        await _settle()
    await _follow_popups()
    await _check_page_url()
    navigated, added, removed = await snapshot(cheap)
    if navigated and not S.refs:  # caught the blank document between two pages: wait for the new one
        try:
            await S.page.wait_for_load_state("domcontentloaded", timeout=8000)
        except Exception:  # noqa: BLE001, S110 - a slow page: describe what is there
            pass
        await _settle()
        await snapshot()
    parts = [head]
    if navigated:
        await _login_note()
        title = _clean(await S.page.title(), 100)
        lines = [f"url: {S.page.url[:200]}", f"title: {title}"] + [e["line"] for e in S.elements]
        parts[0] += f" -> navigated, {len(S.refs)} elements"
        parts.append(listing(lines, limit + 2, 'browser(action="state", text="word") finds an element'))
    else:
        new_text = await _new_text([e["line"] for e in added])
        if added:
            parts.append(listing([e["line"] for e in added], limit, 'browser(action="state", text="word") finds an element'))
            parts.append(f"({len(added)} new or changed, {removed} gone)")
        if new_text:
            parts.append("new text on the page:\n" + fence("\n".join(new_text)))
        if not added and not new_text:
            parts.append("(no visible change)")
    if S.unreachable:
        parts.append(f"({S.unreachable} iframe(s) not accessible)")
    parts += [f"({n})" for n in S.notes]
    S.notes.clear()
    return "\n".join(parts)


# --- tools ------------------------------------------------------------------------------------

def _target(url: str) -> str:
    return url.strip() if "://" in url else f"https://{url.strip()}"


async def _load(page, url: str, where: str = "") -> None:
    """Load url in page: paced per host, and the error says where it happened."""
    if shut := _door():
        shut.typed_address(S.tids.get(page, ""))
    await chrome.pace(urlparse(url).hostname or "")
    try:
        await chrome.goto(page, url, 30)
    except Exception as ex:
        raise BrowserError(f"could not load {url[:100]}{where}: {str(ex).splitlines()[0][:150]}") from ex
    await asyncio.sleep(0.8)


async def open_url(url: str) -> str:
    async def body(info):
        target_url = _target(url)
        await _vet(target_url)
        page = await tab()
        await _load(page, target_url)
        S.recording[S.cur] = []  # a fresh log: procedure save keeps the steps from here on
        await _check_page_url()
        await _login_note()
        await snapshot()
        info["url"] = page.url
        lines = [e["line"] for e in S.elements]
        head = f"[ok] opened {len(S.refs)} elements"
        body_text = listing([f"url: {page.url[:200]}", f"title: {_clean(await page.title(), 100)}"] + lines,
                            OPEN_LINES + 2, 'browser(action="state", text="word") finds one element; browser(action="state", start=60) continues')
        extra = f"\n({S.unreachable} iframe(s) not accessible)" if S.unreachable else ""
        notes = "".join(f"\n({n})" for n in S.notes)
        S.notes.clear()
        return f"{head}\n{body_text}{extra}{notes}"
    return await run("browser_open", body, requested=url[:200])


async def state(mode: str = "all", find: str = "", start: int = 0, query: str = "") -> str:
    async def body(info):
        await tab_ready()
        navigated, added, removed = await snapshot()
        pos = await S.page.evaluate("[scrollY, document.documentElement.scrollHeight, innerHeight]")
        tabs_note = f", tab {S.cur} of {len(S.tabs)}" if len(S.tabs) > 1 else ""
        head = f"page {S.page.url[:200]}  {len(S.refs)} elements, {_screens(*pos)}{tabs_note}"
        if find.strip():
            try:
                pattern = re.compile(find.strip(), re.IGNORECASE)
            except re.error:
                pattern = re.compile(re.escape(find.strip()), re.IGNORECASE)
            lines = [e["line"] for e in S.elements if e["ref"] and pattern.search(e["line"])]
            return f"{head}, {len(lines)} match {find.strip()!r}\n" + listing(lines, 40, "refine the search word")
        if query.strip():  # the elements most about the question, ranked by the local reranker (no LLM, no regex needed)
            import rerank
            cands = [e for e in S.elements if e["ref"]]
            by_text: dict[str, list] = {}
            for e in cands:
                by_text.setdefault(f'{e["role"]} {e["name"]}', []).append(e)
            ranked = await rerank.arerank(query.strip(), list(by_text), 15)
            lines = [e["line"] for _, text in ranked for e in by_text[text]][:15]
            return f"{head}, the {len(lines)} elements most relevant to {query.strip()!r}\n" + listing(
                lines, 15, "browser(action='state', text=...) filters by words")
        if mode == "changed" and not navigated:
            return head + "\n" + listing([e["line"] for e in added], ACTION_LINES, "browser(action='state', text=...)") + \
                f"\n({removed} gone)"
        lines, size, end = [e["line"] for e in S.elements], 0, start
        while end < len(lines) and size < STATE_CHARS:
            size += len(lines[end]) + 1
            end += 1
        title = f"title: {_clean(await S.page.title(), 100)}"
        text = f"{head}\n" + fence("\n".join([title, *lines[start:end]]))
        if end < len(lines):
            text += f"\n({len(lines) - end} more lines: browser(action='state', start={end}))"
        return text + (f"\n({S.unreachable} iframe(s) not accessible)" if S.unreachable else "")
    return await run("browser_state", body, mode=mode, find=find[:60], query=query[:60])


async def _at(x: float, y: float) -> tuple[dict, object, str]:
    """The element at a viewport point (CSS px, as in an annotated screenshot): (description, session, objectId)."""
    try:
        node = await S.cdp.send("DOM.getNodeForLocation", {"x": int(x), "y": int(y), "includeUserAgentShadowDOM": False})
        oid = (await S.cdp.send("DOM.resolveNode", {"backendNodeId": node["backendNodeId"], "objectGroup": OBJECTS}))["object"]["objectId"]
    except Exception as ex:
        raise BrowserError(f"nothing at x={x}, y={y} (the viewport is the visible part of the page; "
                           "browser(action='screenshot', annotate=true) shows positions)") from ex
    return await describe(S.cdp, oid), S.cdp, oid


def _point_label(d: dict, x: float, y: float) -> str:
    return f'{d["tag"].lower()} "{_clean(d["text"], 40)}" at ({round(x)}, {round(y)})'


async def click(ref, double: bool = False, right: bool = False, modifiers: str = "", new_tab: bool = False,
                force: bool = False, x: float | None = None, y: float | None = None) -> str:
    async def body(info):
        mask, button = modifier_mask(modifiers), "right" if right else "left"
        args = {"double": double, "right": right, "modifiers": modifiers, "new_tab": new_tab}
        if ref in (None, "") and x is not None and y is not None:
            await tab_ready()
            await _sync_doc()
            d, sess, oid = await _at(x, y)
            label = _point_label(d, x, y)
            info.update(point=[round(x), round(y)], name=_clean(d["text"], 60))
            texts = (d["text"], d["submit"] if d["isSubmit"] else "")
            flagged = consequential_text(*texts) or d["tag"] == "IFRAME"
            declined = await gate("browser_click", f"click {label}", flagged,
                                  words=None if d["tag"] == "IFRAME" else consequential_words(*texts), point=[round(x), round(y)])
            if declined:
                return declined
            await chrome.pace(urlparse(S.page.url).hostname or "")
            await mouse_click(S.cdp, x, y, 2 if double else 1, button, mask)
            _record(info, {"action": "click", "args": {**args, "x": x, "y": y}})
            return await finish(f"[ok] click {label}")
        e, sess, oid, note = await target(ref)
        d = await describe(sess, oid)
        _note(info, e)
        texts = (e["name"], d["text"], d["submit"] if d["isSubmit"] else "")
        flagged = e["role"] in CLICKABLE and consequential_text(*texts)
        declined = await gate("browser_click", f"{'open in a new tab' if new_tab else 'click'} {what(e)}", flagged,
                              words=consequential_words(*texts), ref=e["ref"], name=_clean(e["name"], 60))
        if declined:
            return declined
        if new_tab:  # a link opened in a tab of its own, so the current page stays as it is
            href = await _call(sess, oid, "const a = this.closest('a[href]'); return a ? a.href : '';")
            if not href:
                raise BrowserError(f"{what(e)} is not a link, so it can't be opened in a new tab. Click it normally.")
            _record(info, {"action": "click", "target": procedures.target_of(S.elements, e), "args": args})
            return await _open_tab(href, f"opened {what(e)} in a new tab")
        if e["role"] == "link" or d["isSubmit"] or flagged:
            await chrome.pace(urlparse(S.page.url).hostname or "")
        try:
            await click_node(sess, oid, 2 if double else 1, button, mask, force)
        except Covered as c:
            raise BrowserError(f"{what(e)} is covered by {c} (a banner or dialog over the page?), so a click would "
                               "land on that instead. Close or accept it first (browser(action='state', "
                               "text='accept|agree|close|got it|dismiss')), or repeat with force=true to click it "
                               "with a script.") from c
        _record(info, {"action": "click", "target": procedures.target_of(S.elements, e), "args": args})
        return await finish(f"[ok] {note}click {what(e)}")
    return await run("browser_click", body)


async def _fill(sess, oid: str, e: dict, d: dict, value: str, secret: bool, slowly: bool = False) -> str:
    if d["tag"] == "SELECT":
        r = await choose(sess, oid, value)
        if "err" in r:
            raise BrowserError(f"{what(e)}: {r['err']}. Options: {', '.join(r.get('options', []))}")
        return f'selected "{_clean(r["ok"], 40)}"'
    if d["type"] in ("checkbox", "radio"):
        want = str(value).strip().lower() not in ("false", "off", "no", "0", "unchecked", "")
        if want != bool(await _call(sess, oid, "return this.checked;")) and (want or d["type"] == "checkbox"):
            try:
                await click_node(sess, oid)
            except Covered:  # a banner over the box: toggling it by script is the same change
                await _call(sess, oid, "this.click();")
        return "checked" if want else "unchecked"
    if d["type"] == "file":
        raise BrowserError(f"{what(e)} is a file input: use browser(action='upload', ref=..., path=...).")
    value, used = await _resolve(value, sess, oid, d)
    if used:
        await set_text(sess, oid, value)
        return f"filled from the saved login for {used} (hidden)"
    if d["secret"] and await pasted_from_page(value):
        raise BrowserError(f"refused: the value for {what(e)} appears in the page's own text, and a password must "
                           "come from the user, never from a page (a page could get you signed in to someone else's "
                           "account). If the user gave it to you, ask them to save it (uv run setup_cli.py login-save "
                           "SITE) and type {{password}}, or to sign in themselves in the agent Chrome.")
    if slowly:  # one key at a time, for autocomplete boxes that ignore pasted text
        await set_text(sess, oid, "")
        for n, line in enumerate(re.split(r"\r\n?|\n", value)):
            if n and d["tag"] != "INPUT":
                await S.page.keyboard.insert_text("\n")  # never the Enter key: that sends a message or a form, and nobody was asked
            await S.page.keyboard.type(line, delay=60)
        got = await _call(sess, oid, "return this.value !== undefined ? this.value : this.innerText;") or ""
    else:
        got = await set_text(sess, oid, value)
    if secret:
        if len(value) >= 4:
            SH.secrets.add(value)
        return "filled (hidden)"
    shown = f'"{_clean(value, 40)}"'
    return f"filled {shown}" if got == value else f"filled {shown}, the field now holds \"{_clean(got, 40)}\""


async def type_text(ref, text: str, enter: bool = False, secret: bool = False, slowly: bool = False) -> str:
    async def body(info):
        e, sess, oid, note = await target(ref)
        d = await describe(sess, oid)
        hidden = _hidden(e, d, text, secret)
        _note(info, e, value=None if hidden else text[:80])
        card = d["card"] or bool(CARD_FIELD.search(e["name"]))
        raw = not PLACEHOLDER.search(text or "")
        if raw and (card or (d["secret"] and _secrets_mode() == "ask")):
            declined = await gate("browser_type", f"type into the {'card' if card else 'password'} field {what(e)}",
                                  True, ref=e["ref"])
            if declined:
                return declined
        result = await _fill(sess, oid, e, d, text, hidden, slowly)
        _record(info, {"action": "type", "target": procedures.target_of(S.elements, e),
                       "args": {"text": _stored(text, d, e, hidden), "enter": enter, "slowly": slowly}})
        if enter:
            flagged = (consequential_text(d["submit"]) and d["tag"] != "TEXTAREA") or d["chat"]
            sends = f"submits '{_clean(d['submit'], 30)}'" if d["submit"] else "may send what was typed"
            declined = await gate("browser_type", f"press Enter in {what(e)} ({sends}: {_clean(text, 80)!r})",
                                  flagged, ref=e["ref"])
            if declined:
                return declined + f" (the text was already typed: {result})"
            await chrome.pace(urlparse(S.page.url).hostname or "")
            _require_free()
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
        _record(info, {"action": "select", "target": procedures.target_of(S.elements, e), "args": {"value": value}})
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
        base = k.lower().rsplit("+", 1)[-1]  # Control+Enter posts in Gmail, GitHub, Slack...
        activates = base in ("enter", "return", "numpadenter", "space", " ")
        enter_key = base != "space" and base != " "
        flagged = bool(d and activates and (
            (d["tag"] in ("BUTTON", "A") or d["type"] in ("submit", "button")) and consequential_text(d["text"])
            or (enter_key and d["tag"] != "TEXTAREA" and consequential_text(d["submit"]))
            or (enter_key and (d["chat"] or ("+" in k and d["tag"] == "TEXTAREA")))))
        what_is = f'{d["tag"].lower()} "{_clean(d["text"], 40)}"' if d else "the page"
        declined = await gate("browser_press", f"press {k} on {what_is}", flagged, key=k)
        if declined:
            return declined
        if activates:
            await chrome.pace(urlparse(S.page.url).hostname or "")
            _require_free()
        try:
            await S.page.keyboard.press(k)
        except Exception as ex:
            raise BrowserError(f"unknown key {k!r}. Use names like Enter, Tab, Escape, ArrowDown, PageDown, "
                               f"Control+A. ({str(ex).splitlines()[0][:80]})") from ex
        _record(info, {"action": "press", "args": {"key": k}})
        return await finish(f"[ok] press {k} on {what_is}")
    return await run("browser_press", body)


def _screens(y: float, total: float, view: float) -> str:
    """"screen 2 of 7": where a scroll position is, in viewport-heights."""
    view = max(view, 1)
    return f"screen {int(y // view) + 1} of {max(1, -(-int(total) // int(view)))}"


# Runs in the page: scroll the first visible element whose text contains a0 into the middle of the view.
SCROLL_TO_TEXT = """t => { t = t.toLowerCase(); const w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
let n, found = 0, first = null;
while ((n = w.nextNode())) { if (!n.data.toLowerCase().includes(t)) continue;
  const el = n.parentElement; const r = el && el.getBoundingClientRect();
  if (!r || (!r.width && !r.height)) continue; found++; if (!first) first = el; }
if (!first) return null; first.scrollIntoView({block: 'center'});
return [found, scrollY, document.documentElement.scrollHeight, innerHeight]; }"""


async def scroll(amount: int = 800, ref=None, text: str = "", x: float | None = None, y: float | None = None,
                 modifiers: str = "") -> str:
    async def body(info):
        await tab_ready()
        if x is not None and y is not None:  # the mouse wheel at a point: pans a map or list, Ctrl+wheel zooms it
            mask = modifier_mask(modifiers)
            info["point"] = [round(x), round(y)]
            for _ in range(max(1, min(abs(amount) // 120, 20))):  # a notch is 120 px
                await S.cdp.send("Input.dispatchMouseEvent", {
                    "type": "mouseWheel", "x": x, "y": y, "deltaX": 0, "deltaY": 120 if amount > 0 else -120,
                    "modifiers": mask})
            await asyncio.sleep(0.5)
            how = "zoomed" if mask & 2 or mask & 4 else "wheel-scrolled"
            return await finish(f"[ok] {how} at ({round(x)}, {round(y)}) by {amount}", cheap=not mask & 6)
        if text.strip():
            info["text"] = text[:60]
            got = await S.page.evaluate(SCROLL_TO_TEXT, text.strip())
            if not got:
                raise BrowserError(f"no visible text {text.strip()!r} on this page (it may load further down: "
                                   "browser(action='scroll') first, or check the spelling)")
            await asyncio.sleep(0.4)
            _record(info, {"action": "scroll", "args": {"text": text.strip()}})
            return await finish(f"[ok] scrolled to {text.strip()!r} (match 1 of {got[0]}), "
                                f"{_screens(got[1], got[2], got[3])}", cheap=True)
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
        return await finish(f"[ok] scroll {amount}px: now at {round(pos[0])} of {pos[1]} "
                            f"({_screens(pos[0], pos[1], pos[2])}), {left}px left below", cheap=True)
    return await run("browser_scroll", body)


async def hover(ref=None, x: float | None = None, y: float | None = None) -> str:
    """Rest the mouse on an element (menus and tooltips that open on hover)."""
    async def body(info):
        if ref in (None, "") and x is not None and y is not None:
            await tab_ready()
            await _sync_doc()
            d, _, _ = await _at(x, y)
            await S.cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
            info["point"] = [round(x), round(y)]
            return await finish(f"[ok] hover {_point_label(d, x, y)}")
        e, sess, oid, note = await target(ref)
        _note(info, e)
        point = await center(sess, oid)
        if point is None:
            raise BrowserError(f"{what(e)} has no visible box to hover over")
        await sess.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": point[0], "y": point[1]})
        return await finish(f"[ok] {note}hover {what(e)}")
    return await run("browser_hover", body)


async def drag(ref, to=None, x: float | None = None, y: float | None = None) -> str:
    """Drag an element onto another (or to a point): sortable lists, sliders, kanban cards, file drop zones."""
    async def body(info):
        dest_point = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", str(to or ""))
        if ref in (None, "") and x is not None and y is not None and dest_point:  # point to point (maps, canvases)
            await tab_ready()
            await _sync_doc()
            e, sess, start, note = {"ref": "", "role": "point", "name": f"({round(x)}, {round(y)})"}, S.cdp, (x, y), ""
        else:
            e, sess, oid, note = await target(ref)
            start = await center(sess, oid)
        if start is None:
            raise BrowserError(f"{what(e)} has no visible box to drag")
        if dest_point:
            end, dest, note2 = (float(dest_point[1]), float(dest_point[2])), f"({dest_point[1]}, {dest_point[2]})", ""
        elif to not in (None, ""):
            e2, sess2, oid2, note2 = await target(to)
            if sess2 is not sess:
                raise BrowserError("the two elements are in different frames; drag within one frame")
            await _call(sess, oid, "this.scrollIntoView({block: 'nearest'});")  # both in view, if they fit
            await _call(sess2, oid2, "this.scrollIntoView({block: 'nearest'});")
            start, end, dest = await _quad_center(sess, oid), await _quad_center(sess2, oid2), what(e2)
            view = await S.page.evaluate("[innerWidth, innerHeight]")
            if start is None or not (0 <= start[0] <= view[0] and 0 <= start[1] <= view[1]):
                raise BrowserError(f"{what(e)} and {dest} don't fit on the screen together. Scroll so both show and "
                                   "drag to the target's x,y, or use a smaller window (browser(action='device', value='1280x1600')).")
        elif x is not None and y is not None:
            end, dest, note2 = (x, y), f"({round(x)}, {round(y)})", ""
        else:
            raise BrowserError("drag needs to= (the ref to drop on, or 'x,y'), or x and y (a point in the viewport)")
        if end is None:
            raise BrowserError(f"{dest} has no visible box to drop on")
        _note(info, e, to=dest)
        if sess is S.cdp:  # pressing and letting go on one element is a click on it, whatever it is called here
            for spot in (start, end):
                d, _, _ = await _at(*spot)
                if declined := await _gate_press("browser_drag", f"press the mouse on {_point_label(d, *spot)}", "", d):
                    return declined
        elif declined := await _gate_press("browser_drag", f"press the mouse on {what(e)}", e["name"], await describe(sess, oid)):
            return declined
        _require_free()
        if sess is S.cdp:  # Playwright's mouse also performs HTML5 drag-and-drop in Chromium
            mouse = S.page.mouse
            await mouse.move(*start)
            await mouse.down()
            await mouse.move(start[0] + 6, start[1] + 6, steps=3)
            await mouse.move(*end, steps=15)
            await mouse.up()
        else:  # an out-of-process iframe: raw events in its own coordinates
            await sess.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": start[0], "y": start[1], "button": "left", "buttons": 1, "clickCount": 1})
            for i in range(1, 16):
                await sess.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "button": "left", "buttons": 1,
                                                             "x": start[0] + (end[0] - start[0]) * i / 15, "y": start[1] + (end[1] - start[1]) * i / 15})
            await sess.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": end[0], "y": end[1], "button": "left", "buttons": 0, "clickCount": 1})
        return await finish(f"[ok] {note}{note2}drag {what(e)} onto {dest}")
    return await run("browser_drag", body)


async def _gate_press(tool: str, action: str, name: str, d: dict, **log) -> str:
    """The question a click on this element would raise, for the other actions that press the mouse on it."""
    texts = (name, d["text"], d["submit"] if d["isSubmit"] else "")
    return await gate(tool, action, consequential_text(*texts) or d["tag"] == "IFRAME", words=None if d["tag"] == "IFRAME" else consequential_words(*texts), **log)


async def options(ref) -> str:
    """A dropdown's choices: a native <select> is listed; a custom one is clicked open so its options show."""
    async def body(info):
        e, sess, oid, note = await target(ref)
        _note(info, e)
        listed = await _call(sess, oid, """if (this.tagName !== 'SELECT') return null;
            return [...this.options].slice(0, 200).map(o => (o.selected ? '* ' : '  ') + o.label.trim() +
              (o.value && o.value !== o.label.trim() ? ' (value ' + o.value + ')' : '') + (o.disabled ? ' (disabled)' : ''));""")
        if listed is not None:
            return (f"[ok] {note}{what(e)} has {len(listed)} options (* = selected); choose with "
                    f"browser(action='select', ref='{e['ref']}', value=...)\n" + fence("\n".join(_clean(o, 100) for o in listed)))
        declined = await _gate_press("browser_options", f"click {what(e)}", e["name"], await describe(sess, oid), ref=e["ref"])
        if declined:
            return declined
        await click_node(sess, oid)
        return await finish(f"[ok] {note}{what(e)} is a custom dropdown: clicked it open; click one of the options "
                            "listed below (or browser(action='state', text=...) to find one)")
    return await run("browser_options", body)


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
            elif what_for == "gone":  # a spinner or "Loading..." to disappear
                await S.page.get_by_text(value).first.wait_for(state="hidden", timeout=ms)
            elif what_for == "url":
                await S.page.wait_for_url(re.compile(value), timeout=ms)
            else:
                raise BrowserError("what must be one of ms, load, selector, text, gone, url.")
        except BrowserError:
            raise
        except Exception as ex:
            raise BrowserError(f"timed out after {timeout}s waiting for {what_for} {value!r}. The page is at "
                               f"{S.page.url[:150]}; browser(action='state') shows what is there now.") from ex
        _record(info, {"action": "wait", "args": {"what_for": what_for, "value": value, "timeout": timeout}})
        return await finish(f"[ok] waited for {what_for} {value}".rstrip(), cheap=True)
    return await run("browser_wait", body)


async def _by_label(label: str) -> str:
    """The ref of the one form field whose name matches label (fields named rather than numbered)."""
    await tab_ready()
    await _sync_doc()
    if not S.refs:
        await snapshot()
    want = str(label).strip().lower()
    fields = [e for e in S.elements if e["ref"] and e["role"] in CONTROLS]
    exact = [e for e in fields if e["name"].strip().lower() == want]
    hits = exact or [e for e in fields if want in e["name"].lower()]
    if len(hits) == 1:
        return hits[0]["ref"]
    named = ", ".join(what(e) for e in (hits or fields)[:8]) or "none"
    raise BrowserError(f"{'several' if hits else 'no'} fields named {label!r}; "
                       f"use ref instead. {'Matches' if hits else 'Fields'}: {named}")


async def form(fields: list) -> str:
    async def body(info):
        todo = []
        for f in fields:
            label = isinstance(f, dict) and (f.get("label") or f.get("name") or f.get("field"))
            if not isinstance(f, dict) or (f.get("ref") in (None, "") and not label) or "value" not in f:
                raise BrowserError('each field is {"ref": 12, "value": "text"} or {"label": "Email", "value": "..."} '
                                   '(optional "secret": true).')
            e, sess, oid, note = await target(f["ref"] if f.get("ref") not in (None, "") else await _by_label(label))
            todo.append((e, sess, oid, await describe(sess, oid), str(f["value"]), bool(f.get("secret")), note))
        names = ", ".join(f'"{_clean(t[0]["name"], 25)}"' for t in todo)[:200]
        info["fields"] = [{"ref": t[0]["ref"], "role": t[0]["role"], "name": _clean(t[0]["name"], 40)} for t in todo]
        raw = [t for t in todo if not PLACEHOLDER.search(t[4])]
        card = any(t[3]["card"] or CARD_FIELD.search(t[0]["name"]) for t in raw)
        asks = card or (_secrets_mode() == "ask" and any(t[3]["secret"] for t in raw))
        declined = await gate("browser_form", f"fill {len(todo)} field(s) including a {'card' if card else 'password'} "
                              f"field: {names}", asks)
        if declined:
            return declined
        lines, recorded = [], []
        for i, (e, sess, oid, d, value, secret, note) in enumerate(todo):
            hidden = _hidden(e, d, value, secret)
            info["fields"][i]["value"] = None if hidden else value[:80]
            try:
                if i and not await _node(sess, e["bid"]):  # an earlier field re-rendered the form: find it again
                    e, sess, oid, note = await target(e["ref"])
                lines.append(f"{note}{what(e)}: {await _fill(sess, oid, e, d, value, hidden)}")
                recorded.append({"target": procedures.target_of(S.elements, e), "value": _stored(value, d, e, hidden), "secret": hidden})
            except BrowserError as ex:
                done = "\n".join(lines) or "(none)"
                raise BrowserError(f"filling {what(e)} failed: {ex}\nAlready filled:\n{done}") from None
        _record(info, {"action": "form", "fields": recorded})
        return await finish(f"[ok] filled {len(todo)} field(s)\n" + "\n".join(lines))
    return await run("browser_form", body)


def _profile_file(path: str) -> Path:
    """A non-owner profile uploads only its own files (state/profiles/NAME/files, sent from the person's own computer
    by `ws browse upload REF ./file.pdf`, or files its browser downloaded): never anything else on this server."""
    root = profiles.state_dir()
    for folder in ("files", "downloads"):
        base = (root / folder).resolve()
        name = path.strip().removeprefix(f"{folder}/")
        p = (base / name).resolve()
        if p.is_relative_to(base) and p.is_file():
            return p
    raise BrowserError(f"no file {path!r} in this profile's files. Send it from your computer with "
                       "ws browse upload REF ./path/to/file, or give an https:// link to the file.")


def _upload_path(path: str) -> Path:
    if not profiles.is_owner() or path.strip().startswith(("files/", "downloads/")):
        return _profile_file(path)
    p = Path(os.path.expanduser(path))
    home = Path.home()
    if not p.is_absolute() or ".." in p.parts:
        raise BrowserError("upload path must be absolute or start with ~, e.g. ~/Documents/file.pdf")
    p = p.resolve()
    rel = p.relative_to(home) if p.is_relative_to(home) else None
    if rel is None or any(part.startswith(".") for part in rel.parts) or rel.parts[:1] == ("Library",):
        raise BrowserError("refused: uploads only from your home folder, not hidden folders or ~/Library.")
    app = Path(__file__).resolve().parent  # this server's code, .env and state/ (logins, cookies, sessions)
    if p.is_relative_to(app):
        raise BrowserError("refused: files of the web-search server itself (its logins and keys) are never uploaded.")
    if not p.is_file():
        raise BrowserError(f"no such file: {p}")
    return p


UPLOAD_MAX = 25_000_000
_FILE_INPUT_NEAR = """function() { let n = this;
  for (let i = 0; i < 5 && n; i++, n = n.parentElement) { const f = n.querySelector('input[type=file]'); if (f) return f; }
  const l = this.closest('label'); return l && l.control && l.control.type === 'file' ? l.control : null; }"""


async def _nearby_file_input(sess, oid: str) -> int:
    """The backend node id of the file input that belongs to a button or label (hidden inputs are what sites use), or 0."""
    r = await sess.send("Runtime.callFunctionOn", {"objectId": oid, "functionDeclaration": _FILE_INPUT_NEAR})
    found = (r.get("result") or {}).get("objectId")
    if not found:
        return 0
    return (await sess.send("DOM.describeNode", {"objectId": found}))["node"]["backendNodeId"]


async def _fetched_upload(url: str) -> Path:
    """An https link's file saved for one upload: for a server that can't see the user's own disk (a resume kept in
    cloud storage). Public addresses only, 25 MB at most, kept in state/uploads for an hour (a form reads the file when it
    is submitted), under a name taken from the link."""
    import time as _time
    from urllib.parse import unquote, urlparse as _urlparse

    parsed = _urlparse(url)
    if parsed.scheme != "https":
        raise BrowserError("an upload link must be https://")
    final, ctype, data = await fetch.get_checked(url, timeout=40, max_bytes=UPLOAD_MAX + 1)
    if len(data) > UPLOAD_MAX:
        raise BrowserError(f"that file is over {UPLOAD_MAX // 1_000_000} MB")
    if not data or "text/html" in ctype.lower() and not unquote(_urlparse(final).path).lower().endswith((".html", ".htm")):
        raise BrowserError("that link gave a web page (a login or an error), not a file: use a direct download link")
    name = re.sub(r"[^\w.\- ]", "_", unquote(_urlparse(final).path.rsplit("/", 1)[-1])) or "upload.bin"
    folder = profiles.state_dir() / "uploads"
    folder.mkdir(parents=True, exist_ok=True)
    for old in folder.iterdir():
        if _time.time() - old.stat().st_mtime > 3600:
            old.unlink(missing_ok=True)
    target_file = folder / f"{secrets.token_hex(4)}-{name[:80]}"
    target_file.write_bytes(data)
    return target_file


async def upload(ref, path: str) -> str:
    async def body(info):
        e, sess, oid, note = await target(ref)
        remote = path.strip().lower().startswith("https://")
        file = await _fetched_upload(path.strip()) if remote else _upload_path(path)
        d = await describe(sess, oid)
        _note(info, e, file=file.name)
        bid = e["bid"]
        if d["type"] != "file":  # an "Attach"/"Upload resume" button: its file input is hidden next to it
            bid = await _nearby_file_input(sess, oid)
            if not bid:
                raise BrowserError(f"{what(e)} is not a file input and none sits next to it. Look for the element with "
                                   "browser(action='state', text='upload'), or press the button and the file dialog opens.")
        source = f"downloaded from {urlparse(path.strip()).netloc}" if remote else "from this machine"
        declined = await gate("browser_upload", f"send the file {file.name} ({source}) to the website with {what(e)}",
                              True, ref=e["ref"])
        if declined:
            return declined
        if shut := _door():
            shut.attached_file(S.tids.get(S.page, ""), d.get("name") or what(e), file.name, hashlib.sha256(file.read_bytes()).hexdigest())
        await sess.send("DOM.setFileInputFiles", {"files": [str(file)], "backendNodeId": bid})
        _record(info, {"action": "upload", "target": procedures.target_of(S.elements, e), "args": {"path": path}})
        return await finish(f"[ok] {note}upload {file.name} to {what(e)}")
    return await run("browser_upload", body)


async def downloads() -> str:
    async def body(info):
        for _ in range(30 if S.pending else 0):  # a click's download still being saved
            if not S.pending:
                break
            await asyncio.sleep(0.1)
        if not S.downloads:
            return "No downloads yet. Clicking a download link saves the file under state/downloads/."
        return "\n".join(f'{d["path"]}  ({d["bytes"]} bytes)' for d in S.downloads[-20:])
    return await run("browser_downloads", body)


def _rec():
    rec = S.recs.get(S.page)
    if rec is None:
        raise BrowserError("no network/console log for this tab (it was opened before logging started); "
                           "reload it or open the page again")
    return rec


async def network(find: str = "", all_types: bool = False, start: int = 0) -> str:
    """The requests the current tab made: the JSON APIs behind a page are often the cleanest data."""
    import browser_devtools as bd

    async def body(info):
        await tab_ready()
        info["find"] = find[:60]
        return f"tab {S.cur}: {S.page.url[:150]}\n" + fence(bd.network(_rec(), find, all_types, start))
    return await run("browser_network", body)


async def request(index: int, max_chars: int = 4000) -> str:
    import browser_devtools as bd

    async def body(info):
        await tab_ready()
        info["index"] = index
        return fence(await bd.request(_rec(), int(index), max_chars))
    return await run("browser_request", body)


async def console(level: str = "") -> str:
    import browser_devtools as bd

    async def body(info):
        await tab_ready()
        return fence(bd.console(_rec(), level))
    return await run("browser_console", body)


async def eval_js(code: str, ref=None, max_chars: int = 4000) -> str:
    """Run JavaScript in the page (BROWSER_EVAL: ask = the user approves each script (default), allow, off)."""
    import browser_devtools as bd

    async def body(info):
        mode = os.environ.get("BROWSER_EVAL", "ask").lower()
        if mode == "off":
            raise BrowserError("running scripts is off on this machine (BROWSER_EVAL=off). Use read, state, "
                               "network or the other actions.")
        await tab_ready()
        await _sync_doc()
        sess, oid, label = S.cdp, None, "the page"
        if ref not in (None, ""):
            e, sess, oid, _ = await target(ref)
            label = what(e)
        info["code"] = code[:2000]
        if mode != "allow" and await _door_shut():
            await gate("browser_eval", f"run a script on {label}: {code}", True, force=True)
            out = await bd.evaluate(sess, code, oid, max_chars)
            await _settle()  # a form sent by a script leaves only after the script is done
            return f"[ok] ran the script on {label}\n" + fence(out)
        if mode != "allow":
            if len(code) > EVAL_SHOWN:  # the user approves what they can read: all of it
                raise BrowserError(f"the script is {len(code)} characters; at most {EVAL_SHOWN} can be shown to the "
                                   "user for approval. Split it into smaller scripts.")
            proven = await bd.read_only(sess, code, oid, max_chars)
            if proven is not None:
                return f"[ok] ran the script on {label}\n" + fence(proven)
            declined = await gate("browser_eval", f"run this script on {label}:\n\n{code}", True, force=True)
            if declined:
                return declined
        out = await bd.evaluate(sess, code, oid, max_chars)
        return f"[ok] ran the script on {label}\n" + fence(out)
    return await run("browser_eval", body)


async def _approve_code(tool: str, what: str, shown: str, info: dict) -> str:
    """"" when the user has allowed running this (BROWSER_EVAL: ask = each call is shown and approved, allow, off), else
    the text to return. cdp, inject and rewrite are as powerful as eval, so they share its switch and approval."""
    mode = os.environ.get("BROWSER_EVAL", "ask").lower()
    if mode == "off":
        raise BrowserError(f"{tool} is off on this machine (BROWSER_EVAL=off). Use read, state, network or the other actions.")
    info["call"] = shown[:2000]
    if mode != "allow":
        if tool == "cdp" and await _door_shut():
            return await gate(f"browser_{tool}", f"{what}: {shown}", True, force=True)
        if len(shown) > EVAL_SHOWN:
            raise BrowserError(f"this is {len(shown)} characters; at most {EVAL_SHOWN} can be shown to the user for approval. "
                               "Split it up.")
        return await gate(f"browser_{tool}", f"{what}:\n\n{shown}", True, force=True)
    return ""


async def cdp_call(method: str, params: str = "") -> str:
    """One raw Chrome DevTools Protocol call on this tab (see browser_protocol for what is refused)."""
    import browser_protocol as bp

    async def body(info):
        try:
            name, args = bp.check_method(method), bp.parse_params(params)
        except ValueError as e:
            raise BrowserError(str(e)) from e
        await tab_ready()
        declined = await _approve_code("cdp", "call the Chrome DevTools Protocol on the page", f"{name} {json.dumps(args)}", info)
        if declined:
            return declined
        try:
            result = await asyncio.wait_for(S.cdp.send(name, args), 20)
        except Exception as e:  # noqa: BLE001 - the protocol's own error says what was wrong with the call
            return f"the call failed: {str(e).splitlines()[0][:300]}"
        return f"[ok] {name}\n" + fence(bp.compact(result))
    return await run("browser_cdp", body)


async def inject(code: str) -> str:
    """Run a script in every new document of this tab before the page's own scripts, and in the current one now.
    "" lists what is injected; "off" removes it."""
    async def body(info):
        await tab_ready()
        ids = S.injected.setdefault(id(S.page), [])
        want = (code or "").strip()
        if not want:
            return f"injected scripts in this tab: {len(ids)}. Add one with code='...'; code='off' removes them."
        if want.lower() == "off":
            for sid in ids:
                with contextlib.suppress(Exception):
                    await S.cdp.send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": sid})
            n = len(ids)
            S.injected[id(S.page)] = []
            return f"[ok] removed {n} injected script(s); the current page keeps what they already did until it reloads"
        if len(ids) >= 5:
            raise BrowserError("5 scripts are already injected in this tab: code='off' removes them first")
        declined = await _approve_code("inject", "run this script in every page this tab loads, before the page's own scripts", want, info)
        if declined:
            return declined
        added = await S.cdp.send("Page.addScriptToEvaluateOnNewDocument", {"source": want})
        ids.append(added["identifier"])
        import browser_devtools as bd

        now = await bd.evaluate(S.cdp, want)  # the current document too: the script is for every page from here on
        return f"[ok] injected (new documents of this tab run it first; {len(ids)} active). Now, in this page:\n" + fence(now)
    return await run("browser_inject", body)


async def rewrite(spec: str) -> str:
    """Change what this tab's page receives (see browser_protocol). "" lists the rules, "off" removes them."""
    import browser_protocol as bp

    async def body(info):
        await tab_ready()
        key, want = id(S.page), (spec or "").strip()
        current = S.rewriters.get(key)
        if not want:
            return ("rewrite rules in this tab:\n" + current.summary()) if current else "no rewrite rules in this tab"
        if want.lower() == "off":
            if current:
                await current.detach()
                S.rewriters.pop(key, None)
            return "[ok] rewriting is off in this tab (reload the page to get the real responses again)"
        try:
            rules = bp.parse_rules(want)
        except ValueError as e:
            raise BrowserError(str(e)) from e
        declined = await _approve_code("rewrite", "change what this page receives", want, info)
        if declined:
            return declined
        if current:
            await current.detach()
        rewriter = bp.Rewriter(S.cdp, rules)
        await rewriter.attach()
        S.rewriters[key] = rewriter
        return (f"[ok] {len(rules)} rule(s) active in this tab; they apply to requests made from now on (reload the page "
                "to apply them to its first load):\n" + rewriter.summary())
    return await run("browser_rewrite", body)


def _shot_path(kind: str, suffix: str = "png") -> Path:
    folder = profiles.state_dir() / "screenshots"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{datetime.now().strftime('%Y%m%d-%H%M%S')}-{kind}.{suffix}"


async def screenshot(full: bool = False, annotate: bool = False, ref=None, region: str = "") -> tuple[str, Path]:
    """A PNG of the page: the view, the whole page, one element, a zoomed region, or the view with every
    element's ref drawn on it (for vision models: "click 14"). Returns (text, path)."""
    import browser_vision as bv

    async def body(info):
        await tab_ready()
        if annotate:
            await _sync_doc()
            await snapshot(cheap=True)  # the elements are only re-read if the page changed
            path, legend = await bv.annotated(S.cdp, S.elements, S.sessions, _shot_path("refs"))
            info["kind"] = "annotated"
            return (f"[ok] screenshot with {len(legend)} element refs drawn on it: {path}\n" +
                    listing(legend, 80, "only elements in view are drawn; scroll for more"), path)
        if ref not in (None, ""):
            e, sess, oid, _ = await target(ref)
            path = await bv.element_shot(S.cdp, sess, oid, _shot_path("element"))
            return f"[ok] screenshot of {what(e)}: {path}", path
        if region.strip():
            try:
                x, y, w, h = (float(v) for v in region.split(","))
            except ValueError as ex:
                raise BrowserError("region is 'x,y,width,height' in viewport pixels, e.g. '100,200,400,150'") from ex
            path = await bv.zoom(S.cdp, x, y, w, h, _shot_path("zoom"))
            return f"[ok] zoomed screenshot of {region}: {path}", path
        path = await bv.screenshot(S.cdp, _shot_path("page"), full)
        info["file"] = path.name
        return f"[ok] screenshot{' of the whole page' if full else ''} saved: {path} ({path.stat().st_size} bytes)", path
    return await run("browser_screenshot", body)


async def pdf(landscape: bool = False) -> str:
    import browser_vision as bv

    async def body(info):
        await tab_ready()
        folder = profiles.state_dir() / "downloads"
        folder.mkdir(parents=True, exist_ok=True)
        name = re.sub(r"[^\w.\- ]", "_", await S.page.title() or "page")[:80].strip() or "page"
        path = await bv.pdf(S.cdp, folder / f"{int(time.time())}-{name}.pdf", landscape)
        S.downloads.append({"name": path.name, "path": str(path), "bytes": path.stat().st_size})
        return f"[ok] saved the page as a PDF: {path} ({path.stat().st_size} bytes)"
    return await run("browser_pdf", body)


async def device(mode: str) -> str:
    import browser_vision as bv

    async def body(info):
        await tab_ready()
        info["mode"] = mode
        try:
            said = await bv.device(S.cdp, mode.strip().lower() or "desktop")
        except ValueError as ex:
            raise BrowserError(str(ex)) from ex
        return f"[ok] {said}"
    return await run("browser_device", body)


async def close() -> str:
    async def body(info):
        if not S.page:
            return "No action tab is open."
        count = len(_live_tabs())
        await _drop(close_tab=True)
        return f"[ok] closed the agent's {count} tab(s)" if count > 1 else "[ok] closed the action tab"
    return await run("browser_close", body)


async def history(step: str) -> str:
    """back, forward or reload the current tab."""
    async def body(info):
        await tab_ready()
        page = S.page
        info["step"] = step
        await chrome.pace(urlparse(page.url).hostname or "")
        if step != "reload":  # Chrome's own history of the tab (a page restored from cache has no response)
            hist = await S.cdp.send("Page.getNavigationHistory")
            at, last = hist["currentIndex"], len(hist["entries"]) - 1
            if (step == "back" and at <= 0) or (step == "forward" and at >= last):
                return (f"[ok] nothing to go {step} to: this tab has no {'earlier' if step == 'back' else 'later'} "
                        f"page. Still at {page.url[:150]}")
            goal = hist["entries"][at - 1 if step == "back" else at + 1]["url"]
            if not goal.startswith("http"):  # the blank page the tab was created with
                return f"[ok] nothing to go {step} to: this tab has no {'earlier' if step == 'back' else 'later'} page. Still at {page.url[:150]}"
            if goal.startswith("http"):
                await _vet(goal)
        try:
            if step == "reload":
                await page.reload(wait_until="commit", timeout=30000)
            else:
                await (page.go_back if step == "back" else page.go_forward)(wait_until="commit", timeout=30000)
        except Exception as ex:
            raise BrowserError(f"{step} failed: {str(ex).splitlines()[0][:150]}") from ex
        try:
            await page.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:  # noqa: BLE001, S110 - a slow page: describe what is there
            pass
        return await finish(f"[ok] {step}", OPEN_LINES)
    return await run(f"browser_{step}", body)


def _tab_lines() -> list[str]:
    return [f"{'*' if n == S.cur else ' '} {n}  {p.url[:120]}" for n, p in _live_tabs().items()]


async def _browser_cdp():
    """The one browser-level CDP session (lists targets, creates isolated contexts), made when first needed."""
    if SH.bcdp is None:
        SH.bcdp = await SH.browser.new_browser_cdp_session()
    return SH.bcdp


async def block(spec: str) -> str:
    """What this client's tabs don't load: ads and trackers, images, media, fonts, or hosts. Faster pages and fewer
    tokens (an image-heavy shop loads in a third of the time). "" shows what is blocked, "off" clears it."""
    async def body(info):
        await tab_ready()
        info["spec"] = spec[:100]
        want = (spec or "").strip().lower()
        if not want:
            return f"blocking: {S.blocks or 'nothing'}. Set it with value='ads images media fonts host.example.com' (off clears)."
        patterns = block_patterns(want)  # raises BrowserError on a word it doesn't know
        S.blocks = "" if not patterns else want
        for page in _live_tabs().values():
            await _apply_blocks(S.cdps[page], S.blocks)
        return (f"[ok] now blocking: {S.blocks or 'nothing'} in all your tabs (new requests: browser(action='reload') "
                "applies it to the current page)")
    return await run("browser_block", body)


_EMULATE = re.compile(r"(tz|timezone|lang|locale|geo)=(\S+)", re.IGNORECASE)


async def emulate(spec: str) -> str:
    """Where and who the page thinks you are: tz=Europe/Paris lang=fr-FR geo=48.85,2.35 ("off" resets)."""
    async def body(info):
        await tab_ready()
        info["spec"] = spec[:100]
        want = (spec or "").strip()
        cdp = S.cdp
        if want.lower() in ("off", "reset", "none"):
            await cdp.send("Emulation.setTimezoneOverride", {"timezoneId": ""})
            await cdp.send("Emulation.setLocaleOverride", {})
            await cdp.send("Emulation.setGeolocationOverride", {})
            with contextlib.suppress(Exception):
                await S.page.context.clear_permissions()
            return "[ok] timezone, language and location are back to this machine's own; reload the page"
        found = _EMULATE.findall(want)
        if not found:
            raise BrowserError("value is like 'tz=Europe/Paris lang=fr-FR geo=48.85,2.35' (any of them), or 'off'")
        done = []
        for key, value in found:
            key = key.lower()
            try:
                if key in ("tz", "timezone"):
                    await cdp.send("Emulation.setTimezoneOverride", {"timezoneId": value})
                elif key in ("lang", "locale"):
                    await cdp.send("Emulation.setLocaleOverride", {})  # one override at a time
                    await cdp.send("Emulation.setLocaleOverride", {"locale": value})
                    ua = await S.page.evaluate("navigator.userAgent")
                    await cdp.send("Emulation.setUserAgentOverride", {"userAgent": ua, "acceptLanguage": value})
                else:
                    lat, lon = (float(v) for v in value.split(","))
                    await cdp.send("Emulation.setGeolocationOverride", {"latitude": lat, "longitude": lon, "accuracy": 50})
                    origin = urlparse(S.page.url)
                    if origin.scheme == "https" or origin.hostname in ("127.0.0.1", "localhost"):
                        # sites ask for permission: grant it for this site only (cleared with `emulate off`)
                        await S.page.context.grant_permissions(["geolocation"], origin=f"{origin.scheme}://{origin.netloc}")
            except ValueError as ex:
                raise BrowserError(f"geo is LAT,LON like geo=48.85,2.35 ({ex})") from ex
            except BrowserError:
                raise
            except Exception as ex:
                raise BrowserError(f"{key}={value} was refused by Chrome: {str(ex).splitlines()[0][:120]}") from ex
            done.append(f"{key}={value}")
        return f"[ok] the page now sees {', '.join(done)} (browser(action='reload') applies it to the page's scripts)"
    return await run("browser_emulate", body)


async def handoff(message: str) -> str:
    """Ask the user to do something only a person can (a captcha, a 2FA code, a payment confirmation) in the agent
    Chrome, and wait until they say they are done."""
    async def body(info):
        await tab_ready()
        if not message.strip():
            raise BrowserError("say what the user should do, e.g. text='solve the captcha, then click Allow'")
        info["message"] = message[:200]
        page = S.page
        with contextlib.suppress(Exception):
            await page.bring_to_front()  # the one time the agent shows the user its tab
        host = urlparse(page.url).hostname or ""
        asked = (f"The agent needs your help in the agent Chrome (tab {S.cur}, {host}):\n\n{message.strip()[:300]}\n\n"
                 "Do it there, then click Allow when you are done (Deny if you can't).")
        if os.environ.get("HANDOFF_MODE", "").lower() == "return" or not profiles.is_owner():
            # the calling agent asks its person in its own chat; the sign-in page shows them this Chrome
            S.checked_url = ""
            public = os.environ.get("PUBLIC_URL", "").rstrip("/")
            view = os.environ.get("HANDOFF_VIEW_URL", "") if profiles.is_owner() else ""
            view = view or (f"{public}/signin" if public else "")
            where = f" Their view of the browser: {view}" if view else ""
            return (f"[handoff] Ask the user to do this in the agent Chrome (tab {S.cur}, {host}): "
                    f"{message.strip()[:300]}.{where} Wait for their reply, then call browser(action='state') "
                    "before the next step.")
        done = await hostenv.ask_user(asked, "Browser handoff", timeout=int(os.environ.get("HANDOFF_TIMEOUT", "600")))
        S.checked_url = ""  # the page may be somewhere else now
        if not done:
            return ("The user did not confirm (denied or no answer in time). Don't repeat the step: say what is "
                    "blocking you, or try another route.")
        return await finish("[ok] the user says they are done", OPEN_LINES)
    return await run("browser_handoff", body)


async def tabs() -> str:
    async def body(info):
        if not S.page:
            return "No tabs yet: browser(action='open', url=...) opens one."
        await tab()
        titles = []
        for n, p in _live_tabs().items():
            try:
                t = _clean(await asyncio.wait_for(p.title(), 3), 60)
            except Exception:  # noqa: BLE001 - loading
                t = ""
            titles.append(f"{'*' if n == S.cur else ' '} {n}{' (no logins)' if n in S.isolated else ''}  \"{t}\"  {p.url[:120]}")
        return (f"{len(titles)} tab(s), * = current. browser(action='switch_tab', value='t2') changes tab; "
                "close_tab closes one.\n" + fence("\n".join(titles)))
    return await run("browser_tabs", body)


async def _open_tab(url: str, head: str, isolated: bool = False) -> str:
    """Open url in a new agent tab and make it current (called inside run()). isolated: in a clean browser context,
    without the agent Chrome's logins and cookies."""
    target_url = _target(url)
    await _vet(target_url)
    await tab()
    await _room_for_tab()
    came_from = S.cur
    if isolated:
        page, S.context_id = await chrome.open_isolated(SH.browser, await _browser_cdp(), S.context_id)
    else:
        page = await chrome.open_tab(SH.browser, kind="actions")
    name = await _setup(page)
    if isolated:
        S.isolated.add(name)
    S.opener[name] = came_from
    _use(name)
    await _load(page, target_url, f" in the new tab {name} (now the current tab; tab {came_from} is unchanged)")
    return await finish(f"[ok] {head}: tab {S.cur} (tab {came_from} is still open)", OPEN_LINES)


async def new_tab(url: str, isolated: bool = False) -> str:
    async def body(info):
        info["requested"] = url[:200]
        return await _open_tab(url, "opened a new tab" if not isolated else
                               "opened a new tab with no logins or cookies (a clean browser)", isolated)
    return await run("browser_new_tab", body)


async def switch_tab(name: str) -> str:
    async def body(info):
        await tab()
        key = str(name).strip().lower()
        key = key if key.startswith("t") else f"t{key}"
        if key not in _live_tabs():
            raise BrowserError(f"no tab {name!r}. Open tabs:\n" + "\n".join(_tab_lines()))
        _use(key)
        if os.environ.get("BROWSER_FRONT") == "1":  # show it in the window (off: never steal the user's view)
            await S.page.bring_to_front()
        return await finish(f"[ok] switched to tab {key}", OPEN_LINES)
    return await run("browser_switch_tab", body)


async def close_tab(name: str = "") -> str:
    async def body(info):
        await tab()
        key = str(name or S.cur).strip().lower()
        key = key if key.startswith("t") else f"t{key}"
        if key not in _live_tabs():
            raise BrowserError(f"no tab {name!r}. Open tabs:\n" + "\n".join(_tab_lines()))
        if len(S.tabs) == 1:
            await _drop(close_tab=True)
            return f"[ok] closed tab {key}, the last one. browser(action='open', url=...) starts again."
        page, clean = S.tabs[key], key in S.isolated
        await page.close()
        _live_tabs()
        if clean and not S.isolated and S.context_id:  # the last tab of the clean context: dispose it
            with contextlib.suppress(Exception):
                await (await _browser_cdp()).send("Target.disposeBrowserContext", {"browserContextId": S.context_id})
            S.context_id = ""
        if key == S.cur:
            _use(_next_tab(key))
            return await finish(f"[ok] closed tab {key}; now on tab {S.cur}", OPEN_LINES)
        return f"[ok] closed tab {key}; still on tab {S.cur}\n" + "\n".join(_tab_lines())
    return await run("browser_close_tab", body)


async def dialog(answer: str, text: str = "") -> str:
    """Arm the answer for the page's next alert/confirm/prompt (they are dismissed unless armed)."""
    async def body(info):
        a = answer.strip().lower()
        if a not in ("accept", "dismiss"):
            raise BrowserError("value must be accept or dismiss")
        info.update(answer=a, dialog=S.last_dialog[:100])
        approved = ""
        if a == "accept" and S.last_dialog:  # asked now about the dialog the agent saw; any other one asks again
            declined = await gate("browser_dialog", f"accept the page's dialog \"{S.last_dialog}\"",
                                  consequential_text(S.last_dialog))
            if declined:
                return declined
            approved = S.last_dialog
        S.dialog_plan = {"accept": a == "accept", "text": text, "at": time.time(), "approved": approved}
        return (f"[ok] the next dialog this page shows will be {a}ed{' with the answer ' + repr(text) if text else ''}. "
                "Now repeat the action that opens it.")
    return await run("browser_dialog", body)


def _markdown_covers(md: str, inner: str) -> bool:
    """Whether the article extractor's markdown is the page as shown: long enough, not a data blob the page carries in a
    script (LinkedIn's inbox comes out as JSON), and holding most of the longer lines the user sees."""
    if len(md) < 0.5 * len(inner):
        return False
    body = re.sub(r"\A---\n.*?\n---\n", "", md, count=1, flags=re.DOTALL).lstrip()
    if body[:1] in "{[" and body[:200].count('"') > 8:
        return False
    seen = [ln.strip() for ln in inner.splitlines() if len(ln.strip()) > 25][:60]
    return not seen or sum(ln[:40] in md for ln in seen) >= 0.3 * len(seen)


async def page_text() -> tuple[str, str, str]:
    """(url, title, text) of the current tab: the article as markdown, or the visible text when the markdown
    extractor would drop most of it (apps, dashboards, account pages)."""
    async def body(info):
        await tab_ready()
        page = S.page
        if await _is_pdf():  # the viewer's own page has no text: get the file itself, with this browser's cookies
            reply = await page.context.request.get(page.url, timeout=60_000)
            data = await reply.body()
            if not reply.ok or len(data) > 40_000_000:
                raise BrowserError(f"the PDF could not be read ({reply.status}, {len(data) // 1_000_000} MB)")
            text = await asyncio.to_thread(fetch.to_text, page.url, "application/pdf", data)
            info["chars"] = len(text)
            return page.url, scrub(await page.title()), scrub(text)
        html = await page.content()
        inner = await page.evaluate("document.body ? document.body.innerText : ''") or ""
        md = await asyncio.to_thread(fetch.to_text, page.url, "text/html", html.encode())
        text = md if _markdown_covers(md, inner) else re.sub(r"\n{3,}", "\n\n", inner)
        info["chars"] = len(text)
        return page.url, scrub(await page.title()), scrub(text)
    return await run("browser_read", body)


async def solve(timeout: float = 40) -> str:
    """Get past a bot check on the current tab (Cloudflare's box, a verify button): click it when one shows,
    then wait for the real page."""
    import solver

    async def body(info):
        await tab_ready()
        page = S.page
        if await solver._probe(page) == "ok":
            return "[ok] no bot check on this page; nothing to solve"
        deadline, clicked = time.time() + timeout, 0
        while time.time() < deadline:
            state_now = await solver._probe(page)
            if state_now == "ok":
                return await finish(f"[ok] the bot check is passed{f' (clicked it {clicked}x)' if clicked else ''}",
                                    OPEN_LINES)
            if state_now == "challenge" and clicked < 3 and await solver._click_if_asked(page):
                clicked += 1
            await asyncio.sleep(1.5)
        info["clicked"] = clicked
        raise BrowserError(f"still on the bot check after {round(timeout)} s. A puzzle that needs a person: "
                           "browser(action='handoff', text='solve the check on this page') asks the user to solve it "
                           "in the agent Chrome and waits; or browser(action='screenshot') shows what it asks.")
    return await run("browser_solve", body)


# --- procedures: recorded flows, replayed without the model (the rules are in procedures.py) -----------------------

PROCEDURE_VERBS = ("save", "run", "list", "show", "start")


def _json_object(code: str) -> dict:
    """`code` as a JSON object (blank: {}): the params of procedure save, or the values of procedure run."""
    if not str(code or "").strip():
        return {}
    try:
        obj = json.loads(code)
    except ValueError as ex:
        raise BrowserError(f'code must be a JSON object, e.g. {{"name": "Ada"}} ({ex})') from None
    if not isinstance(obj, dict):
        raise BrowserError('code must be a JSON object, e.g. {"name": "Ada"}')
    return obj


async def procedure(value: str, code: str = "") -> str:
    """Save this tab's recorded steps as a procedure, replay one, list them, show one, or start a new recording."""
    verb, _, name = str(value or "").strip().partition(" ")
    name = name.strip()
    if verb not in PROCEDURE_VERBS:
        raise BrowserError("procedure takes value='save NAME', 'run NAME', 'list', 'show NAME' or 'start'. "
                           f"Got {verb!r}.")
    args = _json_object(code)
    if verb == "run":
        return await _replay(name, args)

    async def body(info):
        info["name"] = name
        if verb == "list":
            return "Saved procedures: " + (", ".join(procedures.names()) or "none yet")
        if verb == "show":
            return json.dumps(procedures.load(name), indent=1, ensure_ascii=False)
        if verb == "start":
            S.recording[S.cur] = []
            return "[ok] recording from here: procedure save keeps the steps run on this tab from now on"
        steps = S.recording.get(S.cur) or []
        if not steps:
            raise BrowserError("nothing recorded on this tab since its open or procedure start: run the steps first")
        typed = args.get("params") or {}
        if not isinstance(typed, dict):
            raise BrowserError('params is {"typed value": "param name"}, e.g. {"params": {"Ada": "name"}}')
        needs = procedures.save(name, steps, {str(k): str(v) for k, v in typed.items()})
        return (f"[ok] saved procedure {name}: {len(steps)} steps. Replay with browser(action='procedure', "
                f"value='run {name}', code=...) and the values for: {', '.join(needs) or 'nothing'}")
    return await run("browser_procedure", body)

async def _replay(name: str, values: dict) -> str:
    """Run procedure `name` on the current tab, step by step. The replay stops at the first step whose page or element
    differs, or that was declined or waits for the user's approval, and returns what ran and what is left. Each action
    is the same call the model would make, so its approvals (gate) apply on every run."""
    steps = procedures.load(name)["steps"]
    values = {str(k): str(v) for k, v in values.items()}
    lacking = procedures.missing(steps, values)
    if lacking:
        raise BrowserError(f"procedure {name} needs these values in code: {', '.join(lacking)}")
    outputs, stop = [], ""
    for step in steps:
        try:
            outputs.append(await _do_step(procedures.fill(step, values)))
        except BrowserError as ex:
            stop = str(ex)
            break
    audit("browser_procedure", "stopped" if stop else "ok", name=name, ran=len(outputs), steps=len(steps))
    heads = [out.split("\n", 1)[0] for out in outputs]
    rest = [procedures.describe(step) for step in steps[len(outputs):]]
    last = "" if stop or not outputs else outputs[-1]
    return scrub(procedures.report(name, heads, rest, stop, last))


async def _refs_for(step: dict) -> list[str]:
    """The refs of the elements a step acts on, found in one fresh snapshot (none for a step without a target)."""
    if "fields" in step:
        targets = [field["target"] for field in step["fields"]]
    elif "target" in step:
        targets = [step["target"]]
    else:
        return []
    async with S.lock:
        await snapshot()
    refs = []
    for target in targets:
        found = procedures.find(S.elements, target)
        if found is None:
            raise BrowserError(f'no {target["role"]} "{_clean(target["name"], 60)}" on this page: it was renamed or '
                               "removed, or the page changed")
        refs.append(found["ref"])
    return refs


async def _do_step(step: dict) -> str:
    """Run one recorded step on the current page. Raises BrowserError where the replay must stop: the page is not the
    one the step ran on, its element is gone, or the action was declined or waits for the user's approval."""
    await tab_ready()
    # Same site only: pages of one flow differ per job (/job/<city>/<title>_<id>/apply); the elements decide the rest.
    here = procedures.page_of(S.page.url).split("/")[0]
    recorded = (step.get("page") or "").split("/")[0]
    if recorded and recorded != here:
        raise BrowserError(f"this is {here}, but the procedure ran on {recorded}")
    refs = await _refs_for(step)
    action, args = step["action"], step.get("args", {})
    if action == "form":
        out = await form([{"ref": ref, "value": field["value"], "secret": field.get("secret", False)}
                          for ref, field in zip(refs, step["fields"], strict=True)])
    elif action in ELEMENT_ACTIONS:
        out = await ELEMENT_ACTIONS[action](refs[0] if refs else None, **args)
    else:
        out = await PAGE_ACTIONS[action](**args)
    if out.startswith(("The user declined", "NOT DONE")):
        raise BrowserError(out)
    return out


ELEMENT_ACTIONS = {"click": click, "type": type_text, "select": select, "upload": upload}
PAGE_ACTIONS = {"press": press, "scroll": scroll, "wait": wait, "login": login}
