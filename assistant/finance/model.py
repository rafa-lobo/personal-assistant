"""Finance vocabulary and rules that need neither storage nor database."""

from __future__ import annotations

import calendar
import datetime as dt
import re
import unicodedata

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


def card_dates(
    day: dt.date, closing_day: int | None, due_day: int | None
) -> tuple[dt.date | None, dt.date | None]:
    """(closing, due) of the bill a purchase falls on, from the card's usual days."""
    if not closing_day:
        return None, None
    month = f"{day:%Y-%m}"
    closing = day_in_month(month, closing_day)
    if day > closing:
        closing = day_in_month(add_months(month, 1), closing_day)
    if not due_day:
        return closing, None
    due = day_in_month(f"{closing:%Y-%m}", due_day)
    if due <= closing:
        due = day_in_month(add_months(f"{closing:%Y-%m}", 1), due_day)
    return closing, due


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
