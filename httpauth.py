"""Access control for the HTTP server when it is reachable from other machines (a VPS behind nginx).

MCP_AUTH_TOKEN unset (the default, a server on 127.0.0.1 for this machine only): nothing changes.
MCP_AUTH_TOKEN set: every request needs the token, as
  - `Authorization: Bearer <token>` (MCP clients, ws, agent.py), or
  - the `wsm_auth` cookie, which opening the search page once as /?token=<token> sets (browsers).
The search page's own host check (localhost only) is then replaced by the token.
"""
import hmac
import os
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlencode

COOKIE = "wsm_auth"


def token() -> str:
    return os.environ.get("MCP_AUTH_TOKEN", "")


def _ok(given: str) -> bool:
    expected = token()
    return bool(given) and hmac.compare_digest(given.encode(), expected.encode())


def authorized(headers: dict[str, str], query: str = "") -> bool:
    """Whether a request carries the token (header, cookie or ?token=). True when no token is configured."""
    if not token():
        return True
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer ") and _ok(auth[7:].strip()):
        return True
    jar = SimpleCookie(headers.get("cookie", ""))
    if COOKIE in jar and _ok(jar[COOKIE].value):
        return True
    return _ok((parse_qs(query).get("token") or [""])[0])


class Middleware:
    """Pure ASGI, so MCP's streaming responses pass through untouched."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not token():
            return await self.app(scope, receive, send)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        query = scope.get("query_string", b"").decode("latin-1")
        if not authorized(headers, query):
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"text/plain"), (b"www-authenticate", b"Bearer")]})
            return await send({"type": "http.response.body", "body": b"unauthorized: send the MCP_AUTH_TOKEN\n"})
        params = parse_qs(query)
        if "token" in params and scope.get("method") == "GET" and not scope["path"].startswith("/mcp"):
            # a browser opened /?token=...: keep it as a cookie and drop it from the address bar
            rest = urlencode({k: v for k, v in params.items() if k != "token"}, doseq=True)
            cookie = f"{COOKIE}={token()}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000"
            if headers.get("x-forwarded-proto") == "https":
                cookie += "; Secure"
            await send({"type": "http.response.start", "status": 303, "headers": [
                (b"location", (scope["path"] + ("?" + rest if rest else "")).encode()),
                (b"set-cookie", cookie.encode())]})
            return await send({"type": "http.response.body", "body": b""})
        return await self.app(scope, receive, send)
