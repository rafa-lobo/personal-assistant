"""Links suggested by rule. Pure, never stored, and it never picks: several options ask."""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from collections.abc import Iterable
from typing import Any, NamedTuple

from . import suggest
from .convert import BILL_PAYMENT, OWN_ACCOUNT
from .links import PAYMENT, REFUND, TRANSFER
from .model import BANK_PENDING, CONFIRMED, TRANSFER_TYPES, FinanceError, parse_date

TRANSFER_DAYS = 3
REFUND_DAYS = 90
# How far from an open row the other side of any rule can be, for SQLite's date().
AROUND = (f"-{REFUND_DAYS} days", f"+{TRANSFER_DAYS} days")
BILL_OPEN_DAYS = 20  # when the bank didn't say the closing
BILL_LATE_DAYS = 5
_WORDS = """cancelada cancelado cancelamento da devolucao devolvida devolvido estornada
estornado estorno reversao"""
_REFUND_WORDS = frozenset(_WORDS.split())


class Found(NamedTuple):
    kind: str
    row: str
    target: str


def usable(row: dict[str, Any]) -> bool:
    """A row a rule may point from or at."""
    return not (row.get("alerta") or row.get("vinculo") or row.get("status_banco") == BANK_PENDING)


def _day(value: object) -> dt.date | None:
    try:
        return parse_date(value)
    except FinanceError:
        return None


def _decided_otherwise(row: dict[str, Any], movements: set[str]) -> bool:
    return row["estado"] == CONFIRMED and row.get("categoria") not in movements


def _party(row: dict[str, Any]) -> str:
    return str(row.get("contraparte") or "")


def _own(out: dict[str, Any], into: dict[str, Any]) -> bool:
    if any(_party(r).startswith(OWN_ACCOUNT) for r in (out, into)):
        return True
    return all(
        not _party(r) and (not r.get("tipo_banco") or r["tipo_banco"] in TRANSFER_TYPES)
        for r in (out, into)
    )


def transfers(rows: list[dict[str, Any]], cards: set[str], movements: set[str]) -> Iterable[Found]:
    coming = defaultdict(list)
    for row in rows:
        if row["centavos"] <= 0 or row["conta"] in cards:
            continue
        if not _decided_otherwise(row, movements) and (got := _day(row["data"])):
            coming[row["centavos"]].append((row, got))
    for out in rows:
        if out["centavos"] >= 0 or out["conta"] in cards or _decided_otherwise(out, movements):
            continue
        candidates = coming.get(-out["centavos"])
        if not candidates or not (sent := _day(out["data"])):
            continue
        for into, got in candidates:
            if out["conta"] == into["conta"] or out["espaco"] != into["espaco"]:
                continue
            if out["estado"] == CONFIRMED and into["estado"] == CONFIRMED:
                continue
            if abs((got - sent).days) <= TRANSFER_DAYS and _own(out, into):
                yield Found(TRANSFER, out["id"], into["id"])


def _named(row: dict[str, Any]) -> bool:
    """It names someone else."""
    party = _party(row)
    return bool(party) and not party.startswith(OWN_ACCOUNT)


def _unrivalled(candidates: dict[str, set[str]]) -> set[str]:
    """Of {row: what it could be}, the rows that can all have one each. Where several
    compete for fewer, none is picked."""
    out = set()
    for row, mine in candidates.items():
        rivals = [other for other in candidates.values() if other & mine]
        if len(rivals) <= len(set().union(*rivals)):
            out.add(row)
    return out


