"""Offline checks of torrent_sites.py, subtitles.py, direct.py, torrent.py and download.py. Every page here is made up."""
import base64
import http.server
import io
import os
import re
import tempfile
import threading
import zipfile
from pathlib import Path
from types import SimpleNamespace

import direct
import download
import media
import media_rank
import server
import subtitles as subs
import torrent
import torrent_sites as ts

H1, H2 = "a" * 40, "b" * 40


def _bencode(x) -> bytes:
    if isinstance(x, int):
        return b"i%de" % x
    if isinstance(x, str):
        x = x.encode()
    if isinstance(x, bytes):
        return b"%d:%s" % (len(x), x)
    if isinstance(x, list):
        return b"l" + b"".join(map(_bencode, x)) + b"e"
    return b"d" + b"".join(_bencode(k) + _bencode(v) for k, v in sorted(x.items())) + b"e"


def _torrent(folder: Path, private: int = 0) -> Path:
    path = folder / "x.torrent"
    path.write_bytes(_bencode({"info": {"name": "Show", "piece length": 16384, "pieces": b"\x00" * 20, "private": private, "files": [
        {"length": 5, "path": ["s01e01.mkv"]}, {"length": 9, "path": [".____padding_file", "0"]},
        {"length": 7, "path": ["subs", "s01e02.srt"]}]}}))
    return path


async def _raises(coro_or_fn, words: str) -> None:
    try:
        result = coro_or_fn()
        if hasattr(result, "__await__"):
            await result
    except Exception as e:  # noqa: BLE001
        assert words in str(e), f"wrong error: {e}"
        return
    raise AssertionError(f"no error with {words!r}")


def rows():
    """a results table gives name, tidy size, peers and a clean magnet"""
    page = f"""<tr class="gai"><td>01 Jan</td><td><a href="magnet:?xt=urn:btih:{H1}&dn=x&tr=udp://t">M</a>
      <a href="/torrent/1/some-film">Some Film (2020) 1080p</a></td><td>1.40&nbsp;GB</td>
      <td><span class="green">12</span> <span class="red">3</span></td></tr>"""
    r = ts._russian_rows(page.replace("&nbsp;", "\xa0"), "rutor", "https://site.example")[0]
    assert (r["title"], r["size"], r["seeders"], r["leechers"], r["year"]) == ("Some Film (2020) 1080p", "1.40 GB", 12, 3, "2020"), r
    assert r["hash"] == H1 and "tr=" not in r["magnet"], r["magnet"]


def magnets_on_pages():
    """the one torrent of a page is found as a link, packed or as a .torrent; several are refused with their magnets"""
    at = "https://site.example/t/1"
    packed = base64.b64encode(f"magnet:?xt=urn:btih:{H1}&dn=x".encode()).decode()
    assert direct.torrent_on(f'<a href="magnet:?xt=urn:btih:{H1}&amp;dn=x">', at) == f"magnet:?xt=urn:btih:{H1}&dn=x"
    assert direct.torrent_on(f'<button data-link="{packed}">', at).startswith(f"magnet:?xt=urn:btih:{H1}")
    assert direct.torrent_on('<a href="/files/a.torrent">x</a>', at) == "https://site.example/files/a.torrent"
    assert direct.torrent_on("<p>nothing</p>", at) == ""
    try:
        direct.torrent_on(f"magnet:?xt=urn:btih:{H1} magnet:?xt=urn:btih:{H2}", at)
    except RuntimeError as e:
        assert H1 in str(e) and H2 in str(e)
    else:
        raise AssertionError("guessed one of two torrents")


async def minors():
    """sexual content with minors is refused in every category and dropped from results; ordinary titles pass"""
    for category in ("all", "torrents", "adult"):
        await _raises(lambda c=category: media.search("preteen sex", c), "refused")
    assert not media_rank.about_minors("The Virgin Suicides 1999") and not media_rank.about_minors("Lolita 1962 1080p")
    kept = media.finish([], [{"source": "u3c3", "title": "preteen sex", "magnet": "magnet:?", "url": "u", "seeders": 1}], "x", "adult")[1]
    assert not kept, kept


