"""Read-only Pluggy client: POST /auth, plus GET on an explicit list of paths.

The API key can do anything, so the limits live here. Errors carry codes only:
never URLs, ids, bodies or amounts.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs

import httpx

BASE = "https://api.pluggy.ai"
READABLE = re.compile(r"/items/[A-Za-z0-9-]{1,80}|/accounts|/v2/transactions|/bills")
PAGE_LIMIT = 200
RETRIES = 3

# httpx logs every URL at INFO, and those carry account ids and vault paths.
logging.getLogger("httpx").setLevel(logging.WARNING)


class PluggyError(Exception):
    """A read failed. The message is safe to show and to log."""


class PluggyClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._credentials = {"clientId": client_id, "clientSecret": client_secret}
        self._http = httpx.Client(
            base_url=BASE, timeout=30, follow_redirects=False, trust_env=False, transport=transport
        )
        self._key: str | None = None
        self._sleep = sleep

    def close(self) -> None:
        self._http.close()

    def item(self, item_id: str) -> dict[str, Any]:
        return self._get(f"/items/{item_id}")

    def accounts(self, item_id: str) -> list[dict[str, Any]]:
        return self._numbered("/accounts", {"itemId": item_id})

    def bills(self, account_id: str) -> list[dict[str, Any]]:
        return self._numbered("/bills", {"accountId": account_id})

    def transactions(self, account_id: str) -> list[dict[str, Any]]:
        """Every page of the whole window, future installments included, or an error:
        never part of it."""
        out: list[dict[str, Any]] = []
        params = {"accountId": account_id}
        seen: set[str] = set()
        for _ in range(PAGE_LIMIT):
            body = self._get("/v2/transactions", params)
            out += _results(body)
            if "next" not in body:
                raise PluggyError("leitura incompleta: resposta sem paginação")
            following = body["next"]
            if following is None:
                return out
            after = parse_qs(str(following).split("?")[-1]).get("after", [""])[0]
            if not after or after in seen:
                raise PluggyError("leitura incompleta: paginação inválida")
            seen.add(after)
            params["after"] = after
        raise PluggyError("leitura incompleta: páginas demais")

    def _numbered(self, path: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for page in range(1, PAGE_LIMIT + 1):
            body = self._get(path, {**params, "page": page})
            out += _results(body)
            try:
                total = int(body.get("totalPages"))
            except (TypeError, ValueError):
                raise PluggyError("leitura incompleta: resposta sem paginação") from None
            if page >= total:
                return out
        raise PluggyError("leitura incompleta: páginas demais")

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not READABLE.fullmatch(path):
            raise PluggyError("caminho do Pluggy não permitido")
        renewed = False
        while True:
            if self._key is None:
                self._authenticate()
            response = self._send("GET", path, params=params, headers={"X-API-KEY": self._key})
            if response.status_code in (401, 403) and not renewed:
                self._key, renewed = None, True  # keys last two hours
                continue
            return _body(response)

    def _authenticate(self) -> None:
        key = _body(self._send("POST", "/auth", json=self._credentials)).get("apiKey")
        if not isinstance(key, str) or not key:
            raise PluggyError("autenticação no Pluggy sem chave")
        self._key = key

    def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        if method != "GET" and (method, path) != ("POST", "/auth"):
            raise PluggyError("o cliente do Pluggy só lê")
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._http.request(method, path, **kwargs)
            except httpx.HTTPError as exc:
                if attempt >= RETRIES:
                    raise PluggyError(f"rede: {type(exc).__name__}") from None
                self._sleep(2.0**attempt)
                continue
            if response.status_code != 429 and response.status_code < 500:
                return response
            if attempt >= RETRIES:
                return response
            wait = response.headers.get("retry-after", "")
            self._sleep(min(float(wait), 30.0) if wait.isdigit() else 2.0**attempt)


def _body(response: httpx.Response) -> dict[str, Any]:
    if response.status_code != 200:
        raise PluggyError(f"Pluggy respondeu HTTP {response.status_code}")
    try:
        body = json.loads(response.text, parse_float=Decimal)  # amounts never become floats
    except ValueError:
        raise PluggyError("resposta inválida do Pluggy") from None
    if not isinstance(body, dict):
        raise PluggyError("resposta inválida do Pluggy")
    return body


def _results(body: dict[str, Any]) -> list[dict[str, Any]]:
    rows = body.get("results")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise PluggyError("leitura incompleta: resposta sem resultados")
    return rows
