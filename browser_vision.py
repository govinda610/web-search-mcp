"""CDP screenshots, PDF printing, and device emulation for the browser action tab.

All captures use CDP directly so mobile emulation survives full-page captures.
Coordinates are CSS pixels in the main frame unless an element session says otherwise.
"""
import asyncio
import base64
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

MOBILE_UA = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
             "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1")
COLOURS = ((220, 20, 60), (0, 90, 210), (0, 130, 70), (130, 0, 160), (210, 100, 0))


async def viewport(cdp) -> dict:
    """Return the visible viewport and full document dimensions in CSS pixels."""
    metrics = await cdp.send("Page.getLayoutMetrics")
    visible = metrics["cssVisualViewport"]
    content = metrics["cssContentSize"]
    return {"x": visible["pageX"], "y": visible["pageY"],
            "width": visible["clientWidth"], "height": visible["clientHeight"],
            "page_height": content["height"], "page_width": content["width"]}


async def _capture(cdp, path: Path, box: tuple, scale: float = 1.0) -> Path:
    """Capture an explicit CSS-pixel rectangle without changing device emulation."""
    x, y, width, height = box
    dpr_result = await cdp.send("Runtime.evaluate", {
        "expression": "window.devicePixelRatio || 1", "returnByValue": True})
    dpr = dpr_result["result"].get("value") or 1
    view = await viewport(cdp)
    # captureBeyondViewport makes Chrome lay out the whole page (96 s on a long article): only when the clip needs it
    beyond = (x < view["x"] - 1 or y < view["y"] - 1 or x + width > view["x"] + view["width"] + 1
              or y + height > view["y"] + view["height"] + 1)
    result = await cdp.send("Page.captureScreenshot", {
        "format": "png", "captureBeyondViewport": beyond,
        "clip": {"x": x, "y": y, "width": width, "height": height, "scale": scale / dpr}})
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = base64.b64decode(result["data"])
    if dpr != 1:  # captureScreenshot ignores clip.scale below devicePixelRatio and returns dpr-sized pixels
        from io import BytesIO
        with Image.open(BytesIO(raw)) as im:
            out = im.resize((round(width * scale) or im.width, round(height * scale) or im.height),
                        Image.LANCZOS)
            out.save(path)
            return path
    path.write_bytes(raw)
    return path


async def screenshot(cdp, path: Path, full: bool = False) -> Path:
    """Save the viewport or whole page at one image pixel per CSS pixel."""
    view = await viewport(cdp)
    box = ((0, 0, view["page_width"], view["page_height"]) if full else
           (view["x"], view["y"], view["width"], view["height"]))
    return await _capture(cdp, path, box)


def _box(quads: list) -> tuple | None:
    """Turn the first content quad into a bounding rectangle."""
    if not quads or len(quads[0]) != 8:
        return None
    quad = quads[0]
    xs, ys = quad[0::2], quad[1::2]
    left, top, right, bottom = min(xs), min(ys), max(xs), max(ys)
    return left, top, right - left, bottom - top


async def _frame_offset(cdp, sess) -> tuple | None:
    """Locate an out-of-process iframe in its parent, or decline its elements."""
    try:
        tree = await sess.send("Page.getFrameTree")
        frame_id = tree["frameTree"]["frame"]["id"]
        owner = await cdp.send("DOM.getFrameOwner", {"frameId": frame_id})
        quads = await cdp.send("DOM.getContentQuads", {"backendNodeId": owner["backendNodeId"]})
        box = _box(quads.get("quads", []))
        return (box[0], box[1]) if box else None
    except Exception:  # noqa: BLE001 - a cross-process frame can disappear at any time
        return None


async def _element_box(cdp, sess, element: dict, offsets: dict | None = None) -> tuple | None:
    """Get an element rectangle in main-frame coordinates (offsets: each out-of-process frame's position, by session)."""
    try:
        result = await sess.send("DOM.getContentQuads", {"backendNodeId": element["bid"]})
    except Exception:  # noqa: BLE001 - skip nodes detached since the accessibility snapshot
        return None
    box = _box(result.get("quads", []))
    if not box:
        return None
    if sess is cdp:
        return box
    offset = offsets[id(sess)] if offsets is not None and id(sess) in offsets else await _frame_offset(cdp, sess)
    if offset is None:
        return None
    return box[0] + offset[0], box[1] + offset[1], box[2], box[3]


def _overlaps(a: tuple, b: tuple) -> bool:
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def _label_place(x: int, y: int, width: int, height: int, image: Image.Image,
                 occupied: list) -> tuple:
    """Nudge a label away from earlier labels while keeping it on the image."""
    x = max(0, min(x, image.width - width))
    y = max(0, min(y, image.height - height))
    for _ in range(150):
        rect = (x, y, x + width, y + height)
        if not any(_overlaps(rect, old) for old in occupied):
            return x, y
        y += 2
        if y + height > image.height:
            y = 0
            x = max(0, min(x + 8, image.width - width))
    return x, y


