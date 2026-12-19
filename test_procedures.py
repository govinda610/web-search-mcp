"""Replayable procedures: the rules (procedures.py) and the recorded flow end to end (browser_actions.py).

Run: uv run python test_procedures.py
The browser tests drive a local page served from a temp dir, in a tab of the agent Chrome at CHROME_CDP_URL
(default http://127.0.0.1:9444), and close their tab afterwards. They are skipped when that Chrome is not running.
Procedures are written to a temp state dir, never to the real state/."""
import atexit
import functools
import http.server
import json
import logging
import os
import shutil
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

SITE = Path(tempfile.mkdtemp(prefix="procedures-site-"))
STATE = Path(tempfile.mkdtemp(prefix="procedures-state-"))
os.environ["WEB_MCP_STATE_DIR"] = str(STATE)  # before the imports: store.py reads it when it loads
os.environ.setdefault("CHROME_CDP_URL", "http://127.0.0.1:9444")
os.environ["FETCH_ALLOW_PRIVATE"] = "1"  # the test page is served from 127.0.0.1
atexit.register(shutil.rmtree, SITE, True)
atexit.register(shutil.rmtree, STATE, True)

import browser_actions as ba
import procedures

logging.getLogger("asyncio").setLevel(logging.ERROR)  # IsolatedAsyncioTestCase runs in debug mode: silence its timing notes

PAGE1 = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Profile</title></head><body>
<h1>Profile</h1>
<label>Full name <input type="text" aria-label="Full name"></label>
<label>Email <input type="email" aria-label="Email"></label>
<label>Password <input type="password" aria-label="Password"></label>
<label>Role <select aria-label="Role"><option>Designer</option><option>Engineer</option></select></label>
<button type="button" onclick="document.getElementById('status').textContent = 'Saved'">Save profile</button>
<a href="page2.html">Next step</a>
<p id="status"></p>
</body></html>
"""
PAGE2 = ('<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Done</title></head>'
         "<body><h1>Done</h1><p>Profile saved.</p></body></html>\n")
PROFILE_FLOW = {"Ada Lovelace": "name", "ada@example.test": "email"}


def el(role: str, name: str, ref: str, frame: int = 0) -> dict:
    """An element as browser_actions' snapshot lists it (only the keys procedures.py reads)."""
    return {"ref": ref, "role": role, "name": name, "fidx": frame}


