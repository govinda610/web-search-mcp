"""Torrents through a debrid service: it fetches the torrent on its own servers and hands over plain file links.

Popular torrents are usually there already, so the file comes at once and at full speed, old torrents without seeders may
still be there, and nobody in the swarm sees this machine's address. All of them are paid services. Setting one key turns
it on (the first one set is used): TORBOX_API_KEY, REALDEBRID_API_KEY, ALLDEBRID_API_KEY, PREMIUMIZE_API_KEY, OFFCLOUD_API_KEY.

Written from the services' own API pages and tested against made-up answers only, never with a real account.
Each service is one function: (ask, magnet, files, tell) -> [(path in the torrent, bytes, link or a function that gets it)].
"""
import asyncio
import os
import re
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

import direct
import torrent

WAIT = 3 * 3600  # seconds to let a service fetch a torrent it does not have yet
PAUSE = 2  # seconds between the first two questions; grows to 30


async def _until(check, tell) -> object:
    """Ask `check` until it returns something; while it returns None it has told how far the service is."""
    start, pause = time.monotonic(), PAUSE
    while (found := await check(tell)) is None:
        if time.monotonic() - start > WAIT:
            raise RuntimeError("it has not finished fetching the torrent after 3 hours; try again later, it goes on there")
        await asyncio.sleep(pause)
        pause = min(pause * 1.5, 30)
    return found


async def torbox(ask, magnet: str, files: str, tell) -> list[tuple]:
    base = "https://api.torbox.app/v1/api/torrents"

    async def call(method: str, path: str, **kw):
        got = await ask(method, f"{base}/{path}", **kw)
        if not got.get("success"):
            raise RuntimeError(got.get("detail") or got.get("error") or "it refused")
        return got.get("data")
    number = (await call("POST", "createtorrent", files={"magnet": (None, magnet)}))["torrent_id"]

    async def ready(tell):
        t = await call("GET", "mylist", params={"id": number, "bypass_cache": "true"})
        t = (t[0] if t else {}) if isinstance(t, list) else t or {}
        if t.get("download_present"):
            return t
        if re.search(r"error|failed|missing", t.get("download_state") or "", re.IGNORECASE):
            raise RuntimeError(f"it could not fetch the torrent ({t['download_state']})")
        await tell(f"{(t.get('progress') or 0) * 100:.0f}% on TorBox")
    # the link call takes the key in the address; no other way is offered
    return [(f["name"], f["size"], lambda f=f: call("GET", "requestdl", params={"token": ask.key, "torrent_id": number, "file_id": f["id"]}))
            for f in (await _until(ready, tell))["files"]]


async def realdebrid(ask, magnet: str, files: str, tell) -> list[tuple]:
    base = "https://api.real-debrid.com/rest/1.0"
    number = (await ask("POST", f"{base}/torrents/addMagnet", data={"magnet": magnet}))["id"]

    async def listed(tell):
        t = await ask("GET", f"{base}/torrents/info/{number}")
        if t["status"] in ("magnet_error", "error", "virus", "dead"):
            raise RuntimeError(f"it could not fetch the torrent ({t['status']})")
        if t["status"] != "magnet_conversion":
            return t
        await tell("Real-Debrid is reading the torrent")
    inside = (await _until(listed, tell))["files"]
    names = [(f["path"].lstrip("/"), f["bytes"]) for f in inside]
    if files == "list":
        await ask("DELETE", f"{base}/torrents/delete/{number}")
        return [(*n, "") for n in names]
    wanted = [inside[n - 1]["id"] for n in torrent.pick(names, files)] if files else ["all"]
    await ask("POST", f"{base}/torrents/selectFiles/{number}", data={"files": ",".join(map(str, wanted))})

    async def ready(tell):
        t = await listed(tell)
        if t and t["status"] == "downloaded":
            return t
        await tell(f"{(t or {}).get('progress', 0)}% on Real-Debrid")
    done = await _until(ready, tell)

    async def link(at: str) -> str:
        return (await ask("POST", f"{base}/unrestrict/link", data={"link": at}))["download"]
    chosen = [(f["path"].lstrip("/"), f["bytes"]) for f in done["files"] if f["selected"]]
    if len(chosen) != len(done["links"]):  # it packed them into archives: these keep their own names
        chosen = [("", 0)] * len(done["links"])
    return [(*n, lambda at=at: link(at)) for n, at in zip(chosen, done["links"], strict=True)]


async def alldebrid(ask, magnet: str, files: str, tell) -> list[tuple]:
    base = "https://api.alldebrid.com"

    async def call(path: str, **data):
        got = await ask("POST", f"{base}/{path}", data=data)
        if got.get("status") != "success":
            raise RuntimeError((got.get("error") or {}).get("message") or "it refused")
        return got["data"]
    added = (await call("v4/magnet/upload", **{"magnets[]": magnet}))["magnets"][0]
    if added.get("error"):
        raise RuntimeError(added["error"].get("message") or "it refused the torrent")

    async def ready(tell):
        t = (await call("v4.1/magnet/status", id=added["id"]))["magnets"]
        t = t[0] if isinstance(t, list) else t
        if t["statusCode"] == 4:
            return t
        if t["statusCode"] > 4:
            raise RuntimeError(f"it could not fetch the torrent ({t.get('status')})")
        await tell(f"{t.get('downloaded', 0) / max(t.get('size') or 0, 1) * 100:.0f}% on AllDebrid")
    if not added.get("ready"):
        await _until(ready, tell)

    async def link(at: str) -> str:
        got = await call("v4/link/unlock", link=at)
        if got.get("delayed"):
            async def made(tell):
                later = await call("v4/link/delayed", id=got["delayed"])
                if later["status"] == 3:
                    raise RuntimeError("it could not make the file's link")
                return later.get("link")
            return await _until(made, tell)
        return got["link"]

    def walk(nodes: list, folder: str = "") -> list[tuple]:
        return [row for n in nodes for row in (walk(n["e"], f"{folder}{n['n']}/") if "e" in n
                                               else [(folder + n["n"], n.get("s") or 0, lambda at=n["l"]: link(at))])]
    return walk((await call("v4/magnet/files", **{"id[]": added["id"]}))["magnets"][0]["files"])


