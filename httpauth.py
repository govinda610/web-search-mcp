"""Access control for the HTTP server when it is reachable from other machines (a VPS behind nginx).

MCP_AUTH_TOKEN unset (the default, a server on 127.0.0.1 for this machine only): nothing changes.
MCP_AUTH_TOKEN set: every request needs the token, as
  - `Authorization: Bearer <token>` (MCP clients, ws, agent.py), or
  - the `wsm_auth` cookie, which opening the search page once as /?token=<token> sets (browsers).
The search page's own host check (localhost only) is then replaced by the token.
Profiles (profiles.py): every profile has a token of its own. The token picks the profile, and the request goes on
with an x-wsm-profile header saying which; a header of that name sent by the client is always dropped first.
"""
import hmac
import os
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlencode

import profiles

COOKIE = "wsm_auth"


def token() -> str:
    return os.environ.get("MCP_AUTH_TOKEN", "")


def _ok(given: str) -> bool:
    expected = token()
    return bool(given) and hmac.compare_digest(given.encode(), expected.encode())


def _given(headers: dict[str, str], query: str = "") -> list[str]:
    """The tokens a request carries: bearer header, cookie, ?token=."""
    found = []
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        found.append(auth[7:].strip())
    jar = SimpleCookie(headers.get("cookie", ""))
    if COOKIE in jar:
        found.append(jar[COOKIE].value)
    found.append((parse_qs(query).get("token") or [""])[0])
    return [t for t in found if t]


def profile_of(headers: dict[str, str], query: str = "") -> tuple[str | None, str]:
    """(profile, the token that chose it). No MCP_AUTH_TOKEN (a server for this machine only): a profile's token
    still picks that profile, and no token means the owner. Otherwise an unknown token is (None, "")."""
    for given in _given(headers, query):
        name = profiles.for_token(given)
        if name:
            return name, given
    return (profiles.OWNER, "") if not token() else (None, "")


def authorized(headers: dict[str, str], query: str = "") -> bool:
    """Whether a request carries a known token (header, cookie or ?token=). True when no token is configured."""
    return profile_of(headers, query)[0] is not None


class Middleware:
    """Pure ASGI, so MCP's streaming responses pass through untouched."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        query = scope.get("query_string", b"").decode("latin-1")
        name, given = profile_of(headers, query)
        raw = [(k, v) for k, v in scope.get("headers", []) if k.decode("latin-1").lower() not in (profiles.HEADER, profiles.AGENT_HEADER)]
        agent = b"1" if profiles.is_agent(given) else b""
        scope = {**scope, "headers": [*raw, (profiles.HEADER.encode(), (name or "").encode()), (profiles.AGENT_HEADER.encode(), agent)]}
        if name is None:
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")]})
            return await send({"type": "http.response.body", "body": b"unauthorized: send the MCP_AUTH_TOKEN\n"})
        params = parse_qs(query)
        if given and "token" in params and scope.get("method") == "GET" and not scope["path"].startswith("/mcp"):
            # a browser opened /?token=...: keep it as a cookie and drop it from the address bar
            rest = urlencode({k: v for k, v in params.items() if k != "token"}, doseq=True)
            cookie = f"{COOKIE}={given}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000"
            if headers.get("x-forwarded-proto") == "https":
                cookie += "; Secure"
            await send({"type": "http.response.start", "status": 303, "headers": [
                (b"location", (scope["path"] + ("?" + rest if rest else "")).encode()),
                (b"set-cookie", cookie.encode())]})
            return await send({"type": "http.response.body", "body": b""})
        return await self.app(scope, receive, send)