def contributions(
    rows: list[dict[str, Any]], bills: list[dict[str, Any]], cards: set[str]
) -> dict[str, str]:
    """{row id: the space it goes to} of money leaving one space for another: a transfer
    into an account of that space, or the payment of one of its cards' bills. `rows` carry
    the space they count in and `bills` their card's."""
    coming = defaultdict(list)
    for row in rows:
        if row["centavos"] > 0 and row["conta"] not in cards and (got := _day(row["data"])):
            coming[row["centavos"]].append((row, got))
    owed = defaultdict(list)
    for bill in bills:
        owed[bill["left"]].append(bill)
    moved: dict[str, set[str]] = {}
    paying: dict[str, set[str]] = {}
    goes: dict[str, str] = {}  # what a candidate is, to its space
    left = {}
    for row in rows:
        if row["centavos"] >= 0 or row["conta"] in cards or not (sent := _day(row["data"])):
            continue
        left[row["id"]] = row["espaco"]
        if not _named(row):
            for into, got in coming.get(-row["centavos"], ()):
                if (
                    into["conta"] != row["conta"]
                    and abs((got - sent).days) <= TRANSFER_DAYS
                    and not _named(into)
                    and _own(row, into)
                ):
                    moved.setdefault(row["id"], set()).add(into["id"])
                    goes[into["id"]] = into["espaco"]
        if row.get("tipo_banco") == "CARTAO":
            continue
        for bill in owed.get(-row["centavos"], ()):
            due = _day(bill["due"])
            if not due:
                continue
            first = _day(bill["closing"]) or due - dt.timedelta(days=BILL_OPEN_DAYS)
            if first <= sent <= due + dt.timedelta(days=BILL_LATE_DAYS):
                paying.setdefault(row["id"], set()).add(bill["id"])
                goes[bill["id"]] = bill["space"]
    out = {}
    for candidates in (moved, paying):
        for row in _unrivalled(candidates):
            spaces = {goes[c] for c in candidates[row]}
            if len(spaces) == 1 and (space := spaces.pop()) != left[row]:
                out[row] = space
    return out


def payments(
    rows: list[dict[str, Any]], bills: list[dict[str, Any]], cards: set[str], movements: set[str]
) -> Iterable[Found]:
    """`bills` carry what is left to pay. Only that exact amount is suggested."""
    owed = defaultdict(list)
    for bill in bills:
        if bill["left"] > 0:
            owed[bill["left"]].append(bill)
    for row in rows:
        if row["conta"] in cards or row.get("tipo_banco") == "CARTAO":
            continue
        if _decided_otherwise(row, movements) or not (paid := _day(row["data"])):
            continue
        for bill in owed.get(-row["centavos"], ()):
            due = _day(bill["due"])
            if not due:
                continue
            first = _day(bill["closing"]) or due - dt.timedelta(days=BILL_OPEN_DAYS)
            if first <= paid <= due + dt.timedelta(days=BILL_LATE_DAYS):
                yield Found(PAYMENT, row["id"], bill["id"])


def _merchant(row: dict[str, Any]) -> frozenset[str]:
    said = set(suggest.words(row.get("descricao")).split())
    return frozenset(said - suggest.GENERIC - _REFUND_WORDS)


def refunds(rows: list[dict[str, Any]], movements: set[str]) -> Iterable[Found]:
    spent = defaultdict(list)
    merchants: dict[str, frozenset[str]] = {}  # read once: this runs on every finance page
    for row in rows:
        if row["centavos"] >= 0 or not (day := _day(row["data"])):
            continue
        if row["estado"] != CONFIRMED or row.get("categoria") not in movements:
            spent[row["conta"], -row["centavos"]].append((row, day))
    for back in rows:
        if back["centavos"] <= 0 or back["estado"] == CONFIRMED:
            continue
        party = _party(back)
        if back.get("tipo_banco") == BILL_PAYMENT or party.startswith(OWN_ACCOUNT):
            continue
        candidates = spent.get((back["conta"], back["centavos"]))
        if not candidates or not (got := _day(back["data"])):
            continue
        said = _merchant(back)
        # The installments of one purchase are one option.
        seen: dict[tuple, dict[str, Any]] = {}
        for bought, day in candidates:
            if not 0 <= (got - day).days <= REFUND_DAYS:
                continue
            if bought["id"] not in merchants:
                merchants[bought["id"]] = _merchant(bought)
            same = (said and said == merchants[bought["id"]]) or (party and party == _party(bought))
            if not same:
                continue
            count = bought.get("parcelas")
            key = (bought["data"], count) if count else (bought["id"],)
            if key not in seen or bought["id"] < seen[key]["id"]:
                seen[key] = bought
        for bought in seen.values():
            yield Found(REFUND, back["id"], bought["id"])
