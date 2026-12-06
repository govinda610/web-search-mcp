"""OCR for scanned PDF pages and fetched images, with Apple Vision (VNRecognizeTextRequest: accurate
mode, language correction, auto-detected language) through a tiny Swift helper compiled once into
state/bin/ (rebuilt when missing or when the embedded source changes).

fetch.to_text keeps the pymupdf text layer of every page and OCRs only pages that have no usable
text and are covered by an image; the OCR text replaces that page's text layer, the page is
labelled "[page N: OCR]" and a footer says how many pages were OCRed or skipped. A document gets
at most MAX_PAGES OCR pages / MAX_SECONDS, so the agent can tell a partial read. Results are
cached per (document sha256, page) under state/ocr/. OCR_ENGINE=none turns OCR off.

A structure tier (OCRia-nano-1 via LiteParse, for tables / multi-column pages) or a quality tier
(Granite Docling V2 500M via MLX-VLM, LightOnOCR-3-0.8B) plugs in as another ENGINE value handled
in _page_text(): render the page with _page_image() the same way and return its text.
"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

import store

ENGINE = os.environ.get("OCR_ENGINE") or ("vision" if sys.platform == "darwin"  # Apple Vision on a Mac,
                                          else "tesseract" if shutil.which("tesseract") else "none")  # else Tesseract
ENGINE_NAME = {"vision": "Apple Vision", "tesseract": "Tesseract"}.get(ENGINE, ENGINE)
DPI = 200  # pages are rendered at this resolution for OCR; enough for 8-pt print
MAX_PAGES = 20  # OCR pages per document (cached ones included) ...
MAX_SECONDS = 60  # ... and this much OCR time, whichever limit comes first
MIN_TEXT_CHARS = 50  # below this many usable characters a page counts as having no text layer ...
MIN_IMAGE_COVERAGE = 0.5  # ... provided an image covers this share of the page (else nothing to OCR)
MIN_VECTOR_PATHS = 300  # a page with no text but this many vector paths is text drawn as outlines (OCR it)
_IMAGES = ("image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp", "image/tiff")
_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")  # PNG, JPEG: servers that send images as octet-stream
_JUNK = re.compile(r"[\s\uf000-\uf0ff\x00-\x08\x0e-\x1f]+")  # whitespace, private-use glyphs (broken font), control chars

_HELPER = r'''
// vision-ocr: reads a PNG/JPEG from stdin, prints one JSON object per recognised text line:
// {"t": text, "x", "y", "w", "h", "c": confidence}; the box is normalised (0..1), origin bottom-left.
import Foundation
import ImageIO
import Vision

let data = FileHandle.standardInput.readDataToEndOfFile()
guard let source = CGImageSourceCreateWithData(data as CFData, nil),
      let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
    FileHandle.standardError.write("cannot decode image\n".data(using: .utf8)!)
    exit(3)
}
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate         // the slower, more accurate recogniser
request.usesLanguageCorrection = true        // apply its language model
request.automaticallyDetectsLanguage = true  // English, Hindi (hi-IN), Marathi, ... per this macOS build
do {
    try VNImageRequestHandler(cgImage: image, options: [:]).perform([request])
} catch {
    FileHandle.standardError.write("\(error)\n".data(using: .utf8)!)
    exit(4)
}
for observation in request.results ?? [] {
    guard let candidate = observation.topCandidates(1).first else { continue }
    let box = observation.boundingBox
    let line: [String: Any] = ["t": candidate.string, "x": Double(box.minX), "y": Double(box.minY),
                               "w": Double(box.width), "h": Double(box.height), "c": Double(candidate.confidence)]
    FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: line))
    FileHandle.standardOutput.write("\n".data(using: .utf8)!)
}
'''
_BIN = store.STATE / "bin" / ("vision-ocr-" + hashlib.sha256(_HELPER.encode()).hexdigest()[:8])
_CACHE = store.STATE / "ocr"


def is_image(content_type: str, body: bytes) -> bool:
    """A PNG/JPEG (by Content-Type or magic bytes): readable through OCR, unlike other binaries."""
    mime = content_type.split(";")[0].strip().lower()
    return mime in _IMAGES or body.startswith(_MAGIC)


def _helper() -> str:
    """Path of the compiled helper: built with swiftc on first use (a few seconds) and rebuilt when the
    embedded source changes, since its hash is in the binary's name."""
    if _BIN.exists():
        return str(_BIN)
    _BIN.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", suffix=".swift", dir=_BIN.parent, delete=False) as f:
        f.write(_HELPER)
    partial = _BIN.with_name(f"{_BIN.name}.{os.getpid()}")  # renamed into place, so a half-built binary is never used
    try:
        subprocess.run(["swiftc", "-O", "-o", str(partial), f.name], check=True, capture_output=True, timeout=120)
        os.replace(partial, _BIN)
    except subprocess.CalledProcessError as e:
        raise RuntimeError("swiftc failed: " + e.stderr.decode("utf-8", "replace")[-300:]) from e
    finally:
        os.unlink(f.name)
        partial.unlink(missing_ok=True)
    return str(_BIN)


