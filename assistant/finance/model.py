"""Finance vocabulary and rules that need neither storage nor database."""

from __future__ import annotations

import calendar
import datetime as dt
import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from typing import Any

from . import money

ACCOUNT_KINDS = {
    "corrente": "Conta corrente",
    "cartao": "Cartão de crédito",
    "poupanca": "Poupança",
    "investimento": "Investimento",
    "dinheiro": "Dinheiro",
}
# The statement's two sides. Whatever isn't a credit card is "conta", so they add up to all.
ACCOUNT_SIDES = {"conta": "Conta", "credito": "Crédito"}
NATURES = {
    "despesa": "Despesa",
    "receita": "Receita",
    "divida": "Dívida ou imposto",
    "movimentacao": "Movimentação",
}
PENDING, SUGGESTED, DOUBT, CONFIRMED = "pendente", "sugerida", "duvida", "confirmada"
STATES = {
    PENDING: "Pendente",
    SUGGESTED: "Sugerida",
    DOUBT: "Dúvida",
    CONFIRMED: "Confirmada",
}
POSTED, BANK_PENDING, REMOVED = "efetivado", "pendente", "removido"
HISTORY = "historico"
# Bank operations where the counterparty, not the wording, says who it was.
TRANSFER_TYPES = frozenset({"PIX", "TED", "DOC", "TRANSFERENCIA_MESMA_INSTITUICAO"})
DEFAULT_SPACE = "pessoal"
TEXT_MAX = 140

BALANCE_COLUMNS = ("id", "conta", "data", "valor", "origem")
BILL_COLUMNS = ("id", "conta", "id_externo", "vencimento", "fechamento", "valor")
SOURCE_COLUMNS = ("id", "conta", "item", "desde", "ativa", "aprovado_por", "aprovado_em")

SLUG = re.compile(r"[a-z0-9]+(?:[.-][a-z0-9]+)*")
MONTH = re.compile(r"\d{4}-(0[1-9]|1[0-2])")
# Per month, the (closing, due) pairs the bank gave.
Closings = dict[str, list[tuple[dt.date, dt.date]]]
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DOCUMENT = re.compile(
    r"[\d*•xX]{2}\.?[\d*•xX]{3}\.?[\d*•xX]{3}/[\d*•xX]{4}-?[\d*•xX]{2}"  # CNPJ
    r"|[\d*•]{3}\.[\d*•]{3}\.[\d*•]{3}-[\d*•]{2}"  # CPF
    r"|(?<!\d)\d{4}[ -]\d{4}[ -]\d{4}[ -]\d{4}(?!\d)"  # card number
    r"|\d{7,}(?:-\d)?"  # any other long number: account, document, card
)


class FinanceError(ValueError):
    """Expected failure, with a message for the person or the AI."""


def parse_date(value: object, name: str = "data") -> dt.date:
    text = str(value or "")
    try:
        if _DATE.fullmatch(text):
            return dt.date.fromisoformat(text)
    except ValueError:
        pass
    raise FinanceError(f"{name} inválida: use AAAA-MM-DD")


def parse_month(value: object, name: str = "mes") -> str:
    text = str(value or "")
    if not MONTH.fullmatch(text):
        raise FinanceError(f"{name} inválido: use AAAA-MM")
    return text


def add_months(month: str, n: int) -> str:
    year, number = divmod(int(month[:4]) * 12 + int(month[5:7]) - 1 + n, 12)
    return f"{year:04d}-{number + 1:02d}"


def day_in_month(month: str, day: int) -> dt.date:
    year, number = int(month[:4]), int(month[5:7])
    return dt.date(year, number, min(day, calendar.monthrange(year, number)[1]))


def billed_day(day: dt.date, posted: dt.date, competence: str, installment: object) -> dt.date:
    """The day that places a card row on a bill: for installment k, in its own month."""
    return day_in_month(competence, day.day) if installment else posted


def closings_by_month(bills: Iterable[tuple[dt.date | None, dt.date]]) -> Closings:
    out: Closings = defaultdict(list)
    for closing, due in bills:
        if closing:
            out[f"{closing:%Y-%m}"].append((closing, due))
    return {month: sorted(found) for month, found in out.items()}


def card_dates(
    day: dt.date,
    closing_day: int | None,
    due_day: int | None,
    cycles: Sequence[tuple[str, int, int]] | None = (),
    *,
    business_day: Callable[[dt.date], dt.date] | None = None,
    closings: Closings | None = None,
) -> tuple[dt.date | None, dt.date | None]:
    """(closing, due) of the bill a purchase falls on: the first closing after its day:
    what is bought on the day a bill closes is on the next one.

    Each month has the closing of the cycle in force in that month, so a change leaves no
    day between two bills or in both. `closing_day` and `due_day` apply before the first
    cycle. A month the bank gave a closing for has the bank's. cycles=None: invalid, so
    nothing is known."""
    if cycles is None or day.year >= dt.MAXYEAR:
        return None, None
    first = f"{day:%Y-%m}"
    for month in (first, add_months(first, 1)):
        if given := (closings or {}).get(month):
            if found := next(((c, due) for c, due in given if c > day), None):
                return found
            continue
        closes, pays = closing_day, due_day
        for since, cycle_closing, cycle_due in cycles:  # oldest first
            if since <= month:
                closes, pays = cycle_closing, cycle_due
        if not closes:
            return None, None  # it can't be told whether this month's bill took the day
        closing = day_in_month(month, closes)
        if closing <= day:
            continue
        if not pays:
            return closing, None
        due = day_in_month(month, pays)
        if due <= closing:
            due = day_in_month(add_months(month, 1), pays)
        return closing, business_day(due) if business_day else due
    return None, None


