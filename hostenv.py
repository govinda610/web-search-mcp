"""What differs between a Mac and a Linux server, in one place. Everything else asks here.

- notify(): a desktop notification on a Mac; a Telegram message wherever TELEGRAM_BOT_TOKEN and
  TELEGRAM_NOTIFY_CHAT_ID are set (the only way to reach you from a server); otherwise a log line.
- ask_user(): a yes/no for consequential actions. A native dialog on a Mac; on a server, a pending
  approval shown on the search page (Allow / Deny), announced over Telegram when that is set up.
  APPROVALS=dialog|web picks one explicitly.
- display(): an X display for browsers that must not run headless. The real one when there is one,
  otherwise a virtual one (Xvfb on VIRTUAL_DISPLAY, default :99) that VNC can attach to for logins.
- chrome_binary(): the Chrome/Chromium to start for the agent Chrome on Linux.
- log_file(), install_hint(): per-platform defaults.
"""
import asyncio
import base64
import contextlib
import glob
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
PLATFORM = "Mac" if IS_MAC else "Linux" if IS_LINUX else sys.platform
log = logging.getLogger("hostenv")


def log_file() -> Path:
    default = "~/Library/Logs/web-search-mcp.log" if IS_MAC else "~/.local/state/web-search-mcp/server.log"
    return Path(os.environ.get("LOG_FILE") or default).expanduser()


_HINTS = {  # program -> (Mac, Debian/Ubuntu)
    "tor": ("brew install tor && brew services start tor", "sudo apt install tor (it starts as a service)"),
    "ffmpeg": ("brew install ffmpeg", "sudo apt install ffmpeg"),
    "aria2c": ("brew install aria2", "sudo apt install aria2"),
    "npx": ("brew install node", "sudo apt install nodejs npm"),
    "whisper-cli": ("brew install whisper-cpp", ("build whisper.cpp (cmake -B build && cmake --build build) and put "
                                                 "build/bin/whisper-cli on PATH")),
    "tesseract": ("brew install tesseract", "sudo apt install tesseract-ocr tesseract-ocr-hin"),
    "Xvfb": ("not needed on a Mac", "sudo apt install xvfb"),
}


def install_hint(program: str) -> str:
    mac, linux = _HINTS.get(program, (f"install {program}", f"install {program}"))
    return mac if IS_MAC else linux


# ---------------------------------------------------------------- notifications

def _telegram_target() -> tuple[str, str] | None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_NOTIFY_CHAT_ID", "")
    return (token, chat) if token and chat else None


def _send_telegram(text: str) -> bool:
    """One message from your bot to you (sendMessage only: never reads the bot's updates, so a bot that
    another program also uses keeps working)."""
    target = _telegram_target()
    if not target:
        return False
    token, chat = target
    body = urllib.parse.urlencode({"chat_id": chat, "text": text[:3900], "disable_web_page_preview": "true"}).encode()
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", body, timeout=10) as r:  # noqa: S310
            return json.loads(r.read()).get("ok", False)
    except Exception as e:  # noqa: BLE001 - a notification must never break its caller
        log.warning("telegram notification failed: %s", type(e).__name__)
        return False


def notify(title: str, message: str) -> None:
    """Tell the user something happened (a release is out, a service went down). Blocking; call it in a thread.
    The Telegram bot and this computer's notifications are the owner's: another profile's news stays in its queue."""
    import profiles

    if not profiles.is_owner():
        log.info("notification for %s: %s: %s", profiles.current(), title, message)
        return
    sent = _send_telegram(f"{title}\n{message}")
    if IS_MAC:
        def esc(s: str) -> str:
            return s.replace("\\", "\\\\").replace('"', '\\"')
        script = f'display notification "{esc(message)}" with title "{esc(title)}"'
        subprocess.run(["osascript", "-e", script], capture_output=True, check=False)  # noqa: S607
    elif not sent:
        log.info("notification: %s: %s", title, message)


# ---------------------------------------------------------------- approvals

APPROVALS: dict[str, dict] = {}  # id -> {"text", "title", "created", "answer": None | bool, "event"}


def pending() -> list[dict]:
    """The calling profile's open questions (another person's are never shown)."""
    import profiles

    return [{"id": k, "title": v["title"], "text": v["text"], "created": v["created"]}
            for k, v in APPROVALS.items() if v["answer"] is None and v.get("profile") == profiles.current()]


def answer(approval_id: str, allow: bool) -> bool:
    import profiles

    item = APPROVALS.get(approval_id)
    if not item or item["answer"] is not None or item.get("profile") != profiles.current():
        return False
    item["answer"] = bool(allow)
    item["event"].set()
    return True


def _approval_mode() -> str:
    mode = os.environ.get("APPROVALS", "").lower()
    if mode in ("dialog", "web"):
        return mode
    return "dialog" if IS_MAC else "web"