async def fallback():
    """regional sites are asked only when a category finds nothing; adult sites are never part of "all"; two subtitles of one page both stay;
    a torrent without a magnet is graded like the others"""
    asked = []

    def source(name, found):
        async def fn(query, limit, category=""):
            asked.append(name)
            return found
        fn.__name__ = name
        return fn
    hit = [{"source": "x", "title": "Some Film", "url": "https://x.example", "magnet": f"magnet:?xt=urn:btih:{H1}", "hash": H1, "seeders": 4, "size": ""}]
    old = media.SOURCES["software"], media.MORE_SOURCES["software"]
    try:
        for first, expected in ((hit, ["t_first"]), ([], ["t_first", "t_more"])):
            asked.clear()
            media._cache.clear()
            media.SOURCES["software"], media.MORE_SOURCES["software"] = [source("t_first", first)], [source("t_more", hit)]
            _, found, _ = await media.search("some film", "software")
            assert asked == expected and len(found) == 1, (asked, found)
    finally:
        media.SOURCES["software"], media.MORE_SOURCES["software"] = old
        media._cache.clear()
    assert not {f.__name__ for f in media.SOURCES["all"]} & {f.__name__ for f in ts.ADULT}
    page_only = {"source": "rutor", "title": "Some Film 2026 1080p HDTS", "url": "u", "download": "https://x.example/t", "seeders": 900, "leechers": 1}
    found = media.finish([], media._merge([(False, [dict(page_only), dict(hit[0], title="Some Film 2026 1080p WEB-DL")])], None)[1], "some film", "movies")[1]
    assert found[0]["hash"] == H1 and found[1]["is_cam"], found  # a torrent known by its page is graded too, below a ready magnet
    one_page = [{"source": "s", "title": "t", "url": "https://s.example/show", "download": f"sub:s/{n}"} for n in (1, 2)]
    assert len(media._merge([(False, one_page)], None)[1]) == 2


def subtitle_queries():
    """a query, a release name and a video's file name are read as title, year, season and episode"""
    for query, want in {"breaking bad s05e14": ("breaking bad", 0, 5, 14), "the matrix 1999 subtitles": ("the matrix", 1999, 0, 0),
                        "Some.Show.2x03.720p.HDTV.x264-GRP.mkv": ("Some Show", 0, 2, 3), "1917": ("1917", 0, 0, 0)}.items():
        a = subs.asked(query)
        assert (a.title, a.year, a.season, a.episode) == want, (query, a)
    assert subs.language_code("French") == "fr" and subs.language_code("pob") == "pt-br" and subs.language_code("xx") == ""


