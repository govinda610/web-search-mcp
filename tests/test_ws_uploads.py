"""ws sends a file along before the browser attaches it, whichever way the upload is written."""

import importlib.machinery
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest import mock

loader = importlib.machinery.SourceFileLoader("ws_cli", str(Path(__file__).parent.parent / "ws"))
ws = importlib.util.module_from_spec(importlib.util.spec_from_loader("ws_cli", loader))
loader.exec_module(ws)


class UploadTests(unittest.TestCase):
    def ran(self, *words, token="t"):
        called = []
        with mock.patch.multiple(ws, TOKEN=token, MCP_URL="http://127.0.0.1:1/mcp", send_file=lambda path: f"files/{Path(path).name}", call_tool=lambda tool, args: called.append((tool, args)) or ("ok", False)), \
                mock.patch.object(ws.sys, "argv", ["ws", *words]), self.assertRaises(SystemExit):
            ws.main()
        return called[0][1]

    def test_every_way_to_write_an_upload_sends_the_file(self):
        with tempfile.TemporaryDirectory() as folder:
            file = Path(folder) / "resume.pdf"
            file.write_bytes(b"%PDF")
            self.assertEqual(self.ran("browse", "upload", "9", str(file))["path"], "files/resume.pdf")
            self.assertEqual(self.ran("call", "browser", f'{{"action": "upload", "ref": "9", "path": "{file}"}}')["path"], "files/resume.pdf")
            self.assertEqual(self.ran("call", "browser", f'{{"action": "batch", "steps": [{{"action": "upload", "ref": "9", "path": "{file}"}}]}}')["steps"][0]["path"], "files/resume.pdf")
            self.assertEqual(self.ran("browse", "upload", "9", str(file), token="")["path"], str(file))  # the owner's own server reads it itself

    def test_what_is_on_the_server_already_stays(self):
        self.assertEqual(self.ran("browse", "upload", "9", "files/other.pdf")["path"], "files/other.pdf")


if __name__ == "__main__":
    unittest.main()
