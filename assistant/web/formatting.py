"""Portuguese (pt-BR) date formatting for the UI, without depending on system locales."""

from __future__ import annotations

import datetime as dt

WEEKDAYS = ["seg", "ter", "qua", "qui", "sex", "sáb", "dom"]
WEEKDAYS_LONG = [
    "segunda-feira",
    "terça-feira",
    "quarta-feira",
    "quinta-feira",
    "sexta-feira",
    "sábado",
    "domingo",
]
MONTHS = ["jan", "fev", "mar", "abr", "mai", "jun", "jul", "ago", "set", "out", "nov", "dez"]


def short_date(day: dt.date) -> str:
    return f"{WEEKDAYS[day.weekday()]} {day.day:02d}/{day.month:02d}"


def long_date(day: dt.date) -> str:
    return f"{WEEKDAYS_LONG[day.weekday()]}, {day.day} {MONTHS[day.month - 1]}"


def relative_day(day: dt.date, today: dt.date) -> str:
    delta = (today - day).days
    if delta == 0:
        return "hoje"
    if delta == 1:
        return "ontem"
    return short_date(day)
