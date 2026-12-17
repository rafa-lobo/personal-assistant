"""From Pluggy's records to ledger cells. Pure, and strict: unknown shapes are refused."""

from __future__ import annotations

import datetime as dt
import hashlib
import re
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
    card_dates,
    day_in_month,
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


def digits(value: Any) -> str:
    return re.sub(r"[^0-9]", "", str(value or ""))


def transaction(
    raw: dict[str, Any],
    *,
    card: bool,
    account: dict[str, Any],
    bills: dict[str, dict[str, Any]],
    own_documents: set[str],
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
    if card:
        k, n = meta.get("installmentNumber"), meta.get("totalInstallments")
        if type(k) is int and type(n) is int and 1 <= k <= n <= 120:
            number, count = str(k), str(n)
            if meta.get("purchaseDate"):
                day = bank_date(meta["purchaseDate"])
                competence = add_months(f"{day:%Y-%m}", k - 1)

    closing, cash, bill_id = None, None if card else posted, None
    if card:
        bill_id = external_id(meta["billId"]) if meta.get("billId") else None
        if bill_id in bills:
            bill = bills[bill_id]
            cash = bank_date(bill.get("dueDate"))
            if bill.get("billClosingDate"):
                closing = bank_date(bill["billClosingDate"])
        else:
            billed = day_in_month(competence, day.day) if number else posted
            closing, cash = card_dates(billed, account["closing_day"], account["due_day"])

    provider, operation = raw.get("providerId"), raw.get("operationType")
    # Some banks send a bill payment with the type of a purchase, as a credit.
    if card and sign > 0 and operation == "PAGAMENTO" and _pays_a_bill(size, posted, bills):
        operation = BILL_PAYMENT
    cells = {
        "id_externo": external,
        "id_banco": short_hash(str(provider)) if provider else "",
        "data": day.isoformat(),
        "competencia": competence,
        "fechamento": closing.isoformat() if closing else "",
        "data_caixa": cash.isoformat() if cash else "",
        "valor": money.to_stored(sign * size),
        "moeda": currency,
        "valor_original": money.to_stored(sign * abs(original)) if currency != "BRL" else "",
        "descricao": bank_text(raw.get("description") or raw.get("descriptionRaw")),
        "contraparte": _counterparty(raw, sign, own_documents),
        "tipo_banco": operation
        if isinstance(operation, str) and _CODE.fullmatch(operation)
        else "",
        "parcela": number,
        "parcelas": count,
        "fatura": bill_id or "",
        "status_banco": BANK_PENDING if raw.get("status") == "PENDING" else POSTED,
    }
    return Incoming(external, cells, sign * size, day, posted, bill_id)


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