async def premiumize(ask, magnet: str, files: str, tell) -> list[tuple]:
    base = "https://www.premiumize.me/api/transfer"

    async def links() -> list[tuple]:  # works for what it has already
        got = await ask("POST", f"{base}/directdl", data={"src": magnet})
        return [(f["path"], int(f["size"]), f["link"]) for f in got.get("content") or []] if got.get("status") == "success" else []
    if found := await links():
        return found
    added = await ask("POST", f"{base}/create", data={"src": magnet})
    if added.get("status") != "success":
        raise RuntimeError(added.get("message") or "it refused the torrent")

    async def ready(tell):
        t = next((t for t in (await ask("GET", f"{base}/list")).get("transfers", []) if t["id"] == added["id"]), {})
        if t.get("status") in ("finished", "seeding"):
            return True
        if t.get("status") == "error":
            raise RuntimeError(t.get("message") or "it could not fetch the torrent")
        await tell(f"{(t.get('progress') or 0) * 100:.0f}% on Premiumize")
    await _until(ready, tell)
    return await links()


async def offcloud(ask, magnet: str, files: str, tell) -> list[tuple]:
    base = "https://offcloud.com/api/cloud"
    added = await ask("POST", base, json={"url": magnet})
    if not added.get("requestId"):
        raise RuntimeError(str(added.get("error") or added.get("not_available") or "it refused the torrent"))

    async def ready(tell):
        t = next((t for t in await ask("GET", f"{base}/history") if t.get("requestId") == added["requestId"]), {})
        if t.get("status") == "downloaded":
            return True
        if t.get("status") in ("error", "canceled"):
            raise RuntimeError(f"it could not fetch the torrent ({t['status']})")
        await tell(f"Offcloud: {t.get('status') or 'waiting'}")
    await _until(ready, tell)
    found = await ask("GET", f"{base}/explore/{added['requestId']}")
    # links look like https://SERVER.offcloud.com/cloud/download/ID/FOLDER/FILE
    return [(unquote(urlparse(at).path).split(f"{added['requestId']}/", 1)[-1], 0, at) for at in found]


SERVICES = {"TORBOX_API_KEY": torbox, "REALDEBRID_API_KEY": realdebrid, "ALLDEBRID_API_KEY": alldebrid,
            "PREMIUMIZE_API_KEY": premiumize, "OFFCLOUD_API_KEY": offcloud}


def service():
    """The debrid service with a key and that key, or (None, "")."""
    return next(((fn, key) for name, fn in SERVICES.items() if (key := os.environ.get(name, "").strip())), (None, ""))


class _Ask:
    """One request to the service, its JSON back; its own words when it refuses."""
    def __init__(self, client: httpx.AsyncClient, key: str):
        self.client, self.key = client, key

    async def __call__(self, method: str, url: str, **kw):
        r = await self.client.request(method, url, headers={"Authorization": f"Bearer {self.key}"}, **kw)
        try:
            data = r.json() if r.content else {}
        except ValueError:
            data = {}
        if r.status_code >= 400:
            error = data.get("detail") or data.get("message") or data.get("error") if isinstance(data, dict) else ""
            raise RuntimeError(f"HTTP {r.status_code}{f': {error}' if error else ''}"
                               + (" (is the key right, and the plan paid?)" if r.status_code in (401, 403) else ""))
        return data


async def download(magnet: str, folder: Path, on_progress=None, files: str = "") -> str:
    """As torrent.download: save a torrent's files (or those `files` names) into folder, or list them."""
    fetch, key = service()

    async def tell(line: str) -> None:
        if on_progress:
            await on_progress(line)
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            inside = await fetch(_Ask(client, key), magnet, files, tell)
            if files == "list":
                return torrent.listing([row[:2] for row in inside])
            # Real-Debrid is told the choice beforehand, so everything it returns is wanted
            chosen = inside if not files or fetch is realdebrid else [inside[n - 1] for n in torrent.pick([row[:2] for row in inside], files)]
            saved = []
            for path, _, link in chosen:
                parts = [re.sub(r'[\x00-\x1f\\:*?"<>|]', "_", p).strip() for p in path.split("/") if p.strip(". ")]
                to = folder.joinpath(*parts[:-1])
                to.mkdir(parents=True, exist_ok=True)
                kind, file = await direct.save(await link() if callable(link) else link, to, on_progress)
                if kind not in ("file", "torrent") or not isinstance(file, Path):
                    raise RuntimeError(f"its link for {path or 'a file'} gave a page, not the file")
                saved.append(file if not parts or file.name == parts[-1] else file.replace(direct._free(to / parts[-1])))
            return torrent._report(saved, folder)
    except Exception as e:
        raise RuntimeError(f"{fetch.__name__}: {str(e) or type(e).__name__}".replace(key, "KEY")) from None
