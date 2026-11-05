"""Small JSON state files under state/, written atomically so a crash or a second server
instance can never leave a half-written file behind."""
import json
import os
import shutil
import tempfile
from pathlib import Path

STATE = Path(os.environ.get("WEB_MCP_STATE_DIR") or Path(__file__).parent / "state")  # tests point this elsewhere


def load_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}  # missing or corrupt: start fresh rather than break every call


def save_json(path: Path, data: dict, private: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=1, sort_keys=True)
    if not private:
        os.chmod(tmp, 0o644)  # mkstemp creates 600; only secrets should stay that way
    os.replace(tmp, path)


def trim(cache: dict, size: int = 256) -> None:
    """Drop the oldest entries of an insertion-ordered in-memory cache beyond `size`."""
    while len(cache) > size:
        del cache[next(iter(cache))]


def rotate_log(path: Path, max_bytes: int) -> bool:
    """Keep path under max_bytes: past it, the log moves to path.1 (replacing the previous .1) and
    path is emptied in place. launchd holds the file open in append mode, so it can't be renamed."""
    try:
        if path.stat().st_size <= max_bytes:
            return False
    except FileNotFoundError:
        return False
    shutil.copyfile(path, path.with_name(path.name + ".1"))
    with open(path, "r+b") as f:
        f.truncate(0)
    return True
