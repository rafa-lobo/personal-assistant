"""Durations written as text in the vault: '<número> <unidade>' (e.g. '3 horas', '12 meses')."""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

from dateutil.relativedelta import relativedelta

UNITS = {
    "minuto": "minutes",
    "minutos": "minutes",
    "min": "minutes",
    "hora": "hours",
    "horas": "hours",
    "h": "hours",
    "dia": "days",
    "dias": "days",
    "d": "days",
    "semana": "weeks",
    "semanas": "weeks",
    "mês": "months",
    "mes": "months",
    "meses": "months",
    "ano": "years",
    "anos": "years",
}
MAX_YEARS = 1000  # anything longer runs out of calendar
_PER_YEAR = {
    "minutes": 525_600,
    "hours": 8_760,
    "days": 365,
    "weeks": 52,
    "months": 12,
    "years": 1,
}
_PATTERN = re.compile(r"^\s*(\d+)\s*([a-zA-Zçãéêíóôú]+)\s*$")
UNIT_LABELS = {
    "minutes": ("minuto", "minutos"),
    "hours": ("hora", "horas"),
    "days": ("dia", "dias"),
    "weeks": ("semana", "semanas"),
    "months": ("mês", "meses"),
    "years": ("ano", "anos"),
}


class DurationError(ValueError):
    pass


@dataclass(frozen=True)
class Duration:
    amount: int
    unit: str  # relativedelta keyword: minutes, hours, days, weeks, months, years

    @classmethod
    def parse(cls, text: object) -> Duration:
        m = _PATTERN.match(str(text)) if text is not None else None
        unit = UNITS.get(m.group(2).lower()) if m else None
        if not m or unit is None:
            raise DurationError(
                f"duração inválida: {text!r} (use '<número> <unidade>', ex.: '3 horas', '5 dias')"
            )
        amount = int(m.group(1))
        if amount <= 0:
            raise DurationError(f"duração deve ser maior que zero: {text!r}")
        if amount > MAX_YEARS * _PER_YEAR[unit]:
            raise DurationError(f"duração longa demais: {text!r} (no máximo {MAX_YEARS} anos)")
        return cls(amount, unit)

    def delta(self, times: int = 1) -> relativedelta:
        return relativedelta(**{self.unit: self.amount * times})

    @property
    def is_subday(self) -> bool:
        return self.unit in ("minutes", "hours")

    def add(self, value: dt.date | dt.datetime, times: int = 1):
        return value + self.delta(times)

    def __str__(self) -> str:
        singular, plural = UNIT_LABELS[self.unit]
        return f"{self.amount} {singular if self.amount == 1 else plural}"
