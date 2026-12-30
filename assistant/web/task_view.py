"""What the task screens say: badges, headings and day choices, in Portuguese.

Nothing here decides where a task shows (tasks/board.py) or what an action does
(tasks/transitions.py).
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass
from typing import Any

from ..tasks import board
from ..tasks.model import RECURRING, WAITING
from ..tasks.planning import PLANS
from ..tasks.service import parse_link
from ..vault.config import VaultConfig
from .formatting import parse_local, short_date

DAY_NAMES = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"]
_ISO_DAY = re.compile(r"\b(\d{4})-(\d\d)-(\d\d)\b")


@dataclass(frozen=True)
class Badge:
    text: str
    tone: str  # red | orange | yellow | blue | gray | plain
    icon: str = ""
    says: str = ""  # what the color and the icon mean, in words


def capital(text: str) -> str:
    return text[:1].upper() + text[1:]


def days_count(count: int) -> str:
    return f"{count} {'dia' if count == 1 else 'dias'}"


def dated(day: dt.date, today: dt.date) -> str:
    """'sex 08/01', with the year only when it isn't obvious."""
    text = short_date(day)
    if day.year != today.year and abs((day - today).days) > 90:
        text += f"/{day.year}"
    return text


def deadline_badge(task: dict[str, Any], today: dt.date) -> Badge | None:
    if not task["deadline"] or task["mode"] == RECURRING:
        return None
    day = dt.date.fromisoformat(task["deadline"])
    if not board.is_active(task):
        return Badge(f"Prazo · {dated(day, today)}", "gray")
    left = (day - today).days
    if left == 0:
        return Badge("Vence hoje", "orange")
    if left == 1:
        return Badge("Vence amanhã", "yellow")
    if left < 0:
        return Badge(f"Venceu há {days_count(-left)}", "red")
    return Badge(f"Até {dated(day, today)} · em {days_count(left)}", "plain")


def plan_day_name(day: dt.date, today: dt.date) -> str:
    away = (day - today).days
    if away in (-1, 0, 1):
        return {-1: "Ontem", 0: "Hoje", 1: "Amanhã"}[away]
    if 1 < away < 7:
        return DAY_NAMES[day.weekday()]
    return capital(dated(day, today))


def plans_badges(task: dict[str, Any], today: dt.date) -> list[Badge]:
    if PLANS in board.invalid(task):
        return [Badge("Planejamento inválido", "red", icon="triangle-alert")]
    days = [dt.date.fromisoformat(plan["day"]) for plan in board.planned(task)]
    if not days:
        return [Badge("Sem dia", "gray")]
    deadline = task["deadline"]
    upcoming = next((day for day in days if day >= today), None)
    badges = []
    if deadline and upcoming and upcoming.isoformat() > deadline:
        badges.append(Badge("Planejada após o prazo", "orange", icon="triangle-alert"))
    for day in days:
        text = plan_day_name(day, today)
        if deadline and day.isoformat() > deadline:
            badges.append(Badge(f"{text} · após o prazo", "orange", icon="triangle-alert"))
        elif day < today:
            badges.append(Badge(text, "red", icon="clock", says=f"{dated(day, today)}, atrasado"))
        else:
            badges.append(Badge(text, "blue", says=dated(day, today)))
    return badges


def deadline_heading(day: dt.date | None, today: dt.date) -> str:
    if day is None:
        return "Sem prazo"
    left, date = (day - today).days, dated(day, today)
    if left < 0:
        return f"Venceu · {date}"
    if left == 0:
        return f"Hoje · {date}"
    if left == 1:
        return f"Amanhã · {date}"
    return f"{capital(date)} · em {days_count(left)}"


def reminder_label(task: dict[str, Any], today: dt.date) -> str:
    due = parse_local(task["due_at"])
    if due is None:
        return ""
    away = (due.date() - today).days
    days = {-1: "ontem", 0: "hoje", 1: "amanhã"}
    when = f"{days.get(away) or dated(due.date(), today)} {due:%H:%M}"
    return f"cobrar {when}" if task["status"] == WAITING else when


def where_label(task: dict[str, Any], config: VaultConfig) -> str:
    """The project or area: as written, else where the file is, else Inbox."""
    for key in ("project", "area"):
        if link := parse_link(task.get(key)):
            return link[1]
        if text := str(task.get(key) or "").strip(" []"):
            return text
    for folder in ("projetos", "areas"):
        prefix = f"{config.folder(folder)}/"
        if task["path"].startswith(prefix):
            name, slash, below = task["path"][len(prefix) :].partition("/")
            if slash and below:
                return name
    return "Inbox"


def where_color(task: dict[str, Any], db) -> str | None:
    """Read an explicitly linked context's color from its indexed note."""
    for key in ("project", "area"):
        if link := parse_link(task.get(key)):
            path = link[0]
            row = db.query_one(
                "SELECT coalesce(json_extract(frontmatter, '$.cor'),"
                " json_extract(frontmatter, '$.color')) AS color FROM files WHERE path = ?",
                (path if path.endswith(".md") else f"{path}.md",),
            )
            color = row["color"] if row else None
            return (
                color
                if isinstance(color, str) and re.fullmatch(r"#[0-9a-fA-F]{6}", color)
                else None
            )
        if task.get(key):
            break
    return None


def day_choices(today: dt.date) -> list[tuple[str, str, str]]:
    """(day, button, what a screen reader says) for the next seven days."""
    out = []
    for away in range(7):
        day = today + dt.timedelta(days=away)
        label = {0: "Hoje", 1: "Amanhã"}.get(away) or f"{capital(short_date(day))[:3]} {day:%d}"
        out.append((day.isoformat(), label, short_date(day)))
    return out


def readable_history(entry: str) -> str:
    """History keeps ISO dates in the file and shows dd/mm/aaaa."""
    return _ISO_DAY.sub(r"\3/\2/\1", entry)