def _reading_order(lines: list[dict]) -> str:
    """The recognised lines as text, top-to-bottom. The page is cut into vertical blocks: where full-width
    lines (a title, an abstract, a table row) overlap a block it is read row by row, left-to-right; a block
    no full-width line reaches is two-column and is read left column, then right."""
    def rows(group):
        if not group:
            return []
        heights = sorted(line["h"] for line in group)
        tolerance = 0.6 * heights[len(heights) // 2]  # lines whose centres are this close share a row
        out, row, centre = [], [], 0.0
        for line in sorted(group, key=lambda line: -(line["y"] + line["h"] / 2)):  # origin is bottom-left
            if row and abs(line["y"] + line["h"] / 2 - centre) < tolerance:
                row.append(line)
            else:
                if row:
                    out.append(" ".join(line["t"] for line in sorted(row, key=lambda line: line["x"])))
                row, centre = [line], line["y"] + line["h"] / 2
        if row:
            out.append(" ".join(line["t"] for line in sorted(row, key=lambda line: line["x"])))
        return out

    def left_of_centre(line):
        return line["x"] + line["w"] / 2 < 0.5

    full_width = [(line["y"], line["y"] + line["h"]) for line in lines
                 if line["x"] < 0.4 and line["x"] + line["w"] > 0.6]  # spans the middle, not just touches the centre
    blocks, block, two_column = [], [], None  # consecutive lines in the same kind of block
    for line in sorted(lines, key=lambda line: -(line["y"] + line["h"] / 2)):
        in_column = not any(y0 < line["y"] + line["h"] and line["y"] < y1 for y0, y1 in full_width)
        if in_column != two_column and block:
            blocks.append((two_column, block))
            block = []
        two_column = in_column
        block.append(line)
    if block:
        blocks.append((two_column, block))
    out = []
    for two_column, block in blocks:
        left = [line for line in block if left_of_centre(line)]
        out += rows(left) + rows([line for line in block if not left_of_centre(line)]) if two_column else rows(block)
    return "\n".join(out)


_tess_langs: str = ""


def _tesseract(image: bytes, timeout: float) -> str:
    """Tesseract (Linux): English, plus Hindi and any other OCR_LANGS whose data is installed."""
    global _tess_langs
    if not _tess_langs:
        have = set(subprocess.run(["tesseract", "--list-langs"], capture_output=True, text=True, timeout=20,  # noqa: S607
                                  check=False).stdout.split())
        wanted = os.environ.get("OCR_LANGS", "eng+hin").split("+")
        _tess_langs = "+".join(lang for lang in wanted if lang in have) or "eng"
    out = subprocess.run(["tesseract", "stdin", "stdout", "-l", _tess_langs, "--psm", "3"],  # noqa: S607
                         input=image, capture_output=True, timeout=max(1, timeout), check=False)
    if out.returncode:
        raise RuntimeError("tesseract: " + out.stderr.decode("utf-8", "replace")[-200:])
    text = out.stdout.decode("utf-8", "replace").replace("\u200d", "").replace("\u200c", "")  # Tesseract puts
    return re.sub(r"\n{3,}", "\n\n", text).strip()  # zero-width joiners in Indic words: "दिल्‍ली" would not match "दिल्ली"


def _recognise(image: bytes, timeout: float) -> str:
    """The text in a PNG/JPEG image, in reading order. The helper runs as a subprocess, so Vision's
    memory goes back to the OS when it exits. Raises on a decode error, a timeout or a missing swiftc."""
    if ENGINE == "tesseract":
        return _tesseract(image, timeout)
    out = subprocess.run([_helper()], input=image, capture_output=True, timeout=max(1, timeout), check=False)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.decode("utf-8", "replace").strip()[:200] or f"vision helper exit {out.returncode}")
    lines = [json.loads(line) for line in out.stdout.decode("utf-8", "replace").splitlines() if line]
    return _reading_order(lines)


def _page_image(page) -> bytes:
    return page.get_pixmap(dpi=DPI).tobytes("png")


def _page_text(page) -> str:
    """OCR one rendered page. Here a structure/quality tier (OCRia-nano, Granite Docling) would
    take _page_image(page) and return its text instead."""
    return _recognise(_page_image(page), MAX_SECONDS)