async def subtitle_site():
    """a subtitle site: other languages left out, best release first, and a target that saves the asked episode as UTF-8"""
    items = "".join(f"""<item><title>Some Show Some Show S01E02 - {lang} (1 CD, srt)</title>
      <link>https://www.opensubtitles.org/en/subtitles/{n}/x</link><description>Released as: {name};</description></item>"""
                    for n, lang, name in ((1, "French", "Some.Show.S01E02.DVDRip-ZZZ"), (2, "French", "Some.Show.S01E02.720p.WEB-DL-GRP"),
                                          (3, "German", "Some.Show.S01E02.WEB-DL-GRP")))
    line = "1\n00:00:01,000 --> 00:00:02,000\nDéjà vu\n"
    box = io.BytesIO()
    with zipfile.ZipFile(box, "w") as z:
        z.writestr("Some.Show.S01E01.srt", "1\n00:00:01,000 --> 00:00:02,000\nwrong\n")
        z.writestr("Some.Show.S01E02.srt", line.encode("cp1252"))

    async def fake(url, *a, **k):
        return SimpleNamespace(content=box.getvalue(), text="") if "/download/" in url else SimpleNamespace(text=items, content=b"")
    old, subs.http = subs.http, fake
    token = subs.LANGUAGE.set("fr")
    try:
        found = await subs.opensubtitles("Some.Show.S01E02.1080p.WEB-DL-GRP.mkv", 5)
        assert [r["url"].split("/")[-2] for r in found] == ["2", "1"], found
        with tempfile.TemporaryDirectory() as d:
            said = await subs.download(found[0]["download"], lambda path: Path(path or d))
            saved = next(Path(d).iterdir())
            assert saved.name == "Some.Show.S01E02.1080p.WEB-DL-GRP.fr.srt" and saved.read_text(encoding="utf-8") == line, (said, saved)
        await _raises(lambda: subs.download("sub:opensubtitles/2#lang=fr&ep=S01E09", lambda path: Path()), "none named as S01E09")
        await _raises(lambda: subs.download("sub:subf2m/.evil.example/x", lambda path: Path()), "not a subtitle target")
    finally:
        subs.http = old
        subs.LANGUAGE.reset(token)


async def subtitle_text():
    """old encodings are read, and a web page sent instead of a subtitle is refused"""
    assert "привет" in subs.as_text("1\n00:00:01,000 --> 00:00:02,000\nпривет".encode("cp1251"), "ru")
    assert "ü" in subs.as_text("1\n00:00:01,000 --> 00:00:02,000\nü".encode("utf-16"), "de")
    await _raises(lambda: subs.as_text(b"<html>captcha</html>", "en"), "not a subtitle file")


async def share_links():
    """Drive, Docs, OneDrive, SharePoint, MediaFire and Dropbox links become the file's own address"""
    ident = "1AbCdEfGhIjKlMnOpQrStUvWx"
    for url, want in {
        f"https://drive.google.com/file/d/{ident}/view?usp=sharing": f"https://drive.usercontent.google.com/download?id={ident}&export=download",
        f"https://drive.google.com/open?id={ident}": f"https://drive.usercontent.google.com/download?id={ident}&export=download",
        f"https://docs.google.com/spreadsheets/d/{ident}/edit#gid=0": f"https://docs.google.com/spreadsheets/d/{ident}/export?format=xlsx",
        f"https://docs.google.com/presentation/d/{ident}/edit": f"https://docs.google.com/presentation/d/{ident}/export/pptx",
        "https://1drv.ms/b/s!abc": "https://1drv.ms/b/s!abc?download=1",
        "https://www.dropbox.com/s/abc/x.pdf?dl=0": "https://www.dropbox.com/s/abc/x.pdf?dl=1"}.items():
        assert direct.share_link(url)[1] == want, direct.share_link(url)
    assert direct.share_link("https://example.com/drive.google.com/file/d/x") is None
    await _raises(lambda: direct.share_link(f"https://drive.google.com/drive/folders/{ident}"), "folder")
    form = ('<form id="download-form" action="https://drive.usercontent.google.com/download" method="get">'
            '<input type="hidden" name="id" value="x"><input type="hidden" name="confirm" value="t"></form>')
    assert direct._behind("google", form, "").endswith("/download?id=x&confirm=t")
    hidden = base64.b64encode(b"https://download1.mediafire.example/x.zip").decode()
    assert direct._behind("mediafire", f'<a id="downloadButton" data-scrambled-url="{hidden}">', "").endswith("/x.zip")
    await _raises(lambda: direct._behind("google", "<p>Sign in</p>", ""), "private")


