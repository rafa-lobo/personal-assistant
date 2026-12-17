"""Refuse state-changing browser requests that come from another site.

SameSite=Lax cookies still travel from sibling subdomains, so the cookie alone
does not stop cross-site form posts. Requests without Origin or Sec-Fetch-Site
come from non-browser clients, which hold no one else's cookies.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
# Endpoints of the MCP SDK: authenticated by tokens or client credentials, never cookies.
CROSS_ORIGIN_PATHS = {"/mcp", "/authorize", "/register", "/token", "/revoke"}


class SameOriginMiddleware:
    def __init__(self, app: ASGIApp, base_url: str):
        self.app = app
        self.base_host = urlsplit(base_url).netloc.lower()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not self._allowed(scope):
            response = PlainTextResponse("Pedido recusado: veio de outro site.", status_code=403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)

    def _allowed(self, scope: Scope) -> bool:
        if scope["method"] in SAFE_METHODS or scope["path"] in CROSS_ORIGIN_PATHS:
            return True
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        if origin is not None:
            host = urlsplit(origin).netloc.lower()
            return bool(host) and host in (self.base_host, headers.get("host", "").lower())
        return headers.get("sec-fetch-site", "none") in ("same-origin", "none")
