"""Small JSON state files under state/, written atomically so a crash or a second server
instance can never leave a half-written file behind."""
import json
import os
import shutil
import tempfile
import time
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


def archive_old(folder: Path, days: float) -> list[Path]:
    """Move top-level files in folder not modified for `days` days into folder/_old/. Moves, never
    deletes; an existing name there gets a number appended."""
    if days <= 0 or not folder.is_dir():
        return []
    cutoff = time.time() - days * 86400
    moved = []
    for f in folder.iterdir():
        if not f.is_file() or f.name.startswith(".") or f.stat().st_mtime > cutoff:
            continue
        target = folder / "_old" / f.name
        n = 1
        while target.exists():
            target = folder / "_old" / f"{f.stem}.{n}{f.suffix}"
            n += 1
        target.parent.mkdir(exist_ok=True)
        shutil.move(f, target)
        moved.append(target)
    return moved


def folder_size(folder: Path) -> int:
    """Bytes in all files under folder (0 if it doesn't exist)."""
    return sum(f.stat().st_size for f in folder.rglob("*") if f.is_file()) if folder.is_dir() else 0


def write_text_atomic(path: Path, text: str) -> None:
    """Write text so a concurrent reader sees the old file or the new one, never half of one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        f.write(text)
    os.replace(tmp, path)
