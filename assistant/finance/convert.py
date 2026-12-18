"""From Pluggy's records to ledger cells. Pure, and strict: unknown shapes are refused."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from . import money
from .model import (
    BANK_PENDING,
    POSTED,
    FinanceError,
    add_months,
    bank_text,
    billed_day,
    card_dates,
    closings_by_month,
)

BANK_TZ = ZoneInfo("America/Sao_Paulo")  # the banks' calendar, whatever the vault's time zone
BILL_PAYMENT = "PAGAMENTO_FATURA"
PAYMENT_DAYS = 2  # a bill may list a payment a day or two away from its card record
OWN_ACCOUNT = "Mesma titularidade"
_CODE = re.compile(r"[A-Z0-9_]{1,60}")
_ID = re.compile(r"[A-Za-z0-9_-]{1,100}")


@dataclass(frozen=True)
class Incoming:
    external_id: str
    cells: dict[str, str]
    cents: int
    day: dt.date
    posted: dt.date
    bill: str | None


def short_hash(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:16]


def external_id(value: Any) -> str:
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise FinanceError("registro do banco sem id válido")
    return value


def bank_date(value: Any) -> dt.date:
    """Timestamps are UTC, except exact midnight, which is how date-only values arrive."""
    text = str(value or "")
    try:
        if len(text) == 10:
            return dt.date.fromisoformat(text)
        moment = dt.datetime.fromisoformat(text)
    except ValueError:
        raise FinanceError("data inválida vinda do banco") from None
    if moment.tzinfo is None or moment.time() == dt.time(0):
        return moment.date()
    return moment.astimezone(BANK_TZ).date()


def bank_time(value: Any) -> str:
    """ "HH:MM" in the banks' time zone, or nothing. Midnight, theirs or UTC's, is how
    date-only values arrive."""
    text = str(value or "")
    try:
        moment = dt.datetime.fromisoformat(text) if len(text) > 10 else None
    except ValueError:
        return ""
    if moment is None or moment.tzinfo is None or moment.time() == dt.time(0):
        return ""
    local = moment.astimezone(BANK_TZ).time()
    return "" if (local.hour, local.minute) == (0, 0) else f"{local:%H:%M}"


def digits(value: Any) -> str:
    return re.sub(r"[^0-9]", "", str(value or ""))


def transaction(
    raw: dict[str, Any],
    *,
    card: bool,
    account: dict[str, Any],
    bills: dict[str, dict[str, Any]],
    own_documents: set[str],
    stored_bills: dict[str, tuple[dt.date | None, dt.date]] | None = None,
    business_day: Callable[[dt.date], dt.date] | None = None,
) -> Incoming:
    external = external_id(raw.get("id"))
    meta = raw.get("creditCardMetadata") or {}
    posted = bank_date(raw.get("date"))
    currency = raw.get("currencyCode")
    if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
        raise FinanceError("moeda inválida vinda do banco")
    try:
        original = money.from_number(raw.get("amount"))
        if currency == "BRL":
            size = abs(original)
        elif raw.get("amountInAccountCurrency") is None:
            raise FinanceError("compra em moeda estrangeira sem valor em reais")
        else:
            size = abs(money.from_number(raw["amountInAccountCurrency"]))
    except money.MoneyError:
        raise FinanceError("valor inválido vindo do banco") from None
    if card:  # positive is a charge
        sign = -1 if original > 0 else 1
    elif raw.get("type") in ("DEBIT", "CREDIT"):  # on accounts, the type is the direction
        sign = -1 if raw["type"] == "DEBIT" else 1
    else:
        raise FinanceError("lançamento bancário sem direção")
    if raw.get("status") not in (None, "POSTED", "PENDING"):
        raise FinanceError("situação desconhecida vinda do banco")

    day, competence, number, count = posted, f"{posted:%Y-%m}", "", ""
    moment = raw.get("date")  # the timestamp of `day`
    if card:
        k, n = meta.get("installmentNumber"), meta.get("totalInstallments")
        if type(k) is int and type(n) is int and 1 <= k <= n <= 120:
            number, count = str(k), str(n)
            if meta.get("purchaseDate"):
                moment = meta["purchaseDate"]
                day = bank_date(moment)
                competence = add_months(f"{day:%Y-%m}", k - 1)

    closing, cash, bill_id = None, None if card else posted, None
    if card:
        bill_id = external_id(meta["billId"]) if meta.get("billId") else None
        known = {**(stored_bills or {}), **{k: _bill_dates(b) for k, b in bills.items()}}
        if bill_id in known:  # also one the bank no longer lists
            closing, cash = known[bill_id]
        else:
            closing, cash = card_dates(
                billed_day(day, posted, competence, number),
                account["closing_day"],
                account["due_day"],
                account["cycles"],
                business_day=business_day,
                closings=closings_by_month(known.values()),
            )

    provider, operation = raw.get("providerId"), raw.get("operationType")
    # Some banks send a bill payment with the type of a purchase, as a credit.
    if card and sign > 0 and operation == "PAGAMENTO" and _pays_a_bill(size, posted, bills):
        operation = BILL_PAYMENT
    description = bank_text(raw.get("description") or raw.get("descriptionRaw"))
    wording = bank_text(raw.get("descriptionRaw"))
    cells = {
        "id_externo": external,
        "id_banco": short_hash(str(provider)) if provider else "",
        "data": day.isoformat(),
        "hora": bank_time(moment),
        "competencia": competence,
        "fechamento": closing.isoformat() if closing else "",
        "data_caixa": cash.isoformat() if cash else "",
        # The bank's window goes by this date, which for installments may not be `data`.
        "data_banco": posted.isoformat() if posted != day else "",
        "valor": money.to_stored(sign * size),
        "moeda": currency,
        "valor_original": money.to_stored(sign * abs(original)) if currency != "BRL" else "",
        "saldo_apos": "" if card else _optional_amount(raw.get("balance")),
        "descricao": description,
        "descricao_banco": wording if wording != description else "",
        "contraparte": _counterparty(raw, sign, own_documents),
        "tipo_banco": _code(operation),
        "parcela": number,
        "parcelas": count,
        "fatura": bill_id or "",
        "status_banco": BANK_PENDING if raw.get("status") == "PENDING" else POSTED,
    }
    return Incoming(external, cells, sign * size, day, posted, bill_id)


def _bill_dates(bill: dict[str, Any]) -> tuple[dt.date | None, dt.date]:
    closing = bill.get("billClosingDate")
    return bank_date(closing) if closing else None, bank_date(bill.get("dueDate"))


def bill_facts(bill: dict[str, Any]) -> dict[str, str]:
    """The bank's own records of a bill's payments and charges, as JSON cells. A list with
    a bad entry is left out whole: part of a list would look like all of it.

    Charges are informational and may also be items: they never become transactions."""
    out = {}
    for column, key, read in (
        ("pagamentos", "payments", _payment),
        ("encargos", "financeCharges", _charge),
    ):
        try:
            found = [read(entry) for entry in bill.get(key) or []]
        except (AttributeError, TypeError, FinanceError, money.MoneyError):
            continue
        if found:
            found.sort(key=lambda fact: tuple(fact.items()))  # the bank's order isn't a change
            out[column] = json.dumps(found, ensure_ascii=False, separators=(",", ":"))
    return out


def _payment(entry: dict[str, Any]) -> dict[str, str]:
    fact = {
        "data": bank_date(entry.get("paymentDate")).isoformat(),
        "valor": _brl(entry),
        "modo": _code(entry.get("paymentMode")),
        "tipo": _code(entry.get("valueType")),
    }
    return {k: v for k, v in fact.items() if v}


def _charge(entry: dict[str, Any]) -> dict[str, str]:
    fact = {
        "tipo": _code(entry.get("type")),
        "valor": _brl(entry),
        "info": bank_text(entry.get("additionalInfo")),
    }
    return {k: v for k, v in fact.items() if v}


def _brl(entry: dict[str, Any]) -> str:
    if entry.get("currencyCode", "BRL") != "BRL":
        raise FinanceError("fato da fatura em outra moeda")
    return money.to_stored(money.from_number(entry.get("amount")))


def _code(value: Any) -> str:
    return value if isinstance(value, str) and _CODE.fullmatch(value) else ""


def _optional_amount(value: Any) -> str:
    try:
        return money.to_stored(money.from_number(value))
    except money.MoneyError:
        return ""  # not every bank sends it


def _counterparty(raw: dict[str, Any], sign: int, own_documents: set[str]) -> str:
    """A name, or that it's the owner's own account and at which bank. Never a document."""
    payment = raw.get("paymentData") or {}
    party = payment.get("receiver" if sign < 0 else "payer") or {}
    document = digits((party.get("documentNumber") or {}).get("value"))
    if document and document in own_documents:
        bank = digits(party.get("routingNumber"))
        if not bank and digits(party.get("routingNumberISPB")).zfill(8) == "00360305":
            bank = "104"  # this bank sometimes comes only by its ISPB
        return f"{OWN_ACCOUNT} (banco {bank.zfill(3)})" if 0 < len(bank) <= 3 else OWN_ACCOUNT
    return bank_text(party.get("name"))


def _pays_a_bill(size: int, posted: dt.date, bills: dict[str, dict[str, Any]]) -> bool:
    """Only with the bank's own record of that payment: without one, a credit stays a refund."""
    for bill in bills.values():
        for payment in bill.get("payments") or []:
            if not isinstance(payment, dict):
                continue
            try:
                amount = money.from_number(payment.get("amount"))
                day = bank_date(payment.get("paymentDate"))
            except (FinanceError, money.MoneyError):
                continue  # an optional fact: a bad one proves nothing
            if amount == size and abs((day - posted).days) <= PAYMENT_DAYS:
                return True
    return False
