"""Download a magnet link or .torrent file, all of it or only the files you pick. aria2c is the CLI that does the
actual BitTorrent work; this just drives it and reports what landed on disk.
"""
import asyncio
import hashlib
import re
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

import media
from net import http
from torrent_sites import _feed

ARIA2C = shutil.which("aria2c")
STALL_SECONDS = 300  # give up when nothing has arrived for this long (dead torrent, no seeders)
# media.search() returns bare magnets (hash and name) to keep results short. With no trackers,
# peers can only come from DHT, which starts empty, so a healthy torrent can sit at 0 peers.
# These are long-running public trackers; download() adds them, and so does the page's Copy magnet.
TRACKERS = [
    "udp://tracker.opentrackr.org:1337/announce",
    "udp://open.stealth.si:80/announce",
    "udp://tracker.torrent.eu.org:451/announce",
    "udp://open.demonii.com:1337/announce",
    "udp://explodie.org:6969/announce",
    "udp://tracker.dler.org:6969/announce",
]
DHT_BOOTSTRAP = "router.bittorrent.com:6881"


TRACKER_LIST = "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt"  # checked daily by its authors
METADATA_SECONDS = 120  # to find the file list of a magnet


def with_trackers(magnet: str) -> str:
    """The magnet plus any of TRACKERS it doesn't already list."""
    return magnet + "".join(f"&tr={quote(t, safe='')}" for t in TRACKERS if quote(t, safe="") not in magnet)


async def trackers() -> list[str]:
    """TRACKERS plus the ones that work best today; more trackers find peers for a badly seeded torrent."""
    async def read():
        return (await http(TRACKER_LIST)).text
    try:
        today = re.findall(r"^(?:udp|https?)://\S+$", await _feed(TRACKER_LIST, 24 * 3600, read), re.MULTILINE)
    except Exception:  # noqa: BLE001 - the built-in list is enough
        today = []
    return list(dict.fromkeys([*TRACKERS, *today[:20]]))


def _decode(data: bytes, i: int = 0):
    """One value of the bencode format torrent files use, and where it ends."""
    c = data[i:i + 1]
    if c == b"i":
        end = data.index(b"e", i)
        return int(data[i + 1:end]), end + 1
    if c in (b"l", b"d"):
        out, i = [], i + 1
        while data[i:i + 1] != b"e":
            value, i = _decode(data, i)
            out.append(value)
        return (out if c == b"l" else dict(zip(out[::2], out[1::2]))), i + 1
    colon = data.index(b":", i)
    end = colon + 1 + int(data[i:colon])
    return data[colon + 1:end], end


def contents(path: Path) -> tuple[list[tuple[str, int]], bool]:
    """The (name, size) of every file in a .torrent, numbered from 1 as aria2c does, and whether it is private."""
    try:
        info = _decode(path.read_bytes())[0][b"info"]
        files = [("/".join(p.decode("utf-8", "replace") for p in f[b"path"]), f[b"length"]) for f in info.get(b"files", [])]
        return files or [(info[b"name"].decode("utf-8", "replace"), info[b"length"])], bool(info.get(b"private"))
    except (KeyError, ValueError, TypeError, IndexError, RecursionError) as e:
        raise RuntimeError("that is not a torrent file") from e


def listing(files: list[tuple[str, int]]) -> str:
    lines = [f"{n}. {name} ({media._size(size)})" for n, (name, size) in enumerate(files, 1) if ".____padding" not in name]
    more = f"\n... and {len(lines) - 200} more" if len(lines) > 200 else ""
    return (f"{len(lines)} file(s), {media._size(sum(s for _, s in files))} in all:\n" + "\n".join(lines[:200]) + more
            + '\n(Nothing was downloaded. Save some of them with files="1,3-5" or words of their names.)')


def magnet_of(path: Path) -> str:
    """The bare magnet of a .torrent file: its hash is the hash of the "info" part as it stands in the file."""
    data, i = path.read_bytes(), 1
    while data[i:i + 1] != b"e":
        key, start = _decode(data, i)
        _, i = _decode(data, start)
        if key == b"info":
            return f"magnet:?xt=urn:btih:{hashlib.sha1(data[start:i], usedforsecurity=False).hexdigest()}"
    raise RuntimeError("that is not a torrent file")


def pick(files: list[tuple[str, int]], wanted: str) -> list[int]:
    """The numbers `wanted` names: "1,3-5", or words every file name must contain ("s01e05", ".srt")."""
    if re.fullmatch(r"[\d,\s-]+", wanted):
        out = set()
        for first, last in re.findall(r"(\d+)(?:\s*-\s*(\d+))?", wanted):
            out |= set(range(int(first), int(last or first) + 1))
        chosen = sorted(n for n in out if 1 <= n <= len(files))
    else:
        chosen = [n for n, (name, _) in enumerate(files, 1)
                  if ".____padding" not in name and all(w in name.lower() for w in wanted.lower().split())]
    if not chosen:
        raise RuntimeError(f"no file of this torrent matches {wanted!r}; files=\"list\" shows them")
    return chosen


