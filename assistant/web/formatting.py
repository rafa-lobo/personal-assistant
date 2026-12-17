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
MONTHS_LONG = [
    "janeiro",
    "fevereiro",
    "março",
    "abril",
    "maio",
    "junho",
    "julho",
    "agosto",
    "setembro",
    "outubro",
    "novembro",
    "dezembro",
]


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


def parse_local(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.strptime(value, "%Y-%m-%d %H:%M")
    except ValueError:
        return None


def due_label(task: dict, today: dt.date) -> str:
    """Short Portuguese label for a task row: 'hoje 14:00', 'atrasada desde 10/12'..."""
    due = parse_local(task.get("due_at"))
    if task.get("status") == "aguardando":
        since = task.get("waiting_since") or ""
        label = f"aguardando desde {since[8:10]}/{since[5:7]}" if len(since) >= 10 else "aguardando"
        if due:
            label += f" · cobrar {relative_day(due.date(), today) if due.date() >= today else 'já'}"
        return label
    if task.get("status") in ("feita", "cancelada"):
        return task["status"]
    if due is None:
        return "sem data"
    has_time = bool(task.get("when_value") and len(task["when_value"]) > 10) or bool(
        task.get("remind_at")
    )
    time = f" {due:%H:%M}" if has_time else ""
    if due.date() < today:
        return f"atrasada desde {due:%d/%m}"
    if due.date() == today:
        return f"hoje{time}"
    if due.date() == today + dt.timedelta(days=1):
        return f"amanhã{time}"
    return f"{short_date(due.date())}{time}"
