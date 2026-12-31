"""The stealth browser's files: a build this server can't open is noticed, and the pinned one is installed over it. Offline:
the download is a small made-up zip."""
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import patch

import fetch

PROGRAM = {"darwin": "Camoufox.app/Contents/MacOS/camoufox", "win32": "camoufox.exe"}.get(sys.platform, "camoufox-bin")


def build(root: Path, name: str, program: str) -> None:
    file = root / "browsers" / "official" / name / program
    file.parent.mkdir(parents=True)
    file.write_text("")
    version, _, number = name.partition("-")
    (root / "browsers" / "official" / name / "version.json").write_text(json.dumps({"version": version, "build": number[:7]}))


INSTALL = """
import sys, hashlib
from pathlib import Path
import platformdirs
platformdirs.user_cache_dir = lambda *a, **k: sys.argv[1]
import setup_cli
from camoufox import addons, geolocation, pkgman
asked = []
def download(self, file, url):
    asked.append(url); file.write(Path(sys.argv[2]).read_bytes()); file.flush()
pkgman.CamoufoxFetcher.download_file = download
geolocation.download_mmdb = addons.maybe_download_addons = lambda *a: None
if sys.argv[3] == "right":
    setup_cli.STEALTH_SHA256 = dict.fromkeys(setup_cli.STEALTH_SHA256, hashlib.sha256(Path(sys.argv[2]).read_bytes()).hexdigest())
code = setup_cli.install_stealth_browser()
print("asked", *asked); sys.exit(code)
"""


def install(root: Path, archive: Path, checksum: str) -> subprocess.CompletedProcess:
    """In a process of its own: camoufox reads its folder once, when imported."""
    return subprocess.run([sys.executable, "-W", "ignore", "-c", INSTALL, str(root), str(archive), checksum],
                          check=False, capture_output=True, text=True, timeout=120, cwd=Path(fetch.__file__).parent)


def stealth_browser_tests() -> None:
    with tempfile.TemporaryDirectory() as folder:
        root, archive = Path(folder) / "camoufox", Path(folder) / "browser.zip"
        with patch("platformdirs.user_cache_dir", lambda *a, **k: str(root)):
            assert "not installed" in fetch.camoufox_problem()
            build(root, "159.0-beta.54-aaaaaaaa", PROGRAM.replace("Camoufox", "Camoucat").replace("camoufox", "camoucat"))
            said = fetch.camoufox_problem()
            assert "159.0-beta.54" in said and "can't open" in said and "stealth-browser" in said, said
            build(root, "158.0.1-beta.41-bbbbbbbb", PROGRAM)
            config = root / "config.json"
            config.write_text(json.dumps({"active_version": "browsers/official/158.0.1-beta.41-bbbbbbbb"}))
            assert fetch.camoufox_problem() == ""
            config.write_text(json.dumps({"active_version": "browsers/official/159.0-beta.54-aaaaaaaa"}))
            assert "can't open" in fetch.camoufox_problem(), "the active build decides, not an older one lying next to it"
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w") as z:
                z.writestr(PROGRAM, "made up")
            archive.write_bytes(data.getvalue())
            (root / ".0.5_FLAG").touch()
            wrong = install(root, archive, "wrong")
            assert wrong.returncode and "can't open" in fetch.camoufox_problem(), "a file with another checksum was installed"
            right = install(root, archive, "right")
            assert right.returncode == 0 and "/v158.0.1-beta.41/camoufox-158.0.1-beta.41-" in right.stdout, (right.stdout + right.stderr)[-600:]
            assert fetch.camoufox_problem() == ""
            installed = json.loads(config.read_text())["active_version"]
            assert hashlib.sha256(archive.read_bytes()).hexdigest()[:8] in installed, installed
            assert "asked\n" in install(root, archive, "right").stdout, "installed again over a working one"
