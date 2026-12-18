"""What the finance screens show: marks, labels, day groups. No storage, no writes."""

from __future__ import annotations

import datetime as dt
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode

from ..finance import looks
from ..finance.model import BANK_PENDING
from .formatting import MONTHS, MONTHS_LONG, WEEKDAYS, WEEKDAYS_LONG

_LISTS = re.compile(r"/financas(?:/revisar|/cartoes/[a-z0-9.-]+)?")


def amount(cents: int) -> str:
    """The short form for lists: a real minus, a plus for money in, no currency."""
    units, rest = divmod(abs(cents), 100)
    sign = "−" if cents < 0 else "+" if cents > 0 else ""
    grouped = f"{units:,}".replace(",", ".")
    return f"{sign}{grouped},{rest:02d}"


def day_label(value: str, today: dt.date | None = None) -> str:
    day = dt.date.fromisoformat(value)
    year = f" {day.year}" if today and day.year != today.year else ""
    return f"{WEEKDAYS[day.weekday()].capitalize()}, {day.day} {MONTHS[day.month - 1]}{year}"


def full_day(value: str) -> str:
    day = dt.date.fromisoformat(value)
    weekday = WEEKDAYS_LONG[day.weekday()].capitalize()
    return f"{weekday}, {day.day} {MONTHS[day.month - 1]} {day.year}"


def bill_label(bill: Any, today: dt.date) -> str:
    """A bill goes by the month it is due."""
    if not bill.month:
        return "Fatura"
    year, number = int(bill.month[:4]), int(bill.month[5:7])
    other = "" if year == today.year else f" de {year}"
    return f"Fatura de {MONTHS_LONG[number - 1]}{other}"


def local_list(url: str | None) -> str | None:
    """A finance list to go back to, rebuilt from its parts, or None for anything else."""
    path, _, query = (url or "").partition("#")[0].partition("?")
    if not _LISTS.fullmatch(path):
        return None
    pairs = [(k, v) for k, v in parse_qsl(query) if v and k != "msg"]
    return f"{path}?{urlencode(pairs)}" if pairs else path


def open_bill(row: dict[str, Any], account_kind: str | None, today: dt.date) -> str:
    """What the clock of a card row pending at the bank says, or "" for no clock."""
    if account_kind != "cartao" or row.get("status_banco") != BANK_PENDING:
        return ""
    if row.get("parcelas") and row["competencia"] > f"{today:%Y-%m}":
        return "parcela futura"
    return "fatura aberta"


def accounts_shown(accounts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        account["id"]: {
            "name": account["name"],
            "kind": account["kind"],
            "initials": looks.initials(account),
            "logo": looks.picture(looks.account_logo(account)),
            "automatic": looks.picture(looks.account_logo({**account, "logo": None})),
            "chosen": looks.chosen_logo(account),
        }
        for account in accounts
    }


def categories_shown(categories: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    return {
        c["id"]: {
            "label": c["label"],
            "grp": c["grp"],
            "nature": c["nature"],
            "icon": looks.category_icon(c),
        }
        for c in categories
    }


def purchase_shown(found: list[dict[str, Any]]) -> dict[str, Any]:
    """One purchase, which may be several installments."""
    return {
        "row": found[0],
        # In installments the first one still at the bank says which clock it is.
        "at_bank": next((r for r in found if r.get("status_banco") == BANK_PENDING), found[0]),
        "count": len(found),
        "cents": sum(r["centavos"] for r in found),
        "each": amount(abs(found[0]["centavos"])).lstrip("+"),
    }


def statement(
    page: dict[str, Any], month: str, categories: dict[str, dict[str, str]]
) -> list[dict[str, Any]]:
    """The page's rows by day, then installments of earlier purchases.

    A day's total leaves transfers out, and is missing when the page cuts the day."""
    days: dict[str, dict[str, Any]] = {}
    earlier: list[dict[str, Any]] = []
    for row in page["items"]:
        if row.get("parcelas") and row["data"][:7] < month:
            earlier.append(row)
        else:
            days.setdefault(row["data"], {"day": row["data"], "rows": []})["rows"].append(row)
    groups = list(days.values())
    if earlier:
        groups.append({"day": None, "rows": earlier})
    for group in groups:
        counted = [
            r["centavos"]
            for r in group["rows"]
            if categories.get(r.get("categoria"), {}).get("nature") != "movimentacao"
        ]
        group["total"] = sum(counted) if counted else None
    if groups and page["offset"]:
        groups[0]["total"] = None
    if groups and page["offset"] + len(page["items"]) < page["total"]:
        groups[-1]["total"] = None
    return groups