def file_names():
    """a file is named by its server or its address, never outside the folder"""
    for headers, url, want in (({"content-disposition": 'attachment; filename="../../a b.pdf"'}, "https://x.example/1", "_.._a b.pdf"),
                               ({"content-disposition": "attachment; filename*=UTF-8''Caf%C3%A9.zip"}, "https://x.example/1", "Café.zip"),
                               ({}, "https://x.example/dir/My%20File.zip?x=1", "My File.zip"),
                               ({"content-type": "application/pdf"}, "https://x.example/get", "get.pdf"),
                               ({}, "https://x.example/%2e%2e%2f", "_")):
        name = direct.file_name(headers, url)
        assert "/" not in name and not name.startswith(".") and (name == want or want == "_"), (name, want)


async def torrent_files():
    """a .torrent says what is inside; files are chosen by number or words; padding is hidden; broken ones are refused"""
    with tempfile.TemporaryDirectory() as d:
        path = _torrent(Path(d), private=1)
        inside, private = torrent.contents(path)
        assert [n for n, _ in inside] == ["s01e01.mkv", ".____padding_file/0", "subs/s01e02.srt"] and private
        assert torrent.pick(inside, "1,3") == [1, 3] and torrent.pick(inside, "1-3") == [1, 2, 3] and torrent.pick(inside, "E02 srt") == [3]
        await _raises(lambda: torrent.pick(inside, "s09"), "no file")
        listed = await torrent.download(str(path), d, files="list")
        assert "3. subs/s01e02.srt" in listed and "padding" not in listed and "Nothing was downloaded" in listed, listed
        path.write_bytes(b"<html>")
        await _raises(lambda: torrent.contents(path), "not a torrent")


async def chosen_files_stay():
    """choosing more files of a torrent leaves the ones saved before, and no work folder"""
    with tempfile.TemporaryDirectory() as d:
        path, out = _torrent(Path(d)), Path(d, "out")

        async def fake(source, dest, on_progress, seed, timeout, chosen, private):  # as aria2c does: neighbours get written too
            for name in ("s01e01.mkv", "subs/s01e02.srt"):
                (dest / "Show" / name).parent.mkdir(parents=True, exist_ok=True)
                (dest / "Show" / name).write_text("x" * len(chosen))
            return ""
        old, torrent._run = torrent._run, fake
        try:
            await torrent.download(str(path), str(out), files="1")
            said = await torrent.download(str(path), str(out), files=".srt")
        finally:
            torrent._run = old
        assert sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()) == ["Show/s01e01.mkv", "Show/subs/s01e02.srt"], said
        assert [p.name for p in out.iterdir()] == ["Show"], list(out.iterdir())


