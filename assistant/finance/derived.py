"""What a row's account, date and bill decide when it is read: space and card dates.

Nothing here is stored, so a change in an account note or in the holidays reaches every row.
"""

from __future__ import annotations

import datetime as dt
import json
from collections import defaultdict
from functools import cached_property
from typing import Any

from .links import Book
from .model import (
    Closings,
    FinanceError,
    account_version,
    billed_day,
    card_dates,
    closings_by_month,
    parse_date,
    space_of,
)

# A row replaced by its split. Parts of an undone split stay, as removed.
IS_SPLIT = (
    "EXISTS (SELECT 1 FROM finance_transactions c"
    " WHERE c.parent = t.id AND COALESCE(c.bank_status, '') != 'removido')"
)
# A row that counts: not removed, not replaced by its split, not part of a removed row.
LIVE = (
    "COALESCE(t.bank_status, '') != 'removido'"
    f" AND NOT {IS_SPLIT}"
    " AND NOT EXISTS (SELECT 1 FROM finance_transactions p"
    " WHERE p.id = t.parent AND p.bank_status = 'removido')"
)
# A row with what a link needs to know of it.
END = f"SELECT t.*, ({LIVE}) AS live, {IS_SPLIT} AS is_split FROM finance_transactions t"


def account_shown(row) -> dict[str, Any]:
    """An indexed account with its history read. None is an invalid list, [] no list."""
    out = dict(row)
    for key in ("cycles", "spaces"):
        found = json.loads(out[key]) if out[key] else []
        out[key] = None if found is None else [tuple(entry) for entry in found]
    out["version"] = account_version(out)
    return out


class Derived:
    """One reading of the index: make a new one for each request."""

    def __init__(self, db, holidays):
        self.db = db
        self.holidays = holidays
        found = db.query("SELECT * FROM finance_accounts")
        self.accounts = {r["id"]: account_shown(r) for r in found}

    @cached_property
    def bills(self) -> dict[tuple[str, str], tuple[dt.date | None, dt.date]]:
        out = {}
        for row in self.db.query(
            "SELECT account, external_id, closing, due FROM finance_bills"
            " WHERE external_id IS NOT NULL"
        ):
            try:
                closing = parse_date(row["closing"]) if row["closing"] else None
            except FinanceError:
                closing = None
            out[row["account"], row["external_id"]] = (closing, parse_date(row["due"]))
        return out

    @cached_property
    def closings(self) -> dict[str, Closings]:
        by_account = defaultdict(list)
        for (account, _), dates in self.bills.items():
            by_account[account].append(dates)
        return {account: closings_by_month(found) for account, found in by_account.items()}

    @cached_property
    def all_bills(self) -> dict[str, dict[str, Any]]:
        found = self.db.query("SELECT * FROM finance_bills ORDER BY due DESC, account, id")
        return {r["id"]: dict(r) for r in found}

    @cached_property
    def links(self) -> Book:
        # sorted, so that nothing depends on the order the files were read in
        linked = self.db.query(f"{END} WHERE t.link IS NOT NULL ORDER BY t.id")
        targets = {}
        if linked:
            found = self.db.query(
                f"{END} WHERE t.id IN (SELECT substr(link, instr(link, ':') + 1)"
                " FROM finance_transactions WHERE link IS NOT NULL)"
            )
            targets = {r["id"]: r for r in found}
        bills = self.all_bills if linked else {}
        return Book(linked, targets, bills, self.accounts, self.space)

    @cached_property
    def parents(self) -> dict[str, Any]:
        rows = self.db.query(
            "SELECT * FROM finance_transactions WHERE id IN"
            " (SELECT parent FROM finance_transactions WHERE parent IS NOT NULL)"
        )
        return {r["id"]: r for r in rows}

    def space(self, row) -> str:
        """The space a row counts in. Totals, lists, search and MCP all come through here."""
        return row["space_override"] or self.account_space(row)

    def account_space(self, row) -> str:
        account = self.accounts.get(row["account"])
        if account is None:
            return row["space"]  # what was stored when it had an account
        return space_of(row["date"], account["space"], account["spaces"])

    def estimate(
        self, account: dict[str, Any], day: dt.date
    ) -> tuple[dt.date | None, dt.date | None]:
        """(closing, due) of a purchase the bank hasn't put on a bill."""
        return card_dates(
            day,
            account["closing_day"],
            account["due_day"],
            account["cycles"],
            business_day=self.holidays.next_business_day,
            closings=self.closings.get(account["id"]),
        )

    def dates(self, row) -> dict[str, str]:
        """The card date cells as they are today. Empty: what is stored is all that is known."""
        account = self.accounts.get(row["account"])
        if account is None or account["kind"] != "cartao":
            return {}
        # A part is paid on the bill of the row it was split from.
        source = self.parents.get(row["parent"], row) if row["parent"] else row
        cells = json.loads(source["data"])
        if found := self.bills.get((source["account"], cells.get("fatura", ""))):
            closing, due = found  # the bank's dates always win
        else:
            try:
                bought = parse_date(source["date"])
                posted = parse_date(cells.get("data_banco") or source["date"])
                billed = billed_day(bought, posted, source["competence"], cells.get("parcela"))
            except ValueError:  # a hand edit: a date that doesn't exist
                return {}
            closing, due = self.estimate(account, billed)
            if closing is None:
                return {}
        return {
            "fechamento": closing.isoformat() if closing else "",
            "data_caixa": due.isoformat() if due else "",
        }
