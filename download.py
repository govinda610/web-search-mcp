"""Download video or audio from YouTube and ~1800 other sites with yt-dlp (ffmpeg converts).

Blocking yt-dlp runs in a worker thread; progress is polled into MCP progress notifications,
and a cancelled call stops the download at the next progress tick."""
import asyncio
import re
import tempfile
from pathlib import Path

LOGIN = re.compile(r"log ?in|sign ?in|cookies|account|members|private|confirm your age|subscri|premium", re.IGNORECASE)
AUDIO = {"mp3", "m4a", "opus", "flac", "wav"}
VIDEO = {"mp4", "mkv", "webm"}
MAX_PLAYLIST_ITEMS = 50


class Cancelled(Exception):
    pass


def _options(fmt: str, max_height: int, folder: Path, playlist: bool, subtitles: bool, hook, language: str = "en",
             cookies: str = "") -> dict:
    opts = {
        "paths": {"home": str(folder)},
        # a playlist gets its own folder, its items numbered in order
        "outtmpl": {"default": ("%(playlist_title,playlist_id|Playlist).100B/%(playlist_index)03d - " if playlist else "")
                               + "%(title).150B [%(id)s].%(ext)s", "pl_thumbnail": ""},
        "windowsfilenames": True,  # no characters that break other tools
        "noplaylist": not playlist,
        "playlistend": MAX_PLAYLIST_ITEMS,
        "overwrites": False,
        "quiet": True,
        "noprogress": True,
        "progress_hooks": [hook],
    }
    if cookies:
        opts["cookiefile"] = cookies
    if fmt in AUDIO:
        opts["format"] = "bestaudio/best"
        opts["postprocessors"] = [{"key": "FFmpegExtractAudio", "preferredcodec": fmt, "preferredquality": "0"},
                                  {"key": "FFmpegMetadata"}]
        if fmt != "wav":  # no room for a cover in it
            opts["writethumbnail"] = True
            opts["postprocessors"] += [{"key": "FFmpegThumbnailsConvertor", "format": "jpg", "when": "before_dl"},
                                       {"key": "EmbedThumbnail"}]
        return opts
    height = f"[height<={max_height}]" if max_height else ""
    opts["format"] = f"bv*{height}+ba/b{height}"
    opts["merge_output_format"] = fmt
    if fmt == "mp4":  # h264/aac play everywhere; same preference as yt-dlp's own "-t mp4" preset
        opts["format_sort"] = ["vcodec:h264", "lang", "quality", "res", "fps", "hdr:12", "acodec:aac"]
        opts["postprocessors"] = [{"key": "FFmpegVideoRemuxer", "preferedformat": "mp4"}]
    if subtitles:
        codes = [f"{base}{dash}{region.upper()}" for base, dash, region in (c.strip().partition("-") for c in language.split(",")) if base]
        # en, en-US, en-orig, but not "en-fr": YouTube's translation of the French ones
        opts.update(writesubtitles=True, writeautomaticsub=True,
                    subtitleslangs=[f"(?-i:{c}(-[A-Z].*|-orig)?)" for c in codes],
                    postprocessors=opts.get("postprocessors", []) + [{"key": "FFmpegEmbedSubtitle"}])
    # title, date, uploader and chapter marks inside the file
    opts["postprocessors"] = opts.get("postprocessors", []) + [{"key": "FFmpegMetadata", "add_chapters": True}]
    return opts


def _saved_files(info: dict) -> list[Path]:
    entries = info.get("entries") or [info]
    files = []
    for entry in entries:
        if not entry:
            continue
        for item in entry.get("requested_downloads") or []:
            path = Path(item.get("filepath") or item.get("_filename") or "")
            if path.is_file():
                files.append(path)
    return files


def knows(url: str) -> bool:
    """Has yt-dlp a reader of its own for this address (not its try-any-page one)?"""
    from yt_dlp.extractor import gen_extractor_classes

    return any(ie.suitable(url) for ie in gen_extractor_classes() if ie.ie_key() != "Generic")


