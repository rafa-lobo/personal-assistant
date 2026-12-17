"""One purchase in installments is one thing to review. Pure, and it never guesses:
anything ambiguous stays as separate rows."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from . import suggest
from .model import DOUBT

# Banks put the cents left over from the division on one installment.
TOLERANCE = 100


def _key(row: dict[str, Any]) -> tuple | None:
    number, count = row.get("parcela") or "", row.get("parcelas") or ""
    if not (number.isdecimal() and count.isdecimal() and int(count) > 1):
        return None
    if row.get("alerta") or row["estado"] == DOUBT:
        return None  # decided alone
    description = suggest.words(row.get("descricao"))
    if not description:
        return None
    return (
        row["conta"],
        row["data"],
        count,
        description,
        row.get("contraparte") or "",
        row["centavos"] > 0,
        row["estado"],
        row.get("categoria") or "",
    )


def purchases(rows: Iterable[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """The rows as purchases, each where its first row was, installments in order."""
    rows = list(rows)
    together: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if key := _key(row):
            together[key].append(row)
    for key, found in list(together.items()):
        amounts = [r["centavos"] for r in found]
        repeated = len({r["parcela"] for r in found}) < len(found)  # two equal purchases
        if repeated or max(amounts) - min(amounts) > TOLERANCE:
            del together[key]
    out, placed = [], set()
    for row in rows:
        key = _key(row)
        if key not in together:
            out.append([row])
        elif key not in placed:
            placed.add(key)
            out.append(sorted(together[key], key=lambda r: int(r["parcela"])))
    return out
