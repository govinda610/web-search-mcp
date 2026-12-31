"""Attaching to a Chrome somebody else is using must not change it. Runs in a throwaway Chrome without a window."""
import asyncio
import contextlib
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import websockets

import browser_actions as ba
import chrome
import hostenv

PAGE = b"""<!doctype html><title>list</title><style>p{height:300px}</style><div id=list></div><i id=end>.</i><script>
let rows = 0, frames = 0;
const more = () => { for (let i = 0; i < 10; i++) { rows++; list.append(document.createElement('p')); } };
more();
new IntersectionObserver(e => { if (e[0].isIntersecting && rows < 60) setTimeout(more, 50); }).observe(end);
const draw = () => { frames++; requestAnimationFrame(draw); }; draw();
const has = q => matchMedia(q).matches;
window.look = () => ({dark: has('(prefers-color-scheme: dark)'), still: has('(prefers-reduced-motion: reduce)'),
                      contrast: has('(prefers-contrast: more)'), forced: has('(forced-colors: active)')});
window.state = () => ({rows, frames, focus: document.hasFocus(), shown: document.visibilityState});
</script>"""


class Site(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        url = urlparse(self.path)
        name = parse_qs(url.query).get("name", [""])[0]
        self.send_response(200)
        self.send_header("content-type", "application/octet-stream" if name else "text/html")
        if name:
            self.send_header("content-disposition", f'attachment; filename="{name}"')
        body = name.encode() if name else PAGE
        self.send_header("content-length", str(len(body) * (2 if "slow" in name else 1)))
        self.end_headers()
        self.wfile.write(body)
        if "slow" in name:
            self.wfile.flush()
            time.sleep(4)
            with contextlib.suppress(OSError):
                self.wfile.write(body)


@contextlib.contextmanager
def throwaway_chrome(home: Path):
    """(its address, its download folder): Chrome with a dark theme and a new profile, set to ask where to save each file."""
    binary = hostenv.chrome_binary() or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if not Path(binary).exists():
        raise RuntimeError("no Chrome to test with")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    folder = home / "their downloads"
    (home / "Default").mkdir()
    folder.mkdir()
    (home / "Default" / "Preferences").write_text(json.dumps({"download": {"default_directory": str(folder), "prompt_for_download": True}}))
    argv = [binary, "--headless=new", "--force-dark-mode", f"--user-data-dir={home}", f"--remote-debugging-port={port}",
            "--no-first-run", "--no-default-browser-check", "--password-store=basic", "--use-mock-keychain"]
    if sys.platform.startswith("linux"):
        argv.append("--no-sandbox")
    process = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        yield f"http://127.0.0.1:{port}", folder
    finally:
        process.terminate()
        process.wait(20)


class TheirTab:
    """A tab the person has open, read over a connection of its own that overrides nothing."""

    async def open(self, base: str, url: str) -> None:
        async with httpx.AsyncClient() as c:
            made = (await c.put(f"{base}/json/new?{url}")).json()
        self.ws, self.n = await websockets.connect(made["webSocketDebuggerUrl"], max_size=None), 0
        await asyncio.sleep(1)

    async def run(self, js: str):
        self.n += 1
        await self.ws.send(json.dumps({"id": self.n, "method": "Runtime.evaluate", "params": {"expression": js, "returnByValue": True}}))
        while True:
            reply = json.loads(await asyncio.wait_for(self.ws.recv(), 10))
            if reply.get("id") == self.n:
                return reply["result"]["result"].get("value")


async def in_browser_tool(site: str, folder: Path, theirs: TheirTab) -> None:
    async def run(js: str) -> None:
        await ba.S.page.evaluate("() => {" + js + "}")
        await asyncio.sleep(1)
    await ba.open_url(f"{site}/tool")
    await run(f"location.href = '{site}/f?name=main.exe'")
    await run(f"const f = document.createElement('iframe'); f.src = '{site}/f?name=frame.txt'; document.body.append(f)")
    await run(f"const a = document.createElement('a'); a.target = '_blank'; a.rel = 'noopener'; a.href = '{site}/f?name=newtab.txt';"
              "document.body.append(a); a.click()")
    for _ in range(2):  # the person downloads something at the same time, twice under one name
        await theirs.run(f"location.href = '{site}/f?name=theirs.txt'")
        await asyncio.sleep(1)
    kept = await ba.downloads()
    assert all(name in kept for name in ("main.exe", "frame.txt", "newtab.txt")) and ba.S.pending == 0, kept
    await run(f"location.href = '{site}/f?name=slow.bin'")
    assert ba.S.pending == 1, "a download under way was not noticed"
    await theirs.run(f"location.href = '{site}/f?name=slow.iso'")
    await asyncio.sleep(1)
    await ba.close()
    await asyncio.sleep(9)
    left = sorted(f.name for f in folder.iterdir())
    assert left == ["slow.iso", "theirs (1).txt", "theirs.txt"], f"the person's folder should hold their three files only: {left}"
    assert (folder / "slow.iso").read_bytes() == b"slow.isoslow.iso", "the person's file is cut short"
    await theirs.run(f"location.href = '{site}/f?name=later.txt'")
    await asyncio.sleep(2)
    ours = [(f.name[:12], f.read_bytes()) for f in chrome.Downloads.FOLDER.iterdir()
            if f.read_bytes()[:4] != b"Cr24"]  # an extension a new Chrome profile fetches for itself
    assert not ours, f"files left in our folder, or Chrome still saves there after the agents are done: {ours}"


async def chrome_attach_tests() -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    site = f"http://127.0.0.1:{server.server_port}"
    home = Path(tempfile.mkdtemp(prefix="wsm-chrome-"))
    settings = {"FETCH_ALLOW_PRIVATE": "1", "CHROME_PROFILE_DIR": str(home), "CHROME_SERVICE": ""}
    before, tabs_file, our_folder = {k: os.environ.get(k) for k in (*settings, "CHROME_CDP_URL")}, chrome.TABS_FILE, chrome.Downloads.FOLDER
    try:
        with throwaway_chrome(home) as (base, folder):
            os.environ.update(settings, CHROME_CDP_URL=base)
            chrome.TABS_FILE, chrome.Downloads.FOLDER = home / "tabs.json", home / "ours"
            await chrome._wait_up(base, "the test's Chrome")
            theirs = TheirTab()
            await theirs.open(base, f"{site}/theirs")
            look = await theirs.run("look()")
            assert look["dark"], f"this Chrome has no dark theme to lose: {look}"
            for attach in (chrome.browser, attached_by_connect):
                async with attach() as b:
                    await asyncio.sleep(0.5)
                    now = await theirs.run("look()")
                    assert now == look, f"attaching ({attach.__name__}) changed the person's tab from {look} to {now}"
                    page = await chrome.open_tab(b)
                    await page.goto(f"{site}/ours")
                    for _ in range(60):  # a slow server needs more turns
                        await asyncio.wait_for(page.mouse.wheel(0, 2500), 10)
                        await asyncio.sleep(0.15)
                        ours = await page.evaluate("state()")
                        if ours["rows"] == 60 and ours["frames"] > 20:
                            break
                    assert ours["rows"] == 60 and ours["frames"] > 20 and ours["focus"] and ours["shown"] == "visible", ours
                    await page.close()
            async with chrome.browser() as b:
                page = await chrome.open_tab(b)
                await page.goto(f"{site}/ours")
                target = home / "book.epub"
                saving = asyncio.create_task(chrome.save_download(page, f"{site}/f?name=slow.epub", target, timeout=20))
                assert await saving == "slow.epub" and target.read_bytes() == b"slow.epubslow.epub"
                try:
                    await chrome.save_download(page, f"{site}/f?name=slow.zip", target, timeout=2)
                except RuntimeError as e:
                    assert "did not finish" in str(e), e
                else:
                    raise AssertionError("a download that is not finished counted as saved")
                await page.close()
            await in_browser_tool(site, folder, theirs)
            assert await theirs.run("look()") == look
            await theirs.ws.close()
    finally:
        chrome.TABS_FILE, chrome.Downloads.FOLDER = tabs_file, our_folder
        for name, value in before.items():
            os.environ.pop(name, None) if value is None else os.environ.__setitem__(name, value)
        server.shutdown()
        shutil.rmtree(home, ignore_errors=True)


@contextlib.asynccontextmanager
async def attached_by_connect():
    p, b = await chrome.connect()
    try:
        yield b
    finally:
        await b.close()
        await p.stop()