def space_of(day: str, base: str, changes: Iterable[tuple[str, str]] | None) -> str:
    """An account's space on a day: `base`, then each change from its date on."""
    space = base
    for since, changed in changes or ():  # oldest first
        if since <= day:
            space = changed
    return space


def cycle_month(value: object) -> str:
    """`desde` of a cycle: a month, or a date in it."""
    text = str(value or "")
    if MONTH.fullmatch(text):
        return text
    try:
        return f"{parse_date(text):%Y-%m}"
    except FinanceError:
        raise FinanceError("desde inválido: use AAAA-MM") from None


def account_history(fm: dict[str, Any]) -> dict[str, Any]:
    """The part of an account note that decides dates and spaces, as it is indexed."""
    errors = []
    try:
        cycles = _dated(fm.get("ciclos"), _cycle)
    except FinanceError as exc:
        cycles = None
        errors.append(f"'ciclos' inválido, sem datas de fatura: {exc}")
    try:
        spaces = _dated(fm.get("espacos"), _space_change)
    except FinanceError as exc:
        spaces = None
        errors.append(f"'espacos' inválido, vale só 'espaco': {exc}")
    return {
        "kind": fm.get("tipo_conta"),
        "space": str(fm.get("espaco") or DEFAULT_SPACE),
        "closing_day": fm.get("fechamento"),
        "due_day": fm.get("vencimento"),
        "cycles": cycles,
        "spaces": spaces,
        "history_error": "; ".join(errors) or None,
    }


def account_version(account: dict[str, Any]) -> str:
    """Changes with what decides an account's dates and spaces, so a stale change is refused."""
    keys = ("kind", "space", "closing_day", "due_day", "cycles", "spaces")
    decides = json.dumps([account[key] for key in keys])
    return hashlib.sha256(decides.encode()).hexdigest()[:12]


def _dated(value: object, read: Callable[[dict[str, Any]], tuple]) -> list[tuple]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(entry, dict) for entry in value):
        raise FinanceError("use uma lista de itens")
    found = sorted(read(entry) for entry in value)
    if len({entry[0] for entry in found}) < len(found):
        raise FinanceError("'desde' repetido")
    return found


def _cycle(entry: dict[str, Any]) -> tuple[str, int, int]:
    since = cycle_month(entry.get("desde"))
    closing, due = entry.get("fechamento"), entry.get("vencimento")
    if not all(type(day) is int and 1 <= day <= 31 for day in (closing, due)):
        raise FinanceError("fechamento e vencimento devem ser dias de 1 a 31")
    return since, closing, due


def _space_change(entry: dict[str, Any]) -> tuple[str, str]:
    since = parse_date(entry.get("desde"), "desde").isoformat()
    space = str(entry.get("espaco") or "")
    if not SLUG.fullmatch(space):
        raise FinanceError("espaco deve usar letras minúsculas, números e hífen")
    return since, space


def plain_text(value: object, limit: int = TEXT_MAX) -> str:
    """One line without control or invisible characters, safe as a spreadsheet cell."""
    text = unicodedata.normalize("NFC", str(value or ""))
    text = "".join(" " if unicodedata.category(c).startswith("C") else c for c in text)
    return " ".join(text.split()).lstrip("=+-@ ")[:limit].rstrip()


def bank_text(value: object) -> str:
    """Text from a bank, without document, account or card numbers."""
    return plain_text(_DOCUMENT.sub("•••", str(value or "")))


def fold(text: object) -> str:
    """Text for comparing as people read it: no case, no accents."""
    plain = unicodedata.normalize("NFKD", str(text or "")).casefold()
    return "".join(c for c in plain if not unicodedata.combining(c))


def slug(text: str) -> str:
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", plain).strip("-")


def transaction_problem(row: dict[str, str]) -> str | None:
    """Why a ledger row can't be used, or None. The message never repeats cell contents."""
    if not row.get("conta"):
        return "sem conta"
    try:
        parse_date(row.get("data"))
        if row.get("competencia"):
            parse_month(row["competencia"], "competencia")
        if row.get("data_caixa"):
            parse_date(row["data_caixa"], "data_caixa")
        money.parse_stored(row.get("valor", ""))
    except (FinanceError, money.MoneyError) as exc:
        return str(exc)
    if (row.get("estado") or PENDING) not in STATES:
        return "estado desconhecido"
    if row.get("estado") == CONFIRMED and not row.get("categoria"):
        return "confirmada sem categoria"
    if row.get("status_banco", "") not in ("", POSTED, BANK_PENDING, REMOVED):
        return "status_banco desconhecido"
    return None