async def _dialog(title: str, text: str, timeout: int) -> bool:
    text = re.sub(r"[\x00-\x1f\\\"*]+", " ", text)[:400]
    script = (f'display dialog "{text}" with title "{title}" with icon caution '
              f'buttons {{"Deny","Allow"}} default button "Deny" giving up after {timeout}')
    try:
        proc = await asyncio.create_subprocess_exec("osascript", "-e", script, stdout=asyncio.subprocess.PIPE,
                                                    stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(proc.communicate(), timeout + 10)
    except Exception:  # noqa: BLE001 - no dialog means no approval
        return False
    said = out.decode(errors="replace")
    return proc.returncode == 0 and "button returned:Allow" in said and "gave up:true" not in said


async def _web(title: str, text: str, timeout: int) -> bool:
    import profiles

    approval_id = secrets.token_hex(4)
    item = {"title": title, "text": text[:4000],  # whole scripts are shown (browser_actions.EVAL_SHOWN): what is cut off could be the part that counts
            "created": time.time(), "answer": None, "event": asyncio.Event(),
            "profile": profiles.current()}
    APPROVALS[approval_id] = item
    where = os.environ.get("PUBLIC_URL", "").rstrip("/")
    if profiles.is_owner():  # the Telegram bot is the owner's: another person's questions wait on their own search page
        await asyncio.to_thread(_send_telegram, f"{title}\n{text[:600]}\n\nAllow or deny on the search page"
                                + (f": {where}/?tab=agent" if where else "") + f" (within {timeout // 60} min).")
    try:
        await asyncio.wait_for(item["event"].wait(), timeout)
    except TimeoutError:
        pass
    finally:
        with contextlib.suppress(KeyError):
            del APPROVALS[approval_id]
    return item["answer"] is True


async def ask_user(text: str, title: str = "Browser action needs your approval", timeout: int | None = None) -> bool:
    """Allow/Deny from the user. Denies on timeout or any error, so nothing consequential happens unseen.
    timeout: seconds to wait (default APPROVAL_TIMEOUT: 90 for a dialog, 180 on the search page)."""
    import profiles

    if _approval_mode() == "dialog" and IS_MAC and profiles.is_owner():  # a dialog on this Mac reaches only its owner
        return await _dialog(title, text, timeout or int(os.environ.get("APPROVAL_TIMEOUT", "90")))
    return await _web(title, text, timeout or int(os.environ.get("APPROVAL_TIMEOUT", "180")))


_ASKED: dict[str, dict] = {}  # question -> its running ask_user task, kept after a short wait so a repeat finds the answer


async def ask_or_pending(text: str, title: str = "Browser action needs your approval") -> bool | None:
    """Like ask_user, but waits only APPROVAL_WAIT seconds (30): True = allowed, False = denied, None = nobody has
    answered yet. The question stays open (dialog or search page) for its full timeout, and asking the same
    question again returns that answer, so an agent whose client can't wait minutes (or nobody is there) gets a
    reply instead of a hang. An answer is kept for 10 minutes; an allowed one is used once."""
    now = time.time()
    for key in [k for k, v in _ASKED.items() if v.get("answered") and now - v["answered"] > 600]:
        del _ASKED[key]
    import profiles

    key = f"{profiles.current()}\n{title}\n{text}"  # two people asking the same thing get their own answers
    item = _ASKED.get(key)
    if item is None:
        item = _ASKED[key] = {"task": asyncio.ensure_future(ask_user(text, title))}
        item["task"].add_done_callback(lambda _t, it=item: it.__setitem__("answered", time.time()))
    try:
        allowed = await asyncio.wait_for(asyncio.shield(item["task"]), float(os.environ.get("APPROVAL_WAIT", "30")))
    except TimeoutError:
        return None
    except Exception:  # noqa: BLE001 - no answer means no approval
        allowed = False
    _ASKED.pop(key, None)
    return bool(allowed)


# ---------------------------------------------------------------- displays and browsers

def _display_alive(n: str) -> bool:
    return Path(f"/tmp/.X11-unix/X{n}").exists()  # noqa: S108 - the X server's own socket path


def display() -> str:
    """An X display for a browser window: $DISPLAY when there is one (a Mac needs none and gets ""), else a
    virtual one, started once (Xvfb, sized like a laptop screen). "" when neither is possible."""
    if IS_MAC:
        return ""
    if os.environ.get("DISPLAY"):
        return os.environ["DISPLAY"]
    xvfb = shutil.which("Xvfb")
    if not xvfb:
        return ""
    name = os.environ.get("VIRTUAL_DISPLAY", ":99")
    n = name.lstrip(":").split(".")[0]
    if not _display_alive(n):
        subprocess.Popen([xvfb, name, "-screen", "0", "1440x900x24", "-nolisten", "tcp"],  # noqa: S603
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(50):
            if _display_alive(n):
                break
            time.sleep(0.1)
    return name if _display_alive(n) else ""


def chrome_binary() -> str:
    """CHROME_BIN, else Google Chrome or Chromium from PATH, else Playwright's own Chromium (which also exists
    for ARM servers, where Google ships no Linux Chrome). "" when there is none."""
    if os.environ.get("CHROME_BIN"):
        return os.environ["CHROME_BIN"]
    for name in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
        if found := shutil.which(name):
            return found
    builds = sorted(glob.glob(os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux*/chrome")))
    return builds[-1] if builds else ""


def exit_pac() -> str:
    """A proxy rule for the agent Chrome, or "". The sites of CHROME_EXIT_SITES (they stop a browser that comes from a data
    centre) leave through CHROME_EXIT, a comma-separated list of SOCKS ports tried in order, and directly when none answers.
    Those of CHROME_HOME_SITES (they judge the person by the address) leave through CHROME_HOME_EXIT, their own devices, or not at all."""
    rules = []
    for kind, last in (("HOME", []), ("EXIT", ["DIRECT"])):
        sites = [re.escape(s.strip().lower()) for s in os.environ.get(f"CHROME_{kind}_SITES", "").split(",") if s.strip()]
        exits = [e.strip().split("//")[-1] for e in os.environ.get("CHROME_HOME_EXIT" if kind == "HOME" else "CHROME_EXIT", "").split(",") if e.strip()]
        if sites and exits:
            rules.append(f'if (/(^|\\.)({"|".join(sites)})$/.test(host)) return "{"; ".join([*(f"SOCKS5 {e}" for e in exits), *last])}";')
    if not rules:
        return ""
    rule = f'function FindProxyForURL(url, host) {{ {" ".join(rules)} return "DIRECT"; }}'
    return "data:application/x-ns-proxy-autoconfig;base64," + base64.b64encode(rule.encode()).decode()


def chrome_command(binary: str, profile: str, port: int) -> tuple[list[str], dict]:
    """(argv, env) to start the agent Chrome on Linux: a normal window on a real or virtual display (sites
    treat headless Chrome as a bot), and headless only when no display can be had."""
    argv = [binary, f"--user-data-dir={os.path.expanduser(profile)}", f"--remote-debugging-port={port}",
            "--remote-debugging-address=127.0.0.1", "--no-first-run", "--no-default-browser-check",
            "--hide-crash-restore-bubble",
            "--password-store=basic",  # no desktop keyring on a server: Chrome would wait for one
            "--disable-dev-shm-usage", "--window-size=1440,900"]
    if pac := exit_pac():
        argv.append(f"--proxy-pac-url={pac}")
    if (hasattr(os, "geteuid") and os.geteuid() == 0) or not sandbox_possible():
        argv.append("--no-sandbox")  # as root Chrome refuses its sandbox; in a container it can't build one
    env = dict(os.environ)
    headless = os.environ.get("CHROME_HEADLESS", "auto").lower()
    shown = "" if headless in ("1", "true", "yes") else display()
    if shown:
        env["DISPLAY"] = shown
    else:
        argv.append("--headless=new")
        if version := _chrome_version(binary):  # headless Chrome names itself HeadlessChrome: look like Chrome
            arch = "aarch64" if os.uname().machine in ("aarch64", "arm64") else "x86_64"
            argv.append(f"--user-agent=Mozilla/5.0 (X11; Linux {arch}) AppleWebKit/537.36 (KHTML, like Gecko) "
                        f"Chrome/{version} Safari/537.36")
    return argv, env


APPARMOR_PROFILE = Path("/etc/apparmor.d/web-search-mcp-browsers")  # written by deploy/linux/install.sh
_sandbox: bool | None = None


def sandbox_possible() -> bool:
    """Whether Chrome can build its sandbox here. Ubuntu 23.10+ blocks the user namespaces it needs unless an
    AppArmor profile allows them (install.sh writes one for our browsers); containers usually block them too.
    Without them Chrome would not start at all, so it then runs without its sandbox (and says so in the log)."""
    global _sandbox
    if _sandbox is None:
        restricted = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
        if restricted.exists() and restricted.read_text().strip() == "1":
            _sandbox = APPARMOR_PROFILE.exists()
        else:
            try:
                _sandbox = subprocess.run(["unshare", "--user", "--map-root-user", "true"],  # noqa: S607
                                          capture_output=True, timeout=5, check=False).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                _sandbox = False
        if not _sandbox:
            log.warning("Chrome runs without its sandbox: this system blocks user namespaces")
    return _sandbox


def _chrome_version(binary: str) -> str:
    try:
        out = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=10, check=False).stdout  # noqa: S603
        m = re.search(r"(\d+\.\d+\.\d+\.\d+)", out)
        return m.group(1) if m else ""
    except Exception:  # noqa: BLE001
        return ""
