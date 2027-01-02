"""The door (door.py) with a real Chrome and made-up sites on this machine: python tests_data/door_check.py"""
import asyncio
import http.server
import json
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))
import door  # noqa: E402

GOT, FAILED = [], []
FORM = """<title>Apply at Acme</title><h1>Your application</h1><h2>Step 3 of 3</h2>
<form id=f method=post action=/form><label>Name <input name=name value="Asha Rao"></label><label>Mail <input name=mail value="asha@example.com"></label>
<label>Why <textarea name=why>I build evaluation tools.</textarea></label><input type=password name=pw value=topsecret1><button>Next</button></form><iframe src="http://localhost:{other}/frame"></iframe>"""
FRAME = "<h1>Inner form</h1><input aria-label=Phone value=5550123456><script>onmessage=()=>fetch('/inner',{method:'POST',body:'phone=5550123456'})</script>"


class Site(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def say(self, text, status=200, kind="text/html"):
        self.send_response(status)
        if status == 303:
            self.send_header("Location", "/thanks")
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text.encode())

    def do_GET(self):
        if self.path == "/w.js":
            return self.say("onmessage=()=>fetch('/worker',{method:'POST',body:'w'})", kind="text/javascript")
        if "?" in self.path:
            GOT.append("GET " + self.path)
        self.say(FRAME if self.path == "/frame" else "<h1>Thank you</h1>" if self.path == "/thanks" else FORM.replace("{other}", str(OTHER)))

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        GOT.append("POST " + self.path)
        self.say("", 303) if self.path == "/form" else self.say("{}", kind="application/json")


def ok(name, good, got=""):
    print(("ok   " if good else "FAIL ") + name, "" if good else got, flush=True)
    FAILED.extend([] if good else [name])


servers = [http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site) for _ in range(2)]
HERE, OTHER = (one.server_address[1] for one in servers)
for one in servers:
    threading.Thread(target=one.serve_forever, daemon=True).start()


