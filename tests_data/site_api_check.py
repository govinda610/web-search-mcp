"""Learning a site's API, on a made-up site served from here: every kind of request the recipes must tell apart. Runs in a throwaway
Chrome without a window."""
import asyncio
import hashlib
import http.server
import json
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from chrome_attach_check import throwaway_chrome

import browser_actions as ba
import chrome
import profiles
import site_api
import site_apis as sa

WORDS = ["lamp", "chair", "table", "shelf"]
MOVED = {"on": False}  # the shop's API changes its answer while this is on
SEEN: list[tuple[str, str]] = []  # (method, path) of every request the site got


def goods(q: str, page: int = 1, size: int = 5) -> list[dict]:
    return [{"sku": f"{q}-{(page - 1) * size + i}", "title": f"{q.title()} model {(page - 1) * size + i}", "price": 100 * page + i,
             "links": {"self": f"/item/{q}-{(page - 1) * size + i}"}, "session_token": "abcdef0123456789"} for i in range(size)]


SHOW = """const show = rows => { document.querySelector('#out').innerText = rows.map(r => r.title + '\\n' + r.price).join('\\n'); };
const q = new URLSearchParams(location.search).get('q') || 'lamp', page = +(new URLSearchParams(location.search).get('page') || 1);
fetch('/api/menu').then(r => r.json()); fetch('/analytics/collect?q=' + q);"""
SCRIPTS = {
    "/shop": "fetch(`/api/search?q=${q}&page=${page}&_=${Date.now()}`).then(r => r.json()).then(d => show(d.data.items));",
    "/plainlist": "fetch('/api/plainlist?q=' + q).then(r => r.json()).then(d => show(d.items.map(r => ({title: r.title, price: r.offer.replace(/<[^>]+>/g, '')}))));",
    "/key": "fetch('/api/keyed?q=' + q, {headers: {'X-Api-Key': 'public-key-0123456789'}}).then(r => r.json()).then(d => show(d.items));",
    "/member": "fetch('/api/member?q=' + q, {headers: {'X-Csrf-Token': window.token}}).then(r => r.json()).then(d => show(d.items));",
    "/later": "const auth = {headers: {'X-Csrf-Token': window.token, 'X-App-Version': '63fb7d96043e4b378562fe2c'}}; fetch('/api/me', auth);"
              "window.more = () => fetch('/api/member?q=' + q, auth).then(r => r.json()).then(d => show(d.items));",
    "/signed": "fetch(`/api/signed?q=${q}&sig=${window.sign(q)}`).then(r => r.json()).then(d => show(d.items));",
    "/graph": """const ask = after => fetch('/graphql', {method: 'POST', headers: {'content-type': 'application/json'}, body: JSON.stringify({operationName:
        'Goods', query: 'query Goods($q: String, $after: String) { goods(q: $q, after: $after) { edges { node { title } } } }', variables: {q, after}})})
        .then(r => r.json()).then(d => { show(d.data.goods.edges.map(e => e.node)); window.next = d.data.goods.pageInfo.endCursor; });
        ask(null); window.more = () => ask(window.next);""",
    "/odd": "fetch('/api/stock', {method: 'POST', body: JSON.stringify({q})}).then(r => r.json()).then(d => show(d.items));",
    "/write": "fetch('/api/cart/add', {method: 'POST', body: JSON.stringify({q})}).then(r => r.json()).then(d => show(d.items));",
    "/deaf": "fetch('/api/top/list?q=' + q).then(r => r.json()).then(d => show(d.items));",
}