async def _browser_cookies(url: str, path: Path) -> bool:
    """The agent Chrome's cookies for this site, in the file format yt-dlp reads: a video only its signed-in user may see."""
    import chrome

    try:
        async with chrome.browser() as b:
            cookies = await b.contexts[0].cookies(url)
    except Exception:  # noqa: BLE001 - no agent Chrome here
        return False
    rows = ["\t".join([c["domain"], str(c["domain"].startswith(".")).upper(), c["path"], str(c["secure"]).upper(),
                       str(max(0, int(c["expires"]))), c["name"], c["value"]]) for c in cookies]
    path.touch(mode=0o600)
    path.write_text("# Netscape HTTP Cookie File\n" + "\n".join(rows) + "\n")
    return bool(rows)


async def download(url: str, fmt: str = "mp4", max_height: int = 1080, folder: Path = Path("."), playlist: bool = False,
                   subtitles: bool = False, on_progress=None, language: str = "en") -> str:
    """Save a video or its audio. One that asks for a login is tried again as the agent Chrome's signed-in user."""
    try:
        return await _download(url, fmt, max_height, folder, playlist, subtitles, on_progress, language)
    except RuntimeError as e:
        if subtitles and "subtitles" in str(e):  # e.g. YouTube limits translated ones: the video matters more
            saved = await _download(url, fmt, max_height, folder, playlist, False, on_progress, language)
            return f"{saved}\n(Without subtitles: {e})"
        if not LOGIN.search(str(e)) or "not a bot" in str(e):  # a check on this network, not on who is asking
            raise
        with tempfile.TemporaryDirectory() as tmp:
            cookies = Path(tmp, "cookies.txt")
            if not await _browser_cookies(url, cookies):
                raise
            return await _download(url, fmt, max_height, folder, playlist, subtitles, on_progress, language, str(cookies))


async def _download(url: str, fmt: str, max_height: int, folder: Path, playlist: bool, subtitles: bool, on_progress,
                    language: str, cookies: str = "") -> str:
    folder.mkdir(parents=True, exist_ok=True)
    state = {"status": "starting", "line": "", "cancel": False}

    def hook(d: dict) -> None:
        if state["cancel"]:
            raise Cancelled("download cancelled")
        name = Path(d.get("filename", "")).name
        if d["status"] == "downloading":
            done, total = d.get("downloaded_bytes") or 0, d.get("total_bytes") or d.get("total_bytes_estimate")
            state["line"] = f"{name}: {done / 1e6:.0f}/{total / 1e6:.0f} MB" if total else f"{name}: {done / 1e6:.0f} MB"
        elif d["status"] == "finished":
            state["line"] = f"{name}: converting"

    import yt_dlp  # imported on first use: it costs 20 MB of memory the idle server doesn't need

    def run() -> dict:
        with yt_dlp.YoutubeDL(_options(fmt, max_height, folder, playlist, subtitles, hook, language, cookies)) as ydl:
            return ydl.extract_info(url, download=True)

    worker = asyncio.create_task(asyncio.to_thread(run))
    try:
        while not worker.done():
            await asyncio.sleep(2)
            if on_progress and state["line"]:
                await on_progress(state["line"])
        info = await worker
    except asyncio.CancelledError:
        state["cancel"] = True  # the thread stops at its next progress tick
        raise
    except yt_dlp.utils.DownloadError as e:
        raise RuntimeError(str(e).removeprefix("ERROR: ")) from e

    files = _saved_files(info)
    if not files:
        raise RuntimeError("yt-dlp finished but no file was saved (already downloaded, or nothing matched)")
    title = info.get("title") or url
    lines = [f"Saved {len(files)} file(s) from {title!r} ({info.get('extractor_key', '')}):"]
    lines += [f"  {f} ({f.stat().st_size / 1e6:.1f} MB)" for f in files]
    if info.get("_type") == "playlist" and len(info.get("entries") or []) >= MAX_PLAYLIST_ITEMS:
        lines.append(f"(stopped at the first {MAX_PLAYLIST_ITEMS} playlist items)")
    return "\n".join(lines)