class RulesTest(unittest.TestCase):
    def test_page_of_keeps_host_and_path_and_marks_ids(self):
        self.assertEqual(procedures.page_of("https://naukri.com/jobs/123/view?x=1"), "naukri.com/jobs/*/view")
        self.assertEqual(procedures.page_of("https://a.test/"), "a.test")
        self.assertEqual(procedures.page_of("about:blank"), "")

    def test_target_is_role_name_frame_and_index_among_equals(self):
        before = [el("button", "Save", "11"), {"ref": "", "key": "0:label:x"}, el("button", "Save", "12"),
                  el("button", "Save", "f1e5", frame=1)]
        target = procedures.target_of(before, before[2])
        self.assertEqual(target, {"role": "button", "name": "Save", "frame": 0, "index": 1, "count": 2})
        after = [el("link", "Home", "40"), el("button", "Save", "77"), el("button", "Save", "91")]
        self.assertEqual(procedures.find(after, target)["ref"], "91")  # the refs changed; the target did not

    def test_find_stops_when_the_number_of_look_alikes_changed(self):
        # One more "Save" button above the recorded one would shift the index onto the wrong element: stop instead.
        target = {"role": "button", "name": "Save", "frame": 0, "index": 1, "count": 2}
        three = [el("button", "Save", "1"), el("button", "Save", "2"), el("button", "Save", "3")]
        self.assertIsNone(procedures.find(three, target))
        single = {"role": "button", "name": "Apply", "frame": 0, "index": 0, "count": 1}
        self.assertEqual(procedures.find([el("button", "Apply", "9")], single)["ref"], "9")
        old = {"role": "button", "name": "Save", "frame": 0, "index": 0}  # saved before counts were kept
        self.assertEqual(procedures.find(three, old)["ref"], "1")

    def test_find_is_none_when_the_element_is_gone(self):
        target = {"role": "button", "name": "Save", "frame": 0, "index": 0}
        self.assertIsNone(procedures.find([el("button", "Save changes", "5")], target))
        self.assertIsNone(procedures.find([el("button", "Save", "5", frame=1)], target))  # another frame

    def test_fill_and_missing_leave_the_login_placeholders_alone(self):
        step = {"action": "type", "args": {"text": "{{name}} {{password}}"}}
        self.assertEqual(procedures.missing([step], {}), ["name"])
        self.assertEqual(procedures.fill(step, {"name": "Ada", "password": "x"})["args"]["text"], "Ada {{password}}")

    def test_save_replaces_only_the_typed_values(self):
        target = {"role": "textbox", "name": "Full name", "frame": 0, "index": 0}
        steps = [{"action": "type", "page": "a.test/p", "target": target,
                  "args": {"text": "Ada", "enter": False, "slowly": False}},
                 {"action": "click", "page": "a.test/p", "args": {"double": False, "new_tab": False}}]
        self.assertEqual(procedures.save("ada_flow", steps, {"Ada": "name"}), ["name"])
        saved = procedures.load("ada_flow")["steps"]
        self.assertEqual(saved[0]["args"]["text"], "{{name}}")
        self.assertEqual(saved[0]["action"], "type")

    def test_save_refuses_a_param_that_matches_nothing(self):
        steps = [{"action": "type", "page": "a.test/p", "args": {"text": "Ada"}}]
        with self.assertRaises(ValueError) as caught:
            procedures.save("bad_flow", steps, {"Bob": "email"})
        self.assertIn("email", str(caught.exception))
        self.assertNotIn("Bob", str(caught.exception))  # the value is never echoed back

    def test_procedure_names_are_plain_file_names(self):
        for bad in ("../x", "A B", "", "x/y"):
            with self.subTest(name=bad), self.assertRaises(ValueError):
                procedures.path_of(bad)

    def test_report_says_where_it_stopped_and_what_is_left(self):
        text = procedures.report("p", ["[ok] type textbox \"Email\""], ['click button "Save"', "press Enter"],
                                 stop='no button "Save" on this page')
        self.assertIn('stopped at step 2 of 3: no button "Save" on this page', text)
        self.assertIn('2. click button "Save"', text)
        self.assertTrue(procedures.report("p", ["a", "b"], [], last="FINAL").endswith("FINAL"))


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):  # the test output stays readable
        pass


def cdp_up() -> bool:
    try:
        urllib.request.urlopen(os.environ["CHROME_CDP_URL"].rstrip("/") + "/json/version", timeout=3).close()
    except OSError:
        return False
    return True