class Site(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, kind="application/json", status=200, **headers):
        body = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        for name, value in {"content-type": kind, "content-length": str(len(body)), **headers}.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        SEEN.append(("POST", self.path))
        if self.path == "/graphql":
            after = body["variables"]["after"]
            page = int(after.split("-")[1]) if after else 1
            rows = goods(body["variables"]["q"], page)
            return self.reply({"data": {"goods": {"edges": [{"node": r} for r in rows], "pageInfo": {"endCursor": f"cursor-{page + 1}-abcdef"}}}})
        return self.reply({"items": goods(body["q"])})

    def do_GET(self):
        url = urlparse(self.path)
        ask = {k: v[0] for k, v in parse_qs(url.query).items()}
        q, page = ask.get("q", "lamp"), int(ask.get("page", 1))
        SEEN.append(("GET", url.path))
        member = "member=yes" in (self.headers.get("cookie") or "")
        if url.path in SCRIPTS:
            token = hashlib.sha256(str(time.time_ns()).encode()).hexdigest()[:32]
            head = {"set_cookie": "member=yes; HttpOnly"} if url.path in ("/member", "/later") else {}
            return self.reply(f"<!doctype html><title>shop</title><script>window.token = 'ok-{token}'; window.sign = t => [...t].map(c => "
                              f"(c.charCodeAt() * 7919).toString(16)).join('') + 'f00d1234';</script><h1>Shop</h1><div id=out></div><script>{SHOW}\n"
                              f"{SCRIPTS[url.path]}</script>", "text/html", **head)
        if url.path == "/inline":
            data = json.dumps({"props": {"pageProps": {"results": goods(q, page), "menu": ["a", "b"]}}})
            text = "".join(f"<p>{g['title']}</p>" for g in goods(q, page))
            return self.reply(f'<!doctype html><title>x</title>{text}<script id="__NEXT_DATA__" type="application/json">{data}</script>', "text/html")
        if url.path == "/api/search":
            rows = goods(q, page) if q in WORDS else []
            return self.reply({"result": {"list": rows}} if MOVED["on"] else {"data": {"items": rows, "total": 40}})
        if url.path == "/api/plainlist":  # turns pages, but its page never says so; prices come as HTML
            return self.reply({"items": [{**g, "price": 0, "offer": f"$<span>{g['price']}</span> off"} for g in goods(q, page)]})
        if url.path == "/api/keyed":
            good = self.headers.get("x-api-key") == "public-key-0123456789"
            return self.reply({"items": goods(q)} if good else {"error": "no key"}, status=200 if good else 403)
        if url.path == "/api/member":
            good = member and (self.headers.get("x-csrf-token") or "").startswith("ok-")
            return self.reply({"items": goods(q)} if good else {"error": "sign in"}, status=200 if good else 401)
        if url.path == "/api/signed":
            good = ask.get("sig") == "".join(f"{ord(c) * 7919:x}" for c in q) + "f00d1234"
            return self.reply({"items": goods(q)} if good else {"error": "bad signature"}, status=200 if good else 400)
        if url.path == "/api/busy":
            return self.reply({"error": "slow down"}, status=429, retry_after="7")
        if url.path == "/api/top/list":
            return self.reply({"items": goods("lamp")})
        if url.path == "/api/menu":
            return self.reply({"menu": [{"label": f"Entry {i}", "url": f"/m/{i}"} for i in range(30)]})
        return self.reply({"ok": True, "q": q})


def expect_error(error: Exception, *words: str) -> None:
    assert all(w in str(error) for w in words), f"expected {words} in: {error}"


async def fails(call, *words: str) -> None:
    try:
        said = await call
    except sa.SiteApiError as e:
        return expect_error(e, *words)
    raise AssertionError(f"should have been refused with {words}: {said}")


def best(said: str) -> str:
    return said.split("\n[", 1)[1].split("]", 1)[0]