async def _metadata(magnet: str, folder: Path) -> Path:
    """The .torrent file of a magnet, asked from its peers."""
    proc = await asyncio.create_subprocess_exec(
        ARIA2C, with_trackers(magnet), "--dir", str(folder), "--bt-metadata-only=true", "--bt-save-metadata=true",
        f"--dht-entry-point={DHT_BOOTSTRAP}", f"--bt-tracker={','.join(await trackers())}",
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    try:
        await asyncio.wait_for(proc.wait(), METADATA_SECONDS)
    except TimeoutError:
        pass
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    found = next(folder.glob("*.torrent"), None)
    if not found:
        raise RuntimeError(f"no peer gave the file list within {METADATA_SECONDS}s (no reachable seeders?)")
    return found


async def download(magnet: str, folder: str, on_progress=None,
                   seed: bool = False, timeout: int | None = None, files: str = "") -> str:
    """Fetch one magnet or .torrent file (its path) with aria2c into folder. files="list" only says what is inside;
    "1,3-5" or words of a file name fetch just those. on_progress(line), if given, is awaited with
    each progress line aria2c prints while downloading. A torrent that stalls for
    STALL_SECONDS is abandoned. seed=False (the default) stops
    the moment the download completes (--seed-time=0); seed=True keeps seeding until timeout
    or the process is killed. Returns the saved file name(s) and total size, or raises with a
    clear message if aria2c isn't installed, times out, or exits with an error."""
    if not ARIA2C:
        import hostenv

        raise RuntimeError("aria2c not found. Install it: " + hostenv.install_hint("aria2c"))
    dest = Path(folder).expanduser()
    dest.mkdir(parents=True, exist_ok=True)
    inside, private = [], False
    with tempfile.TemporaryDirectory() as tmp:
        if files and magnet.startswith("magnet:"):
            magnet = str(await _metadata(magnet, Path(tmp)))
        if not magnet.startswith("magnet:"):
            inside, private = contents(Path(magnet))
        if files == "list":
            return listing(inside)
        if not files:
            return await _run(magnet, dest, on_progress, seed, timeout, [], private)
        # The chosen files are made in a folder of their own, because aria2c also writes the edges of their neighbours, and
        # deletes files chosen earlier if told not to keep those. A run that fails leaves it: the next one goes on from there.
        chosen = pick(inside, files)
        work = dest / f".{hashlib.sha1(Path(magnet).read_bytes(), usedforsecurity=False).hexdigest()[:12]}.part"
        await _run(magnet, work, on_progress, seed, timeout, chosen, private)
        wanted = [inside[n - 1][0] for n in chosen]
        found = [next((f for f in work.rglob(Path(name).name) if f.as_posix().endswith(f"/{name}")), None) for name in wanted]
        saved = []
        for f in filter(None, found):
            to = dest / f.relative_to(work)
            to.parent.mkdir(parents=True, exist_ok=True)
            saved.append(f.replace(to))
        shutil.rmtree(work, ignore_errors=True)
        return _report(saved, dest)


async def _run(source: str, dest: Path, on_progress, seed: bool, timeout: int | None, chosen: list[int],
               private: bool) -> str:
    started = time.time()
    args = [ARIA2C, with_trackers(source) if source.startswith("magnet:") else source, "--dir", str(dest), "--summary-interval=2",
            "--console-log-level=warn", f"--bt-stop-timeout={STALL_SECONDS}", f"--dht-entry-point={DHT_BOOTSTRAP}"]
    if not private:  # a private tracker's torrent must not be shown to others
        args.append(f"--bt-tracker={','.join(await trackers())}")
    if chosen:
        args.append(f"--select-file={','.join(map(str, chosen))}")
    if not seed:
        args.append("--seed-time=0")
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE,
                                                stderr=asyncio.subprocess.STDOUT)

    last = {"line": ""}

    async def stream():
        async for raw in proc.stdout:
            line = raw.decode("utf-8", "replace").rstrip()
            if line.startswith("[#"):
                last["line"] = line
            if line.startswith("[#") and on_progress:  # "[#id 1.2MiB/700MiB(0%) CN:5 DL:1.1MiB ETA:10m]"
                await on_progress(line)

    try:
        await asyncio.wait_for(asyncio.gather(stream(), proc.wait()), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"download timed out after {timeout}s")
    if proc.returncode == 7:  # aria2c's "unfinished download": --bt-stop-timeout gave up on it
        raise RuntimeError(f"nothing arrived for {STALL_SECONDS}s, so it was abandoned (no reachable "
                           f"seeders?). Last status: {last['line'] or 'none'}")
    if proc.returncode != 0:
        raise RuntimeError(f"aria2c exited with status {proc.returncode}. Last status: {last['line'] or 'none'}")

    return _report(sorted(f for f in dest.rglob("*") if f.is_file() and f.suffix != ".aria2" and f.stat().st_mtime >= started
                          and not any(p.endswith(".part") for p in f.relative_to(dest).parts)), dest)


def _report(saved: list[Path], dest: Path) -> str:
    if not saved:
        raise RuntimeError("aria2c finished but no new file was found in the folder")
    total = sum(f.stat().st_size for f in saved)
    return f"saved {len(saved)} file(s), {media._size(total)}, to {dest}: {', '.join(str(f.relative_to(dest)) for f in saved)}"