async def plain_files():
    """a big file comes in parts and whole, an interrupted one goes on, a page isn't saved, private addresses are refused"""
    data = os.urandom(3_000_000)
    ranges, short = [], [True]

    class Site(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the handler's name
            if self.path == "/moved":
                self.send_response(302)
                self.send_header("Location", "/big.bin")
                self.end_headers()
                return
            if self.path == "/page":
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"<p>hello</p>")
                return
            asked = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
            start, end = (int(asked.group(1)), int(asked.group(2) or len(data) - 1)) if asked else (0, len(data) - 1)
            ranges.append((start, end))
            self.send_response(206 if asked else 200)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            body = data[start:end + 1]
            if start and short[0]:  # one connection breaks off halfway
                short[0] = False
                body = body[:len(body) // 2]
            try:
                self.wfile.write(body)
            except OSError:
                pass  # the first part's connection is closed once it has its bytes

        def log_message(self, *a):
            pass
    site = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=site.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{site.server_port}"
    was, split = os.environ.get("FETCH_ALLOW_PRIVATE"), direct.SPLIT_FROM
    try:
        os.environ.pop("FETCH_ALLOW_PRIVATE", None)
        await _raises(lambda: direct.save(base + "/big.bin", Path(tempfile.gettempdir())), "private address")
        os.environ["FETCH_ALLOW_PRIVATE"], direct.SPLIT_FROM = "1", 1_000_000
        with tempfile.TemporaryDirectory() as d:
            kind, path = await direct.save(base + "/moved", Path(d))
            assert kind == "file" and path.name == "big.bin" and path.read_bytes() == data, (kind, path)
            assert len({start for start, _ in ranges}) > direct.PARTS, f"not resumed: {ranges}"
            assert [p.name for p in Path(d).iterdir()] == ["big.bin"]
            kind, page = await direct.save(base + "/page", Path(d))
            assert kind == "page" and "hello" in page and len(list(Path(d).iterdir())) == 1
    finally:
        site.shutdown()
        direct.SPLIT_FROM = split
        os.environ.pop("FETCH_ALLOW_PRIVATE", None)
        if was is not None:
            os.environ["FETCH_ALLOW_PRIVATE"] = was


async def post_photos():
    """a post's photos come in full size, in order"""
    async def fake(url, *a, **k):
        if "fxtwitter" in url:
            return SimpleNamespace(json=lambda: {"tweet": {"media": {"photos": [{"url": "https://pbs.example/a.jpg?name=small"}]}}})
        return SimpleNamespace(text="""<meta property="og:image" content="https://64.media.tumblr.com/aa/bb-c1/s640x960/one.jpg"/>
          srcset="https://64.media.tumblr.com/aa/bb-c1/s540x810/two.jpg 540w, https://64.media.tumblr.com/aa/bb-c1/s2048x3072/three.jpg 2048w" """)
    old, direct.http = direct.http, fake
    try:
        x = re.match(direct.PHOTO_POSTS[0][0], "https://x.com/someone/status/123")
        assert await direct._x(x) == ["https://pbs.example/a.jpg?name=orig"]
        t = re.match(direct.PHOTO_POSTS[2][0], "https://blog.tumblr.com/post/123")
        assert await direct._tumblr(t) == ["https://64.media.tumblr.com/aa/bb-c1/s2048x3072/three.jpg"]
    finally:
        direct.http = old
    assert direct.is_post("https://www.reddit.com/r/pics/comments/abc/x/") and not direct.is_post("https://www.reddit.com/r/pics/")


def video_options():
    """a playlist gets a numbered folder, audio a cover, subtitles only the asked language and not YouTube's translations"""
    def options(fmt, playlist=False, subtitles=False, language="en"):
        return download._options(fmt, 1080, Path(), playlist, subtitles, None, language)
    assert "playlist_index" in options("mp4", playlist=True)["outtmpl"]["default"] and "playlist_index" not in options("mp4")["outtmpl"]["default"]
    assert any(p["key"] == "EmbedThumbnail" for p in options("mp3")["postprocessors"]) and "writethumbnail" not in options("wav")
    pt, en = options("mkv", subtitles=True, language="pt-br,en")["subtitleslangs"]
    hits = [x for x in ("en", "en-US", "en-orig", "en-de", "pt-BR", "pt") if re.compile(en, re.IGNORECASE).fullmatch(x)]
    assert hits == ["en", "en-US", "en-orig"] and re.compile(pt, re.IGNORECASE).fullmatch("pt-BR"), hits
    assert download.knows("https://www.youtube.com/watch?v=jNQXAC9IVRw") and not download.knows("https://example.com/a.zip")


async def torrents_off():
    """a server with torrents switched off refuses them whichever way they come"""
    old = os.environ.get("DOWNLOAD_TORRENTS")
    os.environ["DOWNLOAD_TORRENTS"] = "0"
    try:
        for files in ("", "1", "list"):
            await _raises(lambda f=files: server._torrent(f"magnet:?xt=urn:btih:{H1}", Path(), None, f), "off on this server")
    finally:
        os.environ.pop("DOWNLOAD_TORRENTS")
        if old is not None:
            os.environ["DOWNLOAD_TORRENTS"] = old


CHECKS = [rows, magnets_on_pages, minors, fallback, subtitle_queries, subtitle_site, subtitle_text, share_links, file_names,
          torrent_files, chosen_files_stay, plain_files, post_photos, video_options, torrents_off]