async def on_the_site(site: str) -> None:
    host = "127.0.0.1"

    # a public search: plain HTTP, the clock and the tracking request left alone, pages turned
    said = await site_api.learn(f"{site}/shop?q=lamp", ["Lamp model 2", "102"])
    assert "/api/search" in said.split("why:")[0] and "2 of the 2" in said and "together in one row" in said, said
    assert "/analytics/" not in said and "abcdef0123456789" not in said, said
    ref = best(said)
    await fails(site_api.save("search", ref), "test=")
    await fails(site_api.save("search", ref, test={"colour": "red"}), "test names colour")
    await fails(site_api.save("search", ref, params={"nowhere": "x"}, test={"q": "chair"}), "no value in the request", "q='lamp'")
    said = await site_api.save("search", ref, test={"q": "chair"})
    assert f"saved {host}/search" in said and "without the browser" in said and "Turning pages works" in said and "Chair model" in said, said
    recipe = sa.find("search")
    assert recipe["request"]["query"] == {"q": "{{q}}", "page": "{{page}}", "_": sa.NOW_MS} and list(recipe["fields"])[:2] == ["title", "price"], recipe
    assert sa._file(recipe["name"]).stat().st_mode & 0o077 == 0, "a recipe can be read by others"
    before = len(SEEN)
    said = await site_api.call("search", {"q": "table"}, num_results=12)
    assert said.count('"title"') == 12 and "Table model 11" in said and f"{site}/item/table-11" in said, said
    assert [p for _, p in SEEN[before:]] == ["/api/search"] * 3, f"more than the three pages were asked for: {SEEN[before:]}"
    assert "no rows" in await site_api.call("search", {"q": "zzzz"})
    assert '"total": 40' in await site_api.call("search", raw=True)
    await fails(site_api.call("search", {"colour": "red"}), "has no colour", "q (e.g. 'lamp')")

    # a key every visitor gets is public and kept; a login's token is not, and the call runs inside the page
    await site_api.save("keyed", best(await site_api.learn(f"{site}/key?q=lamp")), test={"q": "chair"})
    assert sa.find("keyed")["run"] == "plain" and sa.find("keyed")["request"]["headers"]["x-api-key"] == "public-key-0123456789"
    said = await site_api.save("member", best(await site_api.learn(f"{site}/member?q=lamp")), test={"q": "chair"})
    recipe = sa.find("member")
    assert recipe["run"] == "page" and recipe["request"]["headers"]["x-csrf-token"] == sa.LIVE, said
    assert "ok-" not in sa._file(recipe["name"]).read_text(), "a login's token was written to disk"
    before = len(SEEN)
    assert "Shelf model 3" in await site_api.call("member", {"q": "shelf"})
    assert "/member" not in [p for _, p in SEEN[before:]], "the page was opened again though its tokens were fresh"

    # a call the page makes only after a click: its token is taken from another call of the page
    await site_api.learn(f"{site}/later?q=lamp", ["nothing yet"])
    await ba.S.page.evaluate("window.more()")
    await asyncio.sleep(0.5)
    said = await site_api.save("later", best(await site_api.learn(want=["Lamp model 1"])), test={"q": "chair"})
    headers = sa.find("later")["request"]["headers"]
    assert sa.find("later")["run"] == "page" and headers["x-csrf-token"] == sa.LIVE and headers["x-app-version"].startswith("63fb"), said

    # a signature over the words: only the page can make it, so the page is opened at the new address
    said = await site_api.save("signed", best(await site_api.learn(f"{site}/signed?q=lamp")), test={"q": "chair"})
    assert sa.find("signed")["run"] == "listen" and "Table model 1" in await site_api.call("signed", {"q": "table"}), said

    # GraphQL: the word sits in the variables; where the next cursor is comes from the answer, or from comparing two requests
    await site_api.save("first", best(await site_api.learn(f"{site}/graph?q=lamp")), test={"q": "chair"})
    assert sa.find("first")["params"]["after"]["next"] == ["data", "goods", "pageInfo", "endCursor"]
    await ba.S.page.evaluate("window.more()")
    said = await site_api.learn(want=["Lamp model 7"])
    assert "cursor" in said and "Goods" in said, said
    said = await site_api.save("goods", best(said), test={"q": "chair"})
    assert "Turning pages works" in said and "Chair model 0" in said, said
    said = await site_api.call("goods", {"q": "shelf"}, num_results=11)
    assert "Shelf model 0" in said and "Shelf model 10" in said, said

    # learned on the second page, called from the first
    await site_api.save("second", best(await site_api.learn(f"{site}/shop?q=lamp&page=2")), test={"q": "chair"})
    assert "Shelf model 0" in await site_api.call("second", {"q": "shelf"}) and sa.find("second")["params"]["page"]["example"] == "1"

    # a first page asked for without a page number: the parameter is found by trying; a value in HTML is the one the page shows
    said = await site_api.learn(f"{site}/plainlist?q=lamp")
    assert '"$102 off"' in said or '"$100 off"' in said, said
    said = await site_api.save("unpaged", best(said), test={"q": "chair"})
    assert "which the page did not send" in said and "Shelf model 11" in await site_api.call("unpaged", {"q": "shelf"}, num_results=12), said
    assert "one page of 5" in await site_api.call("keyed", {"q": "shelf"}, num_results=12) and "page" not in sa.find("keyed")["params"]

    # data in the page's own HTML
    said = await site_api.learn(f"{site}/inline?q=lamp&page=1", ["Lamp model 3"])
    assert "#__NEXT_DATA__" in said, said
    await site_api.save("inline", best(said), test={"q": "chair"})
    assert "Table model 6" in await site_api.call("inline", {"q": "table"}, num_results=8)

    # writes are refused, a post that may be one is never sent by us, a parameter the site ignores is caught
    await fails(site_api.save("add", best(await site_api.learn(f"{site}/write?q=lamp")), test={"q": "chair"}), "changes something")
    said = await site_api.learn(f"{site}/odd?q=lamp")
    before = len(SEEN)
    await site_api.save("stock", best(said), test={"q": "chair"})
    sent = SEEN[before:]
    assert sent.count(("POST", "/api/stock")) == sent.count(("GET", "/odd")) > 0, f"we sent an unclear request ourselves: {sent}"
    await fails(site_api.save("top", best(await site_api.learn(f"{site}/deaf?q=lamp")), test={"q": "chair"}), "ignores that value")

    # the site changes: noticed, marked, and fixed by learning it again
    assert "works (plain)" in await site_api.check("search")
    MOVED["on"] = True
    await fails(site_api.call("search", {"q": "table"}), "no longer where it was", "check")
    assert "failing" not in sa.find("search"), "a caller's own values marked the API as broken"
    await fails(site_api.check("search"), "Learn it again")
    assert "failing since" in site_api.listing()
    MOVED["on"] = False
    assert "works" in await site_api.check("search") and "failing" not in sa.find("search")

    # a site that asks for quiet gets it
    recipe = {**sa.find("search"), "request": sa.template("GET", f"{site}/api/busy"), "params": {}, "page": sa.template("GET", f"{site}/shop")}
    await fails(site_api._page(recipe, {}), "HTTP 429", "wait 7 s")
    before = len(SEEN)
    await fails(site_api._plain(recipe, {}), "wait")
    assert len(SEEN) == before, "a site that asked for quiet was asked again"
    site_api.RESTING.clear()
    await fails(site_api._plain(recipe, {}), "HTTP 429", "wait 7 s")
    site_api.RESTING.clear()
    assert "removed" in site_api.remove("top" if "top" in site_api.listing() else "stock")
    await fails(site_api.call("nothing"), "no saved API", f"{host}/search")


