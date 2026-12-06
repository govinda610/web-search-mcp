"""Local speech-to-text (whisper.cpp) for YouTube videos that have no captions.

Audio goes into a work folder under state/transcribe/ and, once transcribed, the whole folder is
moved (never deleted) to the system temp folder. Needs `whisper-cli` (brew install whisper-cpp)
and a ggml model: WHISPER_MODEL, default state/models/ggml-base.bin (142 MB, multilingual)."""
import asyncio
import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path

from store import STATE

MAX_MINUTES = 90  # longer videos would hold the CPU for too long; use media_download and transcribe by hand
MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-base.bin"


class TranscribeError(Exception):
    pass


async def _run(*cmd: str) -> None:
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
    try:
        _, err = await proc.communicate()
    except asyncio.CancelledError:
        proc.kill()
        raise
    if proc.returncode:
        raise TranscribeError(f"{cmd[0]} failed: {err.decode(errors='replace')[-300:]}")


def _download_audio(url: str, folder: Path) -> Path:
    import yt_dlp  # imported on first use: it costs 20 MB of memory the idle server doesn't need

    opts = {"paths": {"home": str(folder)}, "outtmpl": "audio.%(ext)s", "format": "bestaudio/best",
            "quiet": True, "noprogress": True, "noplaylist": True}
    with yt_dlp.YoutubeDL(opts) as ydl:
        minutes = (ydl.extract_info(url, download=False).get("duration") or 0) / 60
        if minutes > MAX_MINUTES:
            raise TranscribeError(f"video is {minutes:.0f} minutes; local transcription stops at {MAX_MINUTES}")
        ydl.download([url])
    return next(folder.glob("audio.*"))


async def transcribe(url: str, lang: str = "auto") -> list[tuple[float, str]]:
    """(start seconds, text) segments of the audio at url (anything yt-dlp can fetch) or at a local file path."""
    model = Path(os.environ.get("WHISPER_MODEL") or STATE / "models" / "ggml-base.bin")
    if not model.exists():
        raise TranscribeError(f"no Whisper model at {model}; download {MODEL_URL} to that path")
    if not shutil.which("whisper-cli"):
        import hostenv

        raise TranscribeError("whisper-cli not found; " + hostenv.install_hint("whisper-cli"))
    folder = STATE / "transcribe" / uuid.uuid4().hex[:12]
    folder.mkdir(parents=True)
    try:
        if Path(url).is_file():
            source = Path(url)
        else:
            source = await asyncio.to_thread(_download_audio, url, folder)
        wav = folder / "audio16k.wav"
        await _run("ffmpeg", "-y", "-i", str(source), "-ar", "16000", "-ac", "1", str(wav))
        await _run("whisper-cli", "-m", str(model), "-f", str(wav), "-l", lang, "-oj", "-of", str(folder / "out"), "-np")
        segments = json.loads((folder / "out.json").read_text())["transcription"]
        return [(s["offsets"]["from"] / 1000, s["text"].strip()) for s in segments if s["text"].strip() != "[BLANK_AUDIO]"]  # Whisper's mark for silence
    finally:
        trash = Path(tempfile.gettempdir()) / "web-search-mcp-trash"
        trash.mkdir(exist_ok=True)
        shutil.move(str(folder), str(trash / folder.name))
