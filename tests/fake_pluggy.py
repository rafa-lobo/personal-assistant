"""A fake Pluggy API. All data is invented."""

from __future__ import annotations

import json

import httpx

ITEM, BANK, CARD = "item-ficticio", "conta-ficticia", "cartao-ficticio-ext"
OWN_DOCUMENT = "000.000.000-00"


def txn(ident, amount, date, description="Loja Inventada", type_=None, **extra):
    return {
        "id": ident,
        "amount": amount,
        "date": f"{date}T15:00:00.000Z" if len(date) == 10 else date,
        "description": description,
        "currencyCode": "BRL",
        "status": "POSTED",
        "type": type_ or ("DEBIT" if amount < 0 else "CREDIT"),
        **extra,
    }


class FakePluggy:
    def __init__(self):
        self.item = {
            "id": ITEM,
            "status": "UPDATED",
            "executionStatus": "SUCCESS",
            "lastUpdatedAt": "2027-03-20T08:00:00Z",
        }
        self.accounts = [
            {
                "id": BANK,
                "type": "BANK",
                "name": "Conta Fictícia 12345678-9",
                "balance": 1000.10,
                "currencyCode": "BRL",
                "taxNumber": OWN_DOCUMENT,
            },
            {
                "id": CARD,
                "type": "CREDIT",
                "name": "Cartão Fictício",
                "balance": 300.00,
                "currencyCode": "BRL",
            },
        ]
        self.transactions = {BANK: [], CARD: []}
        self.bills = {CARD: []}
        self.page_size = 500
        self.fail: dict[str, list[int]] = {}  # path -> statuses to return first
        self.fail_after_first_page = False
        self.seen: list[tuple[str, str]] = []
        self.transport = httpx.MockTransport(self.handle)

    def refresh(self, stamp: str) -> None:
        self.item["lastUpdatedAt"] = stamp

    def handle(self, request: httpx.Request) -> httpx.Response:
        path, query = request.url.path, request.url.params
        assert request.url.host == "api.pluggy.ai"
        self.seen.append((request.method, path))
        if self.fail.get(path):
            return httpx.Response(self.fail[path].pop(0), headers={"retry-after": "0"})
        if path == "/auth" and request.method == "POST":
            return httpx.Response(200, json={"apiKey": "chave-ficticia"})
        assert request.method == "GET", "the client only reads"
        if request.headers.get("X-API-KEY") != "chave-ficticia":
            return httpx.Response(401)
        if path.startswith("/items/"):
            known = path == f"/items/{ITEM}"
            return httpx.Response(200 if known else 404, text=json.dumps(self.item))
        if path == "/accounts":
            return self._numbered(self.accounts, query)
        if path == "/bills":
            return self._numbered(self.bills.get(query["accountId"], []), query)
        if path == "/v2/transactions":
            assert "page" not in query, "v2 has cursors, not pages"
            rows = self.transactions.get(query["accountId"], [])
            start = int(query.get("after", 0))
            if start and self.fail_after_first_page:
                return httpx.Response(400)
            end = start + self.page_size
            following = None
            if end < len(rows):
                following = f"?accountId={query['accountId']}&after={end}"
            return httpx.Response(200, json={"results": rows[start:end], "next": following})
        return httpx.Response(404)

    def _numbered(self, rows, query) -> httpx.Response:
        size, page = max(1, self.page_size), int(query.get("page", 1))
        pages = max(1, -(-len(rows) // size))
        part = rows[(page - 1) * size : page * size]
        return httpx.Response(200, json={"results": part, "totalPages": pages})