def rules() -> None:
    """What needs no browser."""
    t = sa.template("GET", "https://a.example/api/v1/search?variables=%7B%22q%22%3A%22red%20lamp%22%2C%22n%22%3A20%7D&tags=a&tags=b", {"Cookie": "x", "X-A": "1"})
    assert t["query"]["variables"] == {"$json": {"q": "red lamp", "n": 20}} and t["query"]["tags"] == ["a", "b"] and t["headers"] == {"x-a": "1"}
    named, used = sa.parametrise(t, {"red lamp": "q"})
    sent = sa.fill(named, {}, {"q": 'a "b" & c'})
    assert used == {"q"} and parse_qs(urlparse(sa.url_of(sent)).query)["variables"] == ['{"q":"a \\"b\\" & c","n":20}'], sa.url_of(sent)
    form = sa.template("POST", "https://a.example/1/indexes/*/queries", {}, '{"requests":[{"params":"query=lamp&hitsPerPage=20&page=0"}]}')
    named, _ = sa.parametrise(form, {"lamp": "q"})
    assert json.loads(sa.body_of(sa.fill(named, {}, {"q": "a b"}))) == {"requests": [{"params": "query=a%20b&hitsPerPage=20&page=0"}]}
    assert sa.suggest(form, "https://a.example/?q=lamp", [], []).keys() == {"q", "hits_per_page", "page"}

    photos = sa.template("GET", "https://a.example/api/search?query=red+lamp&kind=photos")
    assert sa.suggest(photos, "https://a.example/s/photos/red-lamp", [], []).keys() == {"query"}

    def says(method, url, post=""):
        return sa.effect(sa.template(method, url, {}, post))
    assert [says("GET", "https://a.example/logout"), says("GET", "https://a.example/api/orders"), says("DELETE", "https://a.example/x/list")] == ["write", "read", "write"]
    assert [says("POST", "https://a.example/api/search"), says("POST", "https://a.example/api/x"), says("POST", "https://a.example/api/sendMessage")] == ["read", "unclear", "write"]
    assert says("POST", "https://a.example/graphql", '{"query":"mutation Search { a { b } }"}') == "write"
    assert says("POST", "https://a.example/api/search", '{"password":"hunter2"}') == "write"

    assert sa.parse_answer(")]}'\n[1, 2]") == [1, 2] and sa.parse_answer('data: {"a": 1}\n\ndata: {"a": 2}\n') == [{"a": 1}, {"a": 2}]
    assert sa.parse_answer("<html>") is None and sa.parse_answer('{"a": 1}\n{"a": 2}') == [{"a": 1}, {"a": 2}]
    page = ('<script>window.__STATE__ = {"a": [1]}; self.__next_f.push([1,"1:{\\"x\\":"]);self.__next_f.push([1,"[7]}\\n2:I[3]\\n"])</script>'
            '<script type="application/ld+json">{"@type": "Product"}</script>'
            '<div class="x" data-props="{&quot;models&quot;: [' + ", ".join(["&quot;a&amp;b&quot;"] * 9) + ']}">')
    assert dict(sa.embedded(page)) == {"window.__STATE__": {"a": [1]}, "ld+json 1": {"@type": "Product"}, "next_f 1": {"x": [7]}, "data-props": {"models": ["a&b"] * 9}}, sa.embedded(page)

    # the list whose rows the page shows, not the longest one, and inside sections that each hold a part of it
    data = {"ads": [{"t": f"ad {i}"} for i in range(90)], "sections": [{"head": "New", "items": [{"n": f"Thing {i + j}", "p": 1000 + i + j} for j in range(3)]} for i in (0, 3)]}
    path, rows, both = sa.pick_rows(data, sa.Screen("New\nThing 1\n1,001\nThing 2\n1,002", ["thing 2", "1,002"]))
    assert (path, len(rows), both) == (["sections", "*", "items"], 6, 2) and sa.get(data, path) == rows, (path, both)
    assert sa.shape_rows(data, path, {"n": ["n"]}, "")[2] == {"n": "Thing 2"}
    assert sa.pick_rows({"by": {str(i): {"title": f"Row {i}", "x": i} for i in range(4)}}, sa.Screen("Row 1\nRow 2"))[0] == ["by", "*"]
    cache = {"ROOT": {"x": 1}} | {f"Event:{i}": {"title": f"Meet {i}"} for i in range(4)} | {f"Venue:{i}": {"city": "Pune"} for i in range(3)}
    path, rows, _ = sa.pick_rows({"state": cache}, sa.Screen("Meet 1\nMeet 2"))
    assert path == ["state", "Event:*"] and sa.get({"state": cache}, path) == rows and len(rows) == 4, path
    calls = [sa.template("POST", f"https://{h}/1/indexes/A/query") for h in ("ab12cd34ef-2.algolianet.com", "ab12cd34ef-dsn.algolia.net", "zz12cd34ef-dsn.algolia.net")]
    assert sa.same_call(*calls[:2]) and not sa.same_call(*calls[1:]) and sa.same_call(sa.template("GET", "https://api1.a.com/x"), sa.template("GET", "https://api2.a.com/x"))
    assert sa.undotted(sa.dotted(["a.b", "c", 0])) == ["a.b", "c", "0"]
    good = sa.shape_of([{"a": 1, "b": 2, "c": 3}] * 4)
    assert sa.broken(good, None) and sa.broken(good, [{"b": 1, "c": 3}] * 3) == "" and "a, b" in sa.broken(good, [{"c": 1}] * 3) and not sa.broken(good, [])

    hidden, live = sa.prepare(sa.template("GET", f"https://a.example/x?access_token=abcdefgh1&t={int(time.time())}&pageToken=abcdefghij", {"Authorization": "Bearer abcdefghijkl"}))
    assert hidden["query"] == {"access_token": sa.LIVE, "t": sa.NOW, "pageToken": "abcdefghij"} and hidden["headers"] == {"authorization": sa.LIVE} and len(live) == 2
    for bad in ("../x", "a/../../b", "A b", ""):
        try:
            sa.full_name(bad, "https://a.example") and sa._file(f"../{bad}")
        except sa.SiteApiError:
            continue
        raise AssertionError(f"{bad!r} was taken as a name")


