"""Minimal Microsoft Graph client: auth header, retries and error mapping.

Throttling (429) and transient errors (503/504, network) are retried, honouring
Retry-After and otherwise backing off exponentially. A 401 refreshes the token
once. Error messages carry the status and Graph's error code, never content.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any, Protocol

import httpx

from .base import AlreadyExists, NotFound, StorageError, VersionConflict

log = logging.getLogger(__name__)

GRAPH_URL = "https://graph.microsoft.com/v1.0"
RETRY_STATUS = {429, 500, 502, 503, 504}


class TokenProvider(Protocol):
    def __call__(self, force_refresh: bool = False) -> str: ...


class GraphError(StorageError):
    def __init__(self, status: int, code: str, message: str = ""):
        self.status, self.code = status, code
        super().__init__(f"Graph {status} {code}".strip() + (f": {message}" if message else ""))


class ResyncRequired(GraphError):
    """The delta token expired (410): enumerate everything again."""


def _error_code(response: httpx.Response) -> tuple[str, str]:
    try:
        err = response.json().get("error", {})
        return str(err.get("code", "")), str(err.get("message", ""))[:200]
    except (ValueError, AttributeError):
        return "", ""


def raise_for_status(response: httpx.Response, what: str = "") -> httpx.Response:
    status = response.status_code
    if status < 400:
        return response
    code, message = _error_code(response)
    label = what or response.request.url.path
    if status == 404:
        raise NotFound(f"não encontrado no OneDrive: {label}")
    if status == 409:
        raise AlreadyExists(f"já existe no OneDrive: {label}")
    if status == 412:
        raise VersionConflict(f"o arquivo mudou no OneDrive: {label}")
    if status == 410:
        raise ResyncRequired(status, code or "resyncRequired", message)
    raise GraphError(status, code, message)


def _retry_after(response: httpx.Response | None, attempt: int) -> float:
    if response is not None:
        value = response.headers.get("Retry-After")
        if value:
            try:
                return min(float(value), 120.0)
            except ValueError:
                pass
    return min(2.0**attempt, 60.0)


class GraphClient:
    def __init__(
        self,
        token: TokenProvider,
        *,
        base_url: str = GRAPH_URL,
        http: httpx.Client | None = None,
        max_retries: int = 5,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.token = token
        self.base_url = base_url.rstrip("/")
        # Redirects are followed for downloads; httpx drops the Authorization
        # header when a redirect goes to another host (the pre-signed URL).
        self.http = http or httpx.Client(timeout=httpx.Timeout(60.0), follow_redirects=True)
        self.max_retries = max_retries
        self.sleep = sleep

    def url(self, path: str) -> str:
        return path if path.startswith("https://") else self.base_url + path

    def request(
        self,
        method: str,
        path: str,
        *,
        auth: bool = True,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        url = self.url(path)
        refreshed = False
        attempt = 0
        while True:
            h = dict(headers or {})
            if auth:
                h["Authorization"] = f"Bearer {self.token(force_refresh=refreshed)}"
            response: httpx.Response | None = None
            try:
                response = self.http.request(method, url, headers=h, **kwargs)
            except httpx.TransportError as exc:
                if attempt >= self.max_retries:
                    raise GraphError(0, "rede", type(exc).__name__) from exc
            else:
                if response.status_code == 401 and auth and not refreshed:
                    refreshed = True
                    continue
                if response.status_code not in RETRY_STATUS or attempt >= self.max_retries:
                    return response
            delay = _retry_after(response, attempt)
            status = response.status_code if response is not None else "rede"
            log.warning("Graph %s %s -> %s; retrying in %.0fs", method, path[:80], status, delay)
            self.sleep(delay)
            attempt += 1

    def get_json(self, path: str, **kwargs: Any) -> dict:
        return raise_for_status(self.request("GET", path, **kwargs)).json()