def _usable(text: str) -> int:
    """Characters that are real text: no whitespace, control characters or a broken font's private-use glyphs,
    and 0 when under 30% of what is left is letters (symbol soup)."""
    chars = _JUNK.sub("", text)
    return len(chars) if sum(c.isalpha() for c in chars) >= 0.3 * len(chars) else 0


def _is_scanned(text: str, page) -> bool:
    """A page to OCR: (a) an image covers most of it and less than MIN_TEXT_CHARS of usable text lies over
    that image (a digital header or page number beside a scan does not count; a scan that already carries
    an OCR text layer does, and keeps it), or (b) it has no usable text but hundreds of vector paths: text
    converted to outlines."""
    rects = [r for image in page.get_images(full=True) for r in page.get_image_rects(image[0])]
    area = page.rect.width * page.rect.height
    if sum(r.width * r.height for r in rects) >= MIN_IMAGE_COVERAGE * area:
        over = " ".join(w[4] for w in page.get_text("words") if any(r.intersects(w[:4]) for r in rects))
        return _usable(over) < MIN_TEXT_CHARS
    if _usable(text) >= MIN_TEXT_CHARS:
        return False
    try:  # only reached for near-empty pages, so the path count stays cheap overall
        return len(page.get_drawings()) >= MIN_VECTOR_PATHS
    except Exception:  # noqa: BLE001 - a malformed content stream: treat as no outlined text
        return False


def _cached(key: str) -> dict[int, str]:
    try:
        return {int(page): text for page, text in json.loads((_CACHE / f"{key}.json").read_text())["pages"].items()}
    except (OSError, ValueError, KeyError):
        return {}


def _store(key: str, pages: dict[int, str]) -> None:
    merged = {**_cached(key), **pages}
    store.save_json(_CACHE / f"{key}.json", {"pages": {str(page): text for page, text in merged.items()}})


def _key(body: bytes) -> str:
    """Cache key: the document's sha256 plus the helper's hash, so a changed recogniser re-OCRs."""
    return hashlib.sha256(body).hexdigest()[:32] + "-" + _BIN.name[-8:]


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def pdf_text(body: bytes) -> str:
    """A PDF as text: every page's text layer, each scanned page replaced by its OCR text (labelled
    "[page N: OCR]") and a footer saying how many pages were OCRed or left for budget. With
    OCR_ENGINE=none, scanned pages keep their near-empty text layer and the footer says so."""
    import pymupdf  # imported on first use: it costs 30 MB of memory the idle server doesn't need

    key = _key(body)
    with pymupdf.open(stream=body, filetype="pdf") as doc:
        layers = [page.get_text() for page in doc]
        scanned = {i for i, page in enumerate(doc) if _is_scanned(layers[i], page)}
        started, done, failure = time.monotonic(), _cached(key), ""
        for i in sorted(scanned):
            if i in done or ENGINE == "none" or len(done) >= MAX_PAGES or time.monotonic() - started >= MAX_SECONDS:
                continue
            try:
                done[i] = _recognise(_page_image(doc[i]), MAX_SECONDS - (time.monotonic() - started))
            except Exception as e:  # noqa: BLE001 - no swiftc, a decode error, a timeout: the page stays unread
                failure = str(e)[:120] or type(e).__name__
                break
    # OCR reads the rendered page, digital text included; keep the text layer when OCR found less
    parts = [f"[page {i + 1}: OCR]\n{done[i]}" if i in done and _usable(done[i]) >= _usable(layers[i]) else layers[i]
             for i in range(len(layers))]
    if ENGINE == "none":
        why = "OCR_ENGINE=none" if os.environ.get("OCR_ENGINE") else "no OCR engine: install tesseract"
        footer = f"[OCR: off ({why}); {_count(len(scanned), 'scanned page')} left unread]" if scanned else ""
    elif scanned:
        note = f"{_count(len(done), 'page')} via {ENGINE_NAME}"
        if len(scanned) > len(done):
            note += f", {_count(len(scanned) - len(done), 'scanned page')} skipped (budget)"
        if failure:
            note += f"; OCR failed: {failure}"
        footer = f"[OCR: {note}]"
    else:
        footer = ""
    if done:
        _store(key, done)
    text = "\n\n".join(parts).strip()
    return f"{text}\n\n{footer}" if footer else text


def image_text(body: bytes) -> str:
    """A PNG/JPEG image as labelled OCR text ("[OCR: image via Apple Vision]" first, or Tesseract on Linux). Empty when there
    is no text or OCR is off; raises when the image cannot be decoded."""
    if ENGINE == "none":
        return ""
    key = _key(body)
    text = _cached(key).get(0)
    if text is None:
        text = _recognise(body, MAX_SECONDS)
        _store(key, {0: text})
    return f"[OCR: image via {ENGINE_NAME}]\n{text}" if text else ""