async def main():
    from playwright.async_api import async_playwright

    async with async_playwright() as p:
        port = 9777
        chrome = await p.chromium.launch(executable_path=os.environ.get("CHROME_BIN") or None, channel=None if os.environ.get("CHROME_BIN") else "chrome", headless=True, args=[f"--remote-debugging-port={port}"])
        page, theirs = await chrome.new_page(), await chrome.new_page()
        cdp = await page.context.new_cdp_session(page)
        tab = (await cdp.send("Target.getTargetInfo"))["targetInfo"]["targetId"]
        ours, notes, said, seen = {tab}, [], [lambda q: (False, "needs a yes")], []
        os.environ["BROWSER_DOOR"] = "me"
        early = await chrome.new_page()  # open before the door is
        ours.add((await (await page.context.new_cdp_session(early)).send("Target.getTargetInfo"))["targetInfo"]["targetId"])
        await early.goto(f"http://localhost:{HERE}/")
        await early.evaluate("window.w = new Worker('/w.js'); 1")
        shut = door.of("me", f"http://127.0.0.1:{port}", tabs=lambda: ours, tell=lambda t, text: notes.append(text))
        ok("no door for a profile that has none", door.of("somebody", "http://127.0.0.1:1", tabs=set, tell=print) is None)
        for _ in range(100):
            if shut.up:
                break
            await asyncio.sleep(0.05)
        ok("it is up", shut.up)
        news = []

        async def guard():
            while True:
                found = shut.asked()
                news.extend(found["news"])
                for question in found["questions"]:
                    seen.append(question)
                    answer = said[0](question)
                    shut.answer(question["id"], answer[0], answer[1], "final" in answer, "watch" in answer)
                await asyncio.sleep(0.02)
        guarding = asyncio.ensure_future(guard())
        home = f"http://localhost:{HERE}/"
        for js in ("fetch('/early',{method:'POST',body:'x'}).catch(()=>0)&&1", "navigator.sendBeacon('/early','x')", "window.w.postMessage(1)", "document.getElementById('f').submit()"):
            GOT.clear(), seen.clear()
            await early.evaluate(js)
            await asyncio.sleep(0.7)
            ok(f"a page that was open before the door: {js[:28]} is held", not GOT and len(seen) == 1, (GOT, len(seen)))
        await early.close()
        await page.goto(home)
        await theirs.goto(home)

        async def step(js, on=page):
            GOT.clear(), seen.clear(), notes.clear()
            if on is page:
                await shut.step(tab, "run a script")
            await on.evaluate(js)
            await asyncio.sleep(0.7)

        for name, js, want in (("fetch", "fetch('/a',{method:'POST',body:'x'}).catch(()=>0)&&1", "/a"), ("beacon", "navigator.sendBeacon('/b','x')", "/b"), ("worker", "new Worker('/w.js').postMessage(1)", "/worker"),
                               ("frame of another site", "document.querySelector('iframe').contentWindow.postMessage(1,'*')", "/inner"),
                               ("form into a new tab", "document.getElementById('f').target='_blank',document.getElementById('f').submit()", "/form")):
            await step(js)
            ok(f"{name}: held, asked once, the agent told", not GOT and len(seen) == 1 and want in seen[0]["url"] and len(notes) == 1, (GOT, [q["url"] for q in seen], notes))
        await page.evaluate("document.getElementById('f').target=''")
        await step("document.querySelector('iframe').contentWindow.postMessage(1,'*')")
        ok("a frame of another site: its own form is seen", "Inner form" in seen[0]["page"]["headings"] and seen[0]["carries"][0] >= 1, seen[0]["page"])
        await step("document.getElementById('f').submit()")
        q = seen[0]
        ok("a form post: the page and the answers are shown, the password isn't", q["carries"] == [3, 4] and "Step 3 of 3" in q["page"]["headings"] and "Next" in q["page"]["buttons"] and "topsecret1" not in json.dumps(q) and "[hidden]" in q["body"], q)
        ok("held back, the filled-in form is still there", page.url == home and await page.evaluate("document.querySelector('textarea').value") == "I build evaluation tools.", page.url)
        for name, js, want in (("fetch", "fetch('/again',{method:'POST',body:'x'}).catch(()=>0)&&1", "/again"), ("beacon", "navigator.sendBeacon('/b2','x')", "/b2"), ("form", "document.getElementById('f').submit()", "/form")):
            await step(js)
            ok(f"after a held change of page, a {name} from the same page is held too", not GOT and len(seen) == 1 and want in seen[0]["url"], (GOT, [q["url"] for q in seen]))
        await step("fetch('/mine',{method:'POST',body:'x'})&&1", theirs)
        ok("a tab that isn't an agent's: nobody is asked", GOT == ["POST /mine"] and not seen, (GOT, seen))
        await step("fetch('http://localhost:%d/cdn-cgi/x',{method:'POST',mode:'no-cors',body:'x'})&&1" % OTHER)
        ok("a captcha goes through unasked", GOT == ["POST /cdn-cgi/x"] and not seen, GOT)
        await step("fetch('/applications/recaptcha/submit',{method:'POST',body:'x'}).catch(()=>0)&&1")
        ok("an address that only has such a word in it doesn't", not GOT and len(seen) == 1, GOT)
        packed = """new Response(new Blob([JSON.stringify({clientContext:{}, requests:[{payload:{name:'%s', payload:'e30='}}]})]).stream().pipeThrough(new CompressionStream('gzip'))).arrayBuffer().then((body) => fetch('/to11yX', {method:'POST', body})).catch(()=>0)&&1"""
        await step(packed % "PageViewEvent")
        ok("a packed request is shown unpacked", not GOT and '"PageViewEvent"' in seen[0]["body"], (GOT, seen and seen[0]["body"][:80]))
        log = json.dumps({"clientContext": {}, "requests": [{"payload": {"name": "PageViewEvent", "payload": "e30="}}]})
        ok("LinkedIn's log of what was looked at is known", door.is_event_log("www.linkedin.com", "/to11yX", log))
        ok("...and nothing else is taken for it", not any((door.is_event_log("www.linkedin.com", "/to11yX", log.replace("PageViewEvent", "SendMessage")), door.is_event_log("www.linkedin.com", "/voyager/api/messages", log),
                                                             door.is_event_log("evil.example", "/to11yX", log), door.is_event_log("www.linkedin.com", "/to11yX", '{"message": "Hi"}'))))
        await page.evaluate("document.body.insertAdjacentHTML('beforeend', '<fieldset><legend>Do you need a visa?</legend><label><input type=radio name=v value=1>Yes</label><label><input type=radio name=v value=0 checked>No</label></fieldset><label><input type=checkbox checked>I agree</label>')")
        await step("fetch('/v',{method:'POST',body:'x'}).catch(()=>0)&&1")
        ok("a chosen option is told with its question", ["Do you need a visa?", "No"] in seen[0]["values"] and ["I agree", "ticked"] in seen[0]["values"], seen[0]["values"])
        ok("what is empty or not ticked is told apart", "Why" not in seen[0]["empty"] and "Do you need a visa?" not in seen[0]["empty"], seen[0]["empty"])
        await page.evaluate("document.querySelector('[name=name]').value = ''; document.querySelector('input[type=checkbox]').checked = false")
        await step("fetch('/v',{method:'POST',body:'x'}).catch(()=>0)&&1")
        ok("...and so is what was taken out again", {"Name", "I agree"} <= set(seen[-1]["empty"]), seen[-1]["empty"])
        await step("location.href='/search?q=ai&where=Pune'")
        ok("an ordinary address is no question", not seen and GOT, seen)
        await page.goto(home)
        await step("location.href='/apply?name=Asha+Rao&mail=asha%40example.com&x=1'")
        ok("answers put into an address are", len(seen) == 1 and not GOT, (GOT, seen))
        ok("the way to this page is told", seen and seen[0]["trail"][-1].startswith(home), seen and seen[0].get("trail"))
        shut.touch(tab)
        await step("fetch('/stopped',{method:'POST',body:'x'}).catch(()=>0)&&1")
        ok("a click right after the agent's step doesn't make it the person's", not GOT and not seen[0]["by_hand"], (GOT, seen))
        shut.stepped[tab] = time.time() - 60
        shut.touch(tab)
        GOT.clear(), seen.clear()
        await page.evaluate("fetch('/byhand',{method:'POST',body:'secret thing'})&&1")
        await asyncio.sleep(0.7)
        ok("the person's own press goes at once; their words aren't passed on", GOT == ["POST /byhand"] and seen[0]["by_hand"] and not seen[0]["body"] and not seen[0]["values"], (GOT, seen))
        shut.touched.clear()
        said[0] = lambda q: (True, "", "final")
        news.clear()
        await page.goto(home)
        await step("document.getElementById('f').submit()")
        await asyncio.sleep(0.5)
        ok("with a yes it goes, and where it is sent on to as well", GOT == ["POST /form"] and page.url.endswith("/thanks") and len(seen) == 1, (GOT, page.url, len(seen)))
        ok("the site's answer is reported", [n["status"] for n in news] == [303] and news[0]["id"] == seen[0]["id"], news)
        said[0] = lambda q: (True, "", "watch")
        news.clear()
        await page.goto(home)
        await step("document.getElementById('f').submit()")
        await asyncio.sleep(5.5)
        ok("after a step that was no last one, the page is looked at", len(news) == 1 and "Thank you" in news[0]["after"]["text"], news)
        guarding.cancel()
        door.NOBODY = 1
        await page.goto(home)
        GOT.clear(), notes.clear()
        t = time.time()
        await page.evaluate("fetch('/a',{method:'POST',body:'x'}).catch(()=>0)")
        await asyncio.sleep(0.2)
        ok("with nobody to answer, nothing leaves", not GOT and "Nobody" in notes[0] and time.time() - t < 6, (GOT, notes))
        ok("nothing is left waiting", not any(shut.waiting.values()), shut.waiting)
        door.NOBODY = 15
        await page.goto(home)
        GOT.clear()
        await page.evaluate("fetch('/held',{method:'POST',body:'x'}).catch(()=>0)&&1")
        await asyncio.sleep(0.4)
        await asyncio.to_thread(shut.shut)
        await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(shut.ws.close(), shut.loop))
        await asyncio.sleep(0.6)
        ok("the server stops: what was held is thrown away, not sent", not GOT, GOT)
        await chrome.close()
        await asyncio.sleep(1)
        ok("Chrome gone: it is down", not shut.up)
    print(f"{len(FAILED)} failed")
    os._exit(bool(FAILED))


asyncio.run(main())
