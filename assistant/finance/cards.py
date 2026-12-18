"""Card bills, derived when read: what is on each one, and whether it matches the bank.

Nothing here is stored except a difference the owner accepted. The app never makes up a
transaction to close a bill: what it can't explain stays visible.
"""

from __future__ import annotations

import datetime as dt
import json
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

from . import links, money
from .convert import BILL_PAYMENT
from .derived import LIVE, Derived
from .ledger import Ledger
from .model import FinanceError, add_months, day_in_month, parse_date, plain_text
from .service import FinanceService, decider

ROUNDING = 1  # cents
NEXT_BILL_DAYS = 45  # two bills further apart than this are not consecutive
LATE_SHOWN_DAYS = 10
NOTE_MAX = 200

OPEN, CLOSED, FUTURE = "aberta", "fechada", "futura"
MATCHES, ACCEPTED, DIFFERS = "confere", "aceita", "diferenca"
NO_PREVIOUS, NO_ITEMS = "sem_anterior", "sem_itens"
PAID, PART_PAID, DUE, LATE = "paga", "parcial", "a_vencer", "vencida"


@dataclass
class Bill:
    ref: str  # the bank's bill id, or "m-AAAA-MM-<card>" while the bank has none
    account: str
    closing: dt.date | None
    due: dt.date | None
    bank: int | None = None  # the bank's total, positive = owed
    rows: list[Any] = field(default_factory=list)
    planned: list[dict[str, Any]] = field(default_factory=list)  # installments not posted
    charges: list[dict[str, Any]] = field(default_factory=list)  # not among the items
    stage: str = CLOSED
    previous: int | None = None
    payments: list[dict[str, Any]] = field(default_factory=list)  # in this bill's cycle
    items: int = 0
    paid: int = 0  # of this bill, after it closed
    status: str = ""  # PAID, PART_PAID, DUE or LATE, once closed
    check: str = ""  # only of a closed bill the bank gave
    difference: int = 0
    accepted: dict[str, Any] | None = None
    linked: list[str] = field(default_factory=list)  # bank rows linked to pay it
    shifted: bool = False  # due at a month's end, moved into the next one by a holiday

    @property
    def charged(self) -> int:
        return sum(c["cents"] for c in self.charges)

    @property
    def total(self) -> int:
        return self.bank if self.bank is not None else self.items + self.charged

    @property
    def calculated(self) -> int:
        """previous + items + charges not among them - payments. Without the previous
        bill, only what is on this one."""
        if self.previous is None:
            return self.items + self.charged
        paid = sum(p["cents"] for p in self.payments)
        return self.previous + self.items + self.charged - paid

    @property
    def month(self) -> str:
        """The month it is called by: its due date's."""
        day = self.due or self.closing
        if not day:
            return ""
        month = f"{day:%Y-%m}"
        return add_months(month, -1) if self.shifted else month


def _date(value: object) -> dt.date | None:
    try:
        return parse_date(value)
    except FinanceError:
        return None


def statements(finance: FinanceService, derived: Derived | None = None) -> dict[str, list[Bill]]:
    """Every card's bills, oldest first. A row is on exactly one of them."""
    finance.require()
    derived = derived or finance._derived()
    today = finance.today()
    cards = {a for a, acc in derived.accounts.items() if acc["kind"] == "cartao"}
    rows: dict[str, list[Any]] = defaultdict(list)
    for row in finance.db.query(
        f"SELECT t.* FROM finance_transactions t WHERE {LIVE} ORDER BY t.date, t.id"
    ):
        if row["account"] in cards:
            rows[row["account"]].append(row)
    bank: dict[str, list[Any]] = defaultdict(list)
    for stored in derived.all_bills.values():
        if stored["account"] in cards and _date(stored["due"]):
            bank[stored["account"]].append(stored)
    return {
        account: _of_card(derived, account, rows[account], bank[account], today)
        for account in sorted(cards)
    }