async def annotated(cdp, elements: list[dict], sessions: dict, path: Path) -> tuple[Path, list[str]]:
    """Label visible elements in reading order and return their snapshot legend."""
    view = await viewport(cdp)
    visible = []
    wanted = [e for e in elements if e.get("ref")]
    # one round trip per element, sent together: thousands of links take under a second instead of minutes
    frames = {id(s): s for s in sessions.values() if s is not cdp}
    offsets = dict(zip(frames, await asyncio.gather(*[_frame_offset(cdp, s) for s in frames.values()]), strict=True))
    boxes = await asyncio.gather(*[_element_box(cdp, sessions.get(e.get("fidx", 0), cdp), e, offsets) for e in wanted])
    for element, box in zip(wanted, boxes, strict=True):
        if not box or box[2] < 4 or box[3] < 4:
            continue
        x, y, width, height = box
        if x + width <= 0 or y + height <= 0 or x >= view["width"] or y >= view["height"]:  # boxes are viewport-relative
            continue
        visible.append((y, x, element, box))
    visible.sort(key=lambda item: (item[0], item[1]))
    visible = visible[:150]
    await screenshot(cdp, path)
    image = Image.open(path).convert("RGB")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default()
    occupied, legend = [], []
    for index, (_, _, element, box) in enumerate(visible):
        colour = COLOURS[index % len(COLOURS)]
        x, y, width, height = box
        left = max(0, min(image.width - 1, round(x)))
        top = max(0, min(image.height - 1, round(y)))
        right = max(0, min(image.width - 1, round(x + width)))
        bottom = max(0, min(image.height - 1, round(y + height)))
        draw.rectangle((left, top, right, bottom), outline=colour, width=2)
        text = str(element["ref"])
        text_box = draw.textbbox((0, 0), text, font=font)
        label_width = text_box[2] - text_box[0] + 6
        label_height = text_box[3] - text_box[1] + 4
        label_x, label_y = _label_place(left, top - label_height - 1,
                                        label_width, label_height, image, occupied)
        occupied.append((label_x, label_y, label_x + label_width, label_y + label_height))
        draw.rectangle(occupied[-1], fill=colour)
        draw.text((label_x + 3, label_y + 2 - text_box[1]), text, fill="white", font=font)
        legend.append(element.get("line") or f'[{text}] {element["role"]} "{element["name"]}"')
    image.save(path)
    return path, legend


async def element_shot(cdp, sess, object_id: str, path: Path, pad: int = 8) -> Path:
    """Center an element and capture its box plus padding on its owning session."""
    await sess.send("Runtime.callFunctionOn", {
        "objectId": object_id, "awaitPromise": True,
        "functionDeclaration": "function() { this.scrollIntoView({block: 'center', inline: 'center'}); }"})
    result = await sess.send("DOM.getContentQuads", {"objectId": object_id})
    box = _box(result.get("quads", []))
    if not box:
        raise ValueError("The element has no visible box; take a viewport screenshot instead.")
    x, y, width, height = box  # viewport-relative; the capture clip is in page coordinates
    view = await viewport(sess)
    pad = max(0, pad)
    return await _capture(sess, path, (view["x"] + x - pad, view["y"] + y - pad, width + 2 * pad, height + 2 * pad))


async def zoom(cdp, x: float, y: float, w: float, h: float, path: Path, scale: float = 2.0) -> Path:
    """Magnify a region of the visible viewport (CSS px) for small text, up to four times."""
    if scale <= 0:
        raise ValueError("scale must be positive")
    view = await viewport(cdp)
    return await _capture(cdp, path, (view["x"] + x, view["y"] + y, w, h), min(scale, 4.0))


async def pdf(cdp, path: Path, landscape: bool = False) -> Path:
    """Print the current page to PDF with backgrounds intact."""
    result = await cdp.send("Page.printToPDF", {"printBackground": True, "landscape": landscape})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(base64.b64decode(result["data"]))
    return path


async def _desktop_overrides(cdp) -> None:
    """Remove mobile-only touch and UA overrides."""
    await cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": False})
    await cdp.send("Emulation.setUserAgentOverride", {"userAgent": ""})


async def device(cdp, mode: str) -> str:
    """Emulate an iPhone, restore the desktop, or set a desktop viewport size."""
    if mode == "mobile":
        await cdp.send("Emulation.setDeviceMetricsOverride", {
            "width": 390, "height": 844, "deviceScaleFactor": 3, "mobile": True})
        await cdp.send("Emulation.setTouchEmulationEnabled", {"enabled": True, "maxTouchPoints": 5})
        await cdp.send("Emulation.setUserAgentOverride", {"userAgent": MOBILE_UA})
        return "mobile view 390x844 (iPhone user agent); reload for sites that pick layout on load"
    if mode == "desktop":
        await cdp.send("Emulation.clearDeviceMetricsOverride")
        await _desktop_overrides(cdp)
        return "desktop view restored; reload for sites that pick layout on load"
    match = re.fullmatch(r"([1-9]\d*)x([1-9]\d*)", mode)
    if not match:
        raise ValueError("allowed values: mobile, desktop, or WIDTHxHEIGHT (for example 1280x800)")
    width, height = map(int, match.groups())
    await cdp.send("Emulation.setDeviceMetricsOverride", {
        "width": width, "height": height, "deviceScaleFactor": 1, "mobile": False})
    await _desktop_overrides(cdp)
    return f"desktop view {width}x{height}; reload for sites that pick layout on load"
