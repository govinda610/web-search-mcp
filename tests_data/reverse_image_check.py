"""Offline checks of reverse_image.py on drawn pictures and made-up pages in each site's own shape."""
import base64
import html
import io
import json

from PIL import Image, ImageDraw

import reverse_image as ri


def drawing(colour="crimson", flip=False, size=(800, 600), kind="JPEG", **save) -> bytes:
    picture = Image.new("RGB", (800, 600), "ivory")
    pen = ImageDraw.Draw(picture)
    pen.rectangle((60, 300, 330, 560), fill=colour)
    pen.ellipse((420, 40, 700, 320), fill="navy")
    pen.polygon([(350, 580), (560, 360), (770, 580)], fill="darkgreen")
    if flip:
        picture = picture.rotate(90).resize((800, 600))
    out = io.BytesIO()
    picture.resize(size).save(out, kind, **save)
    return out.getvalue()


def uri(data: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(data).decode()


def lens_page(*rows: tuple) -> str:
    """Rows (page url, title, image url, width, height), as the page's script carries them."""
    return "<script>var d={" + ",".join(
        f'"k{n}":[0,"id{n}",["https://encrypted-tbn0.gstatic.com/images?q\\u003dtbn:{n}",174,290],["{img}",{h},{w}],null,0,'
        f'{{"22":0,"2003":[null,"id{n}","{url}","{title}",null,"{url.split("/")[2]}"]}}]' for n, (url, title, img, w, h) in enumerate(rows)) + "}</script>"


def yandex_page(sites: list[dict], tags: list[str]) -> str:
    state = {"initialState": {"cbirSites": {"sites": sites}, "cbirTags": {"tags": [{"text": t} for t in tags]}}, "pad": "x" * 200}
    return f'<div data-state="{html.escape(json.dumps(state))}"></div>'


def yandex_site(url: str, title: str, thumb: str) -> dict:
    return {"title": title, "url": url, "domain": url.split("/")[2], "thumb": {"url": f"//{thumb}&n=13&w=296&h=180"},
            "originalImage": {"url": "https://img.example/o.jpg", "width": 640, "height": 480}}


def check_picture() -> None:
    exif = Image.Exif()
    exif[0x0112], exif[0x010F] = 6, "SecretPhone"  # rotated a quarter turn; the maker's name
    sent = ri.prepare(drawing(size=(3000, 2250), exif=exif))
    with Image.open(io.BytesIO(sent)) as picture:
        assert picture.size == (900, 1200) and not picture.getexif() and b"SecretPhone" not in sent, picture.size
    clear = io.BytesIO()
    Image.new("RGBA", (100, 100), (0, 0, 0, 0)).save(clear, "PNG")
    with Image.open(io.BytesIO(ri.prepare(clear.getvalue()))) as picture:
        assert min(picture.getpixel((50, 50))) > 250, "transparent parts are sent white"
    for bad in (b"not a picture", drawing(size=(10, 10))):
        try:
            ri.prepare(bad)
        except ri.ReverseImageError:
            continue
        raise AssertionError("a bad picture was accepted")


def check_likeness() -> None:
    mine = ri.signature(drawing())

    def row(data: bytes) -> dict:
        return dict(zip(("structure", "colour"), ri.alike(mine, ri.signature(data))))
    assert ri.is_same(row(drawing(size=(200, 150), quality=30))), "a small, badly compressed copy is the same picture"
    assert ri.is_same(row(drawing(kind="PNG"))) and not ri.is_same(row(drawing(flip=True)))


def check_pages() -> None:
    rows = ri.lens_similar(lens_page(("https://blog.example/a", "Red \\u0026 blue shapes", "https://blog.example/a.jpg", 800, 600),
                                     ("https://blog.example/a", "again", "https://blog.example/b.jpg", 1, 1)))
    assert [(r["title"], r["width"], r["height"], r["img"]) for r in rows] == [("Red & blue shapes", 800, 600, "https://blog.example/a.jpg")], rows
    links = [{"href": "https://www.google.com/goto?url=1", "lines": ["Red & blue shapes", "21 Feb 2026", "800x600", "Blog"], "thumb": uri(drawing())},
             {"href": "https://www.google.com/goto?url=2", "lines": ["Elsewhere", "1,280x2,132", "Shop"], "thumb": uri(drawing())},
             {"href": "https://www.google.com/goto?url=3", "lines": ["About"], "thumb": ""}]  # the footer
    exact = ri.lens_exact(links)
    assert [(r["title"], r["width"]) for r in exact] == [("Red & blue shapes", 800), ("Elsewhere", 1280)], exact
    assert [r["title"] for r in ri.lens_known(exact, rows)] == ["Elsewhere"] and rows[0]["exact"] and rows[0]["date"] == "21 Feb 2026"
    assert ri.lens_label("x\nAI Overview\nThis is a drawing of three shapes.\nBlog") == "This is a drawing of three shapes."
    assert ri.lens_label("Visual matches\nBlog") == ""
    link = {"backlink": "https://old.example/p", "url": "https://old.example/i.jpg", "crawl_date": "2009-05-01", "image_name": "i.jpg"}
    later = {**link, "backlink": "https://new.example/p", "crawl_date": "2020-01-01"}
    answer = {"matches": [{"tags": ["stock"], "promoted": True, "backlinks": [link]}, {"tags": [], "backlinks": [later, link], "width": 9, "height": 8}]}
    assert [(r["url"], r["date"]) for r in ri.tineye_rows(answer)] == [("https://old.example/p", "2009-05-01")]
    found = ri.yandex_rows(yandex_page([yandex_site("https://a.example/1", "Shapes", "t.example/i?id=7")], ["three shapes"]))
    assert found["tags"] == ["three shapes"] and found["rows"][0]["thumb"] == "https://t.example/i?id=7&n=13", found
    try:
        ri.yandex_rows("<title>captcha</title>")
    except ri.ReverseImageError as e:
        assert "bot check" in str(e)
    else:
        raise AssertionError("a bot check passed for an answer")


async def check_search() -> None:
    copy, other = uri(drawing(size=(400, 300))), uri(drawing("gold", flip=True))
    asked = []

    def site(name: str, answer):
        async def ask(picture: bytes):
            asked.append(name)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return ask

    def row(url: str, title: str, thumb: str, **more) -> dict:
        return {"title": title, "url": url, "img": "", "thumb": thumb, "width": 400, "height": 300, **more}
    lens = {"label": "Three painted shapes on ivory.", "copies": 12, "rows": [
        *(row(f"https://shop{n}.example/p", f"Painted shapes print {n}", other) for n in range(4)),
        *(row(f"https://pin.example/{n}", "Painted shapes", other) for n in range(4))]}
    yandex = {"tags": ["painted shapes"], "rows": [row("https://www.copy.example/x?utm_source=y", "Unnamed upload", copy),
                                                  row("https://junk.example/game", "Racing game cheats", other)]}
    tineye = {"copies": 3, "rows": [row("https://copy.example/x", "copy.jpg", copy, exact=True, date="2011-01-01")],
              "oldest": row("https://first.example/", "f", copy, date="2010-02-03"), "largest": None}
    real, ri._ASK = ri._ASK, {"google_lens": site("google_lens", lens), "tineye": site("tineye", tineye), "yandex": site("yandex", yandex)}
    get, ri.fetch.get_checked = ri.fetch.get_checked, None  # nothing here may reach the network
    try:
        text = await ri.search(uri(drawing()), 6)
        assert asked == ["google_lens", "tineye"], f"the user's own file went to {asked}"
        text = await ri.search(uri(drawing()), 6, sources=["google_lens", "tineye", "yandex"])
        same, similar = text.split("== Similar pictures")
        assert "1 of 1 found" in same and "alike" in same and "tineye, yandex" in same, same
        assert "2010-02-03 at https://first.example/" in same and "Three painted shapes" in same and "12 pages" in same, same
        assert "Racing game" not in similar, "a page alike in neither looks nor subject stays out"
        assert similar.count("https://pin.example/") == 2, "one site may not fill the list"
        assert "Similar pictures" not in await ri.search(uri(drawing()), 6, match="exact")
        ri._ASK["tineye"] = site("tineye", ri.ReverseImageError("bot check"))
        assert "tineye failed: bot check" in await ri.search(uri(drawing()))
        ri._ASK["google_lens"] = site("google_lens", TimeoutError())
        try:
            await ri.search(uri(drawing()))
        except ri.ReverseImageError as e:
            assert "too slow" in str(e) and "bot check" in str(e), e
        else:
            raise AssertionError("no site answered, yet no error")
    finally:
        ri._ASK, ri.fetch.get_checked = real, get


async def reverse_image_tests() -> None:
    check_picture()
    check_likeness()
    check_pages()
    await check_search()