def _of_card(derived, account: str, rows: list, stored: list, today: dt.date) -> list[Bill]:
    bills: dict[str, Bill] = {}
    by_external, by_closing, by_due = {}, {}, {}
    facts: list[dict[str, Any]] = []
    for found in stored:
        closing, due = _date(found["closing"]), _date(found["due"])
        bill = Bill(found["id"], account, closing or due - dt.timedelta(days=7), due)
        bill.bank = found["cents"]
        bill.accepted = json.loads(found["accepted"]) if found["accepted"] else None
        bill.charges = [_fact(c) for c in json.loads(found["charges"] or "[]")]
        facts += [_fact(p) for p in json.loads(found["payments"] or "[]")]
        bills[bill.ref] = bill
        if found["external_id"]:
            by_external[found["external_id"]] = bill
        if closing:
            by_closing[closing] = bill
        by_due[due] = bill

    def estimated(closing: dt.date, due: dt.date | None) -> Bill:
        if found := by_closing.get(closing) or (due and by_due.get(due)):
            return found
        ref = f"m-{closing:%Y-%m}-{account}"
        return bills.setdefault(ref, Bill(ref, account, closing, due))

    paid_rows: list[dict[str, Any]] = []
    for row in rows:
        cells = json.loads(row["data"])
        if cells.get("tipo_banco") == BILL_PAYMENT and row["cents"] > 0:
            when = _date(cells.get("data_banco")) or _date(row["date"])
            if when:
                paid_rows.append({"date": when, "cents": row["cents"], "row": row["id"]})
            continue
        # A part is on the bill of the row it was split from.
        source = derived.parents.get(row["parent"], row) if row["parent"] else row
        billed = by_external.get(json.loads(source["data"]).get("fatura", ""))
        if billed is None:
            dates = derived.dates(row)
            closing = _date(dates.get("fechamento"))
            if closing is None:
                continue  # without a cycle it can't be told: the statement still has it
            billed = estimated(closing, _date(dates.get("data_caixa")))
        billed.rows.append(row)

    _plan(derived, account, rows, today, estimated)
    out = sorted(bills.values(), key=lambda b: (b.closing or b.due, b.ref))
    _facts_as_payments(facts, rows)
    opened = False
    for index, bill in enumerate(out):
        if bill.closing and bill.closing > today:
            bill.stage, opened = (FUTURE, True) if opened else (OPEN, True)
        bill.items = -sum(r["cents"] for r in bill.rows) - sum(p["cents"] for p in bill.planned)
        items = sorted(-r["cents"] for r in bill.rows)
        extra = []
        for charge in bill.charges:  # one that is also an item is counted once
            if charge["cents"] in items:
                items.remove(charge["cents"])
            else:
                extra.append(charge)
        bill.charges = extra
        _reckon(bill, out[:index], paid_rows, facts)
        _status(derived, bill, out[index + 1 :], paid_rows, facts, today)
        bill.shifted = _shifted(derived.accounts[account], bill)
    return out


def _shifted(account: dict[str, Any], bill: Bill) -> bool:
    """A bill due at a month's end keeps that month's name when a weekend or holiday moves
    it into the next: otherwise two bills would share a name."""
    if not bill.closing or not bill.due or bill.due.day > 6:
        return False
    due_day = account["due_day"]
    for since, _, cycle_due in account["cycles"] or ():
        if since <= f"{bill.closing:%Y-%m}":
            due_day = cycle_due
    return bool(due_day and due_day >= 25)


def _fact(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "date": _date(entry.get("data")),
        "cents": money.parse_stored(entry.get("valor") or "0"),
        "type": entry.get("tipo") or "",
        "info": entry.get("info") or "",
    }


def _facts_as_payments(facts: list[dict[str, Any]], rows: list) -> None:
    """The bank's records of payments, each once, without those already among the rows as
    a credit of the same amount around the same day."""
    credits = [(r["cents"], _date(r["date"])) for r in rows if r["cents"] > 0]
    seen, out = set(), []
    for fact in facts:
        key = (fact["date"], fact["cents"], fact["type"])
        if not fact["date"] or key in seen:
            continue
        seen.add(key)
        if any(c == fact["cents"] and d and abs((d - fact["date"]).days) <= 4 for c, d in credits):
            continue
        out.append(fact)
    facts[:] = out


def _within(found: list[dict[str, Any]], since: dt.date, until: dt.date) -> list[dict[str, Any]]:
    return [p for p in found if p["date"] and since <= p["date"] < until]


def _reckon(bill: Bill, before: list, paid_rows, facts) -> None:
    if bill.bank is None or bill.stage != CLOSED or not bill.closing:
        return
    previous = next((b for b in reversed(before) if b.bank is not None), None)
    if previous and (bill.closing - previous.closing).days <= NEXT_BILL_DAYS:
        bill.previous = previous.bank
        bill.payments = _within(paid_rows + facts, previous.closing, bill.closing)
    bill.difference = bill.bank - bill.calculated
    if not bill.rows:
        bill.check = NO_ITEMS
    elif abs(bill.difference) <= ROUNDING:
        bill.check = MATCHES
    elif bill.accepted and bill.accepted.get("difference") == bill.difference:
        bill.check = ACCEPTED
    else:
        bill.check = NO_PREVIOUS if bill.previous is None else DIFFERS


def _status(derived, bill: Bill, after: list, paid_rows, facts, today: dt.date) -> None:
    """Paid by what the card received until the next one closed, or by the linked rows."""
    found = derived.links.payments(bill.ref)
    bill.linked = [f.row["id"] for f in found]
    if bill.stage != CLOSED or not bill.closing:
        return
    if bill.total <= 0:
        bill.status = PAID  # nothing to pay
        return
    following = next((b.closing for b in after if b.closing), None)
    past = following and following <= today
    end = following if past else today + dt.timedelta(days=1)
    received = _within(paid_rows + facts, bill.closing, end)
    bill.paid = max(sum(p["cents"] for p in received), -sum(f.row["cents"] for f in found))
    if bill.paid >= bill.total - ROUNDING:
        bill.status = PAID
    elif bill.due and bill.due < today:
        bill.status = LATE
    else:
        bill.status = PART_PAID if bill.paid else DUE