async def site_api_tests() -> None:
    rules()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = Path(tempfile.mkdtemp(prefix="wsm-chrome-"))
    settings = {"FETCH_ALLOW_PRIVATE": "1", "CHROME_PROFILE_DIR": str(home), "CHROME_SERVICE": ""}
    pace, wait = chrome.PACE, site_api.WAIT_FOR_PAGE
    before, tabs_file = {k: os.environ.get(k) for k in (*settings, "CHROME_CDP_URL")}, chrome.TABS_FILE
    try:
        with throwaway_chrome(home) as (base, _):
            os.environ.update(settings, CHROME_CDP_URL=base)
            chrome.TABS_FILE = home / "tabs.json"
            await chrome._wait_up(base, "the test's Chrome")
            chrome.PACE, site_api.WAIT_FOR_PAGE = (0, 0), 4  # our own server: no need to be gentle
            try:
                await on_the_site(f"http://127.0.0.1:{server.server_port}")
            finally:
                await ba.close()
                await ba._release_connection()
    finally:
        chrome.TABS_FILE, chrome.PACE, site_api.WAIT_FOR_PAGE = tabs_file, pace, wait
        for key, value in before.items():
            os.environ.pop(key, None) if value is None else os.environ.__setitem__(key, value)
        server.shutdown()
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    import store
    if store.STATE == Path(__file__).parent.parent / "state":
        raise SystemExit("set WEB_MCP_STATE_DIR to an empty folder first: this test saves recipes")
    assert profiles.state_dir()
    asyncio.run(site_api_tests())
    print("ok")
