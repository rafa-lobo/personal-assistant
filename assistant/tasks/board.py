"""Where each task shows: Hoje, Prazos and Lembretes.

Pure functions over indexed task rows, each carrying its `plans`. Days are ISO text
in the vault's time zone, so they compare as dates do. `today` is always passed in.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from .model import DONE, OPEN, RECURRING, WAITING
from .planning import CATEGORIES, DEADLINE, PLAN_DONE, PLANNED, PLANS

Row = dict[str, Any]
_RANK = {name: n for n, name in enumerate(CATEGORIES)}


def is_active(task: Row) -> bool:
    return task["status"] in (OPEN, WAITING) and not task["form"]


def planned(task: Row) -> list[dict[str, Any]]:
    """Active plans, earliest first. A finished task has none, whatever its file says."""
    if not is_active(task):
        return []
    return sorted((p for p in task["plans"] if p["status"] == PLANNED), key=lambda p: p["day"])


def invalid(task: Row) -> set[str]:
    return set(filter(None, (task.get("invalid_fields") or "").split(",")))


def order(task: Row) -> tuple:
    created = task.get("created_at")
    return (
        _RANK.get(task["category"], len(_RANK)),
        created is None,
        created or "",
        task["title"].casefold(),
        task["path"],
    )


def late_plans(task: Row, today: dt.date) -> list[dict[str, Any]]:
    return [p for p in planned(task) if p["day"] < today.isoformat()]


def planned_on(task: Row, day: dt.date) -> bool:
    return any(p["day"] == day.isoformat() for p in planned(task))


def can_replan(task: Row, today: dt.date) -> bool:
    """A past plan, or due by today with no day left to work on it."""
    if not is_active(task) or invalid(task) & {PLANS, DEADLINE}:
        return False
    if late_plans(task, today):
        return True
    return bool(task["deadline"]) and task["deadline"] <= today.isoformat() and not planned(task)


def finished_today(task: Row, today: dt.date) -> bool:
    """Finished, with today's plan done."""
    iso = today.isoformat()
    if not any(p["day"] == iso and p["status"] == PLAN_DONE for p in task["plans"]):
        return False
    if task["status"] == DONE:
        return True
    # A recurring task stays active: today's plan stands for the occurrence that ended.
    return (
        is_active(task) and task["mode"] == RECURRING and str(task["last_done"] or "")[:10] == iso
    )


@dataclass
class Today:
    late: list[Row] = field(default_factory=list)
    planned: list[Row] = field(default_factory=list)
    broken: list[Row] = field(default_factory=list)  # typed wrong by hand
    done: list[Row] = field(default_factory=list)


def today_board(tasks: Iterable[Row], today: dt.date) -> Today:
    """Each task once: broken, else planned today, else late, else finished today."""
    board = Today()
    for task in sorted(tasks, key=order):
        if task["form"]:
            continue
        wrong = invalid(task) if is_active(task) else set()
        if wrong & {PLANS, DEADLINE}:  # where it belongs can't be known
            board.broken.append(task)
        elif planned_on(task, today):
            board.planned.append(task)
        elif can_replan(task, today):
            board.late.append(task)
        elif wrong:
            board.broken.append(task)
        elif finished_today(task, today):
            board.done.append(task)
    return board


def deadline_board(tasks: Iterable[Row]) -> list[tuple[dt.date | None, list[Row]]]:
    """Every active task once, by deadline; those without one come last."""
    groups: dict[str, list[Row]] = {}
    for task in sorted(tasks, key=order):
        if is_active(task):
            groups.setdefault(task["deadline"] or "", []).append(task)
    days = sorted(day for day in groups if day)
    out: list[tuple[dt.date | None, list[Row]]] = [
        (dt.date.fromisoformat(day), groups[day]) for day in days
    ]
    if "" in groups:
        out.append((None, groups[""]))
    return out


@dataclass
class Reminders:
    past: list[Row] = field(default_factory=list)  # before today
    today: list[Row] = field(default_factory=list)
    coming: list[Row] = field(default_factory=list)

    @property
    def until_today(self) -> int:
        return len(self.past) + len(self.today)


def reminder_board(tasks: Iterable[Row], today: dt.date) -> Reminders:
    """What `quando` and follow-ups will notify about. Deadlines and plans play no part."""
    board, iso = Reminders(), today.isoformat()
    with_reminder = [t for t in tasks if is_active(t) and t["due_at"]]
    for task in sorted(with_reminder, key=lambda t: (t["due_at"], order(t))):
        day = task["due_at"][:10]
        group = board.past if day < iso else board.today if day == iso else board.coming
        group.append(task)
    return board