def _month(row) -> int:
    year, month = row["competence"].split("-")
    return int(year) * 12 + int(month)


def _chains(derived, rows: list) -> list[tuple[int, dict[int, Any]]]:
    """(count, {number: row}) of each installment purchase posted. Twin purchases are a
    chain each. The bank may or may not date every installment by the purchase, so they
    are matched by the month each one counts in."""
    found: dict[tuple, list[tuple[int, Any]]] = defaultdict(list)
    seen = set()
    for row in rows:
        # A split changes how a row counts, not what the bank is still to post.
        row = derived.parents.get(row["parent"], row) if row["parent"] else row
        key, number = links.purchase_of(row)
        if key and number.isdecimal() and row["id"] not in seen:
            seen.add(row["id"])
            found[key[2:]].append((int(number), row))
    out = []
    for (count, *_), numbered in found.items():
        chains: list[dict[int, Any]] = []
        for number, row in sorted(numbered, key=lambda n: (n[0], _month(n[1]))):
            fits = []
            for i, chain in enumerate(chains):
                last = max(chain)
                off = abs(_month(row) - _month(chain[last]) - (number - last))
                # Installments of one purchase differ by the cents of the division.
                gap = abs(chain[last]["cents"] - row["cents"])
                if number not in chain and off <= 1 and gap <= int(count):
                    fits.append((off, gap, i))
            if fits:
                chains[min(fits)[2]][number] = row
            else:
                chains.append({number: row})
        out += [(int(count), chain) for chain in chains]
    return out


def _plan(derived, account: str, rows: list, today: dt.date, estimated) -> None:
    """Installments still to come that the bank hasn't posted. Only after the last one it
    did post, so an old gap is never filled in."""
    info = derived.accounts[account]
    since = today - dt.timedelta(days=LATE_SHOWN_DAYS)
    for count, chain in _chains(derived, rows):
        last = max(chain)
        row = chain[last]
        bought = _date(row["date"])
        if not bought:
            continue
        for number in range(last + 1, count + 1):
            month = add_months(row["competence"], number - last)
            closing, due = derived.estimate(info, day_in_month(month, bought.day))
            # One just closed still owes them, while the bank hasn't given the bill.
            if not closing or (closing <= today and (not due or due < since)):
                continue
            bill = estimated(closing, due)
            if bill.bank is None:  # the bank's own bill says what is on it
                bill.planned.append(
                    {"cents": row["cents"], "number": number, "count": count, "row": row}
                )


def find(finance: FinanceService, ref: str, account: str = "") -> Bill:
    for card, bills in statements(finance).items():
        for bill in bills:
            if bill.ref == ref and account in ("", card):
                return bill
    raise FinanceError("fatura não encontrada")


def next_bill(finance: FinanceService, derived: Derived | None = None) -> Bill | None:
    """What is to be paid next: a closed bill still unpaid, else the open one."""
    derived = derived or finance._derived()
    today = finance.today()
    since = today - dt.timedelta(days=LATE_SHOWN_DAYS)
    every = [
        b
        for account, bills in statements(finance, derived).items()
        if derived.accounts[account]["active"]
        for b in bills
        if b.due and b.total > 0
    ]
    unpaid = [b for b in every if b.status in (DUE, PART_PAID, LATE) and b.due >= since]
    coming = unpaid or [b for b in every if b.stage == OPEN and b.due >= today]
    return min(coming, key=lambda b: (b.due, b.account), default=None)


def accept(
    finance: FinanceService,
    ref: str,
    difference: str,
    note: str = "",
    *,
    who: str,
    approval: str | None = None,
    undo: bool = False,
) -> Bill:
    """The owner knows why a bill doesn't match. It holds while the difference is the one
    shown: if the numbers change, it shows again."""
    finance.require()
    words = decider(who, approval)
    note = plain_text(note, NOTE_MAX)
    with finance.lock:
        bill = find(finance, ref)
        if money.to_stored(bill.difference) != difference:
            raise FinanceError("a fatura mudou desde que foi exibida; confira de novo")
        if undo:
            if not bill.accepted:
                raise FinanceError("esta fatura não tem diferença aceita")
        elif bill.check not in (DIFFERS, NO_PREVIOUS):
            raise FinanceError("esta fatura não tem diferença a aceitar")
        elif not note:
            raise FinanceError("escreva o motivo da diferença")
        cells = {
            "aceite_diferenca": "" if undo else difference,
            "aceite_nota": "" if undo else note,
            "aceite_por": "" if undo else who,
            "aceite_em": "" if undo else finance.stamp(),
            "aceite_aprovacao": "" if undo else words,
        }
        path = finance.db.query_one("SELECT path FROM finance_bills WHERE id = ?", (ref,))["path"]

        def change(ledger: Ledger) -> None:
            ledger.update(ref, cells)

        finance.edit_csv(path, change, who=who, action="finance_bill")
        return find(finance, ref)
