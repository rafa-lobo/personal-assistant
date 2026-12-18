"""Static files, and the version their addresses carry.

A page must never run with the previous release's stylesheet or icons, so every address
of a static file names the release: a new one is a new address, cached by nobody.
"""

from __future__ import annotations

import functools
import hashlib
from pathlib import Path

from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

STATIC = Path(__file__).parent / "static"


@functools.cache
def static_version() -> str:
    """Hash of every static file: changes whenever any of them does."""
    digest = hashlib.sha256()
    for path in sorted(STATIC.rglob("*")):
        if path.is_file():
            digest.update(path.relative_to(STATIC).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()[:12]


def static_url(path: str) -> str:
    """The address of a file in static/, for this release."""
    return f"/static/{path}?v={static_version()}"


class VersionedStatic(StaticFiles):
    """This release's addresses are kept for good; anything else is asked about again."""

    def __init__(self, *, keep: bool) -> None:
        super().__init__(directory=STATIC)
        self.keep = keep  # off in development, where a file changes under the same version

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        current = scope.get("query_string", b"") == f"v={static_version()}".encode()
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable" if self.keep and current else "no-cache"
        )
        return response
