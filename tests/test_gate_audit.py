"""Under BROWSER_CONFIRM=never nobody is asked, but a consequential action is still written to the action log, so
an approvals audit (jobhuntai's `jh act audit`) can compare it with what the person approved."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import browser_actions as ba
import store


class NeverModeAuditTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(store, "STATE", self.state))
        self.enterContext(mock.patch.dict(os.environ, {"BROWSER_CONFIRM": "never"}))

    def rows(self):
        log = self.state / "browser-actions.jsonl"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_a_consequential_action_goes_ahead_and_is_logged_as_unasked(self):
        answer = asyncio.run(ba.gate("browser_click", 'click [5] button "Send"', True, words={"send"}, ref="5"))
        self.assertEqual(answer, "")
        [row] = self.rows()
        self.assertEqual((row["tool"], row["outcome"], row["gated"]), ("browser_click", "unasked", False))
        self.assertEqual((row["action"], row["words"], row["ref"]), ('click [5] button "Send"', ["send"], "5"))

    def test_an_ordinary_action_writes_nothing_extra(self):
        self.assertEqual(asyncio.run(ba.gate("browser_click", 'click [6] link "Jobs"', False)), "")
        self.assertEqual(self.rows(), [])


if __name__ == "__main__":
    unittest.main()
