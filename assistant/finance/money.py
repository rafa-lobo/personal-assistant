"""Money as integer cents. Floats never take part in arithmetic."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation

MAX_CENTS = 10**12  # ten billion reais: anything above is a typo or bad data
_PT = re.compile(r"-?(\d+|\d{1,3}(\.\d{3})+),\d{1,2}")  # 1.234,56
_PLAIN = re.compile(r"-?\d+(\.\d{1,2})?")  # 1234.56
_STORED = re.compile(r"-?\d+\.\d{2}")


class MoneyError(ValueError):
    pass


def from_number(value: object) -> int:
    """Cents from a number sent by a bank API, rounded half to even."""
    if isinstance(value, bool) or not isinstance(value, int | float | Decimal):
        raise MoneyError("valor não numérico")
    try:
        cents = (Decimal(str(value)) * 100).to_integral_value(ROUND_HALF_EVEN)
    except InvalidOperation:
        raise MoneyError("valor inválido") from None
    if not cents.is_finite() or abs(cents) > MAX_CENTS:
        raise MoneyError("valor fora do limite")
    return int(cents)


def parse_input(text: str) -> int:
    """Cents from what a person or an AI typed. Ambiguous values ("1.234") are refused."""
    value = str(text).strip().replace("R$", "").replace(" ", "").replace("\u00a0", "")
    if _PT.fullmatch(value):
        value = value.replace(".", "").replace(",", ".")
    elif not _PLAIN.fullmatch(value):
        raise MoneyError("valor inválido: use 1234,56 ou 1234.56")
    return from_number(Decimal(value))


def parse_stored(text: str) -> int:
    """Cents from a ledger cell, which always has two decimal places."""
    if not _STORED.fullmatch(text):
        raise MoneyError("valor deve ter o formato -1234.56")
    return from_number(Decimal(text))


def to_stored(cents: int) -> str:
    units, rest = divmod(abs(cents), 100)
    return f"{'-' if cents < 0 else ''}{units}.{rest:02d}"


def brl(cents: int) -> str:
    units, rest = divmod(abs(cents), 100)
    grouped = f"{units:,}".replace(",", ".")
    return f"{'-' if cents < 0 else ''}R$ {grouped},{rest:02d}"