class LiveTest(unittest.IsolatedAsyncioTestCase):
    """Flows recorded and replayed on the local page, in a tab of the agent Chrome."""

    @classmethod
    def setUpClass(cls):
        if not cdp_up():
            raise unittest.SkipTest("the agent Chrome (CHROME_CDP_URL) is not running")
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(SITE)))
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    async def asyncSetUp(self):
        (SITE / "page1.html").write_text(PAGE1)
        (SITE / "page2.html").write_text(PAGE2)

    async def asyncTearDown(self):
        await ba.close()  # our tab, and the connection once no tab of ours is left

    async def ref(self, name: str) -> str:
        await ba.snapshot()
        return next(e["ref"] for e in ba.S.elements if e["ref"] and e["name"] == name)

    async def record_profile(self) -> str:
        await ba.open_url(f"{self.base}/page1.html")
        await ba.type_text(await self.ref("Full name"), "Ada Lovelace")
        await ba.type_text(await self.ref("Email"), "ada@example.test")
        await ba.select(await self.ref("Role"), "Engineer")
        await ba.click(await self.ref("Save profile"))
        await ba.click(await self.ref("Next step"))
        return await ba.procedure("save profile_flow", json.dumps({"params": PROFILE_FLOW}))

    async def test_record_then_replay_with_new_values(self):
        saved = await self.record_profile()
        self.assertIn("saved procedure profile_flow: 5 steps", saved)
        await ba.open_url(f"{self.base}/page1.html?again")
        out = await ba.procedure("run profile_flow", json.dumps({"name": "Grace Hopper", "email": "grace@example.test"}))
        self.assertIn("[ok] procedure profile_flow: 5 steps ran", out)
        self.assertIn('filled "Grace Hopper"', out)
        self.assertTrue(ba.S.page.url.endswith("/page2.html"), ba.S.page.url)

    async def test_missing_element_stops_and_returns_the_rest(self):
        await self.record_profile()
        (SITE / "page1.html").write_text(PAGE1.replace("Save profile", "Save changes"))
        await ba.open_url(f"{self.base}/page1.html?changed")
        out = await ba.procedure("run profile_flow", json.dumps({"name": "Grace", "email": "g@example.test"}))
        self.assertIn('stopped at step 4 of 5: no button "Save profile" on this page', out)
        self.assertIn('4. click button "Save profile"', out)
        self.assertIn('5. click link "Next step"', out)

    async def test_another_site_stops_before_the_first_step(self):
        await self.record_profile()
        await ba.open_url(self.base.replace("127.0.0.1", "localhost") + "/page1.html")
        out = await ba.procedure("run profile_flow", json.dumps({"name": "Grace", "email": "g@example.test"}))
        self.assertIn("stopped at step 1 of 5: this is localhost, but the procedure ran on 127.0.0.1", out)

    async def test_another_page_of_the_same_site_runs_while_its_elements_match(self):
        # Apply pages differ per job (/job/<city>/<title>_<id>/apply): the elements decide, not the path.
        await self.record_profile()
        await ba.open_url(f"{self.base}/page2.html")
        out = await ba.procedure("run profile_flow", json.dumps({"name": "Grace", "email": "g@example.test"}))
        self.assertIn("stopped at step 1 of 5: no ", out)

    async def test_a_password_is_saved_as_a_placeholder(self):
        await ba.open_url(f"{self.base}/page1.html")
        await ba.type_text(await self.ref("Password"), "hunter2-secret")
        await ba.procedure("save pw_flow")
        saved = (STATE / "procedures" / "pw_flow.json").read_text()
        self.assertIn("{{password}}", saved)
        self.assertNotIn("hunter2-secret", saved)
        self.assertNotIn("hunter2-secret", (STATE / "browser-actions.jsonl").read_text())

    async def test_start_clears_the_recording(self):
        await ba.open_url(f"{self.base}/page1.html")
        await ba.type_text(await self.ref("Email"), "x@example.test")
        await ba.procedure("start")
        with self.assertRaises(ba.BrowserError):
            await ba.procedure("save empty_flow")

    async def test_form_steps_record_and_replay(self):
        await ba.open_url(f"{self.base}/page1.html")
        await ba.form([{"label": "Full name", "value": "Ada Lovelace"}, {"label": "Email", "value": "ada@example.test"}])
        await ba.procedure("save form_flow", json.dumps({"params": PROFILE_FLOW}))
        await ba.open_url(f"{self.base}/page1.html?again")
        out = await ba.procedure("run form_flow", json.dumps({"name": "Grace Hopper", "email": "grace@example.test"}))
        self.assertIn("[ok] procedure form_flow: 1 steps ran", out)
        self.assertIn('filled "Grace Hopper"', out)

    async def test_replay_needs_its_values(self):
        await self.record_profile()
        await ba.open_url(f"{self.base}/page1.html?again")
        with self.assertRaises(ba.BrowserError) as caught:
            await ba.procedure("run profile_flow")
        self.assertIn("needs these values in code: email, name", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
