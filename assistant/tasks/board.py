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
from .planning import CATEGORIES, DEADLINE, PLAN_DONE, PLANNED, PLANS, WORKED

Row = dict[str, Any]
_RANK = {name: n for n, name in enumerate(CATEGORIES)}


def is_active(task: Row) -> bool:
    return task["status"] in (OPEN, WAITING) and not task["form"]


def planned(task: Row) -> list[dict[str, Any]]:
    """Active plans of an open, one-off task, earliest first."""
    if not is_active(task) or task["status"] == WAITING or task["mode"] == RECURRING:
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
    if task["status"] != OPEN or task["mode"] == RECURRING or task["form"]:
        return False
    if invalid(task) & {PLANS, DEADLINE}:
        return False
    if late_plans(task, today):
        return True
    return bool(task["deadline"]) and task["deadline"] <= today.isoformat() and not planned(task)


def worked_on(task: Row, day: dt.date) -> bool:
    return any(p["day"] == day.isoformat() and p["status"] == WORKED for p in task["plans"])


def to_follow_up(task: Row, today: dt.date) -> bool:
    """A waiting task to look at: the day to ask has come, or its deadline has."""
    if task["status"] != WAITING or not is_active(task):
        return False
    iso = today.isoformat()
    asked = bool(task["due_at"]) and task["due_at"][:10] <= iso
    return asked or (bool(task["deadline"]) and task["deadline"] <= iso)


def suggested_next_day(task: Row, today: dt.date) -> dt.date:
    """Where to go on after today: the next day already planned, else tomorrow."""
    coming = [p["day"] for p in planned(task) if p["day"] > today.isoformat()]
    return dt.date.fromisoformat(coming[0]) if coming else today + dt.timedelta(days=1)


def finished_today(task: Row, today: dt.date) -> bool:
    if task["status"] != DONE:
        return False
    iso = today.isoformat()
    last_done = str(task.get("last_done") or "")[:10]
    if last_done:
        return last_done == iso
    return any(p["day"] == iso and p["status"] in (PLAN_DONE, WORKED) for p in task["plans"])


def legacy_day(task: Row) -> str | None:
    if task["status"] != OPEN or not task["due_at"]:
        return None
    if task["mode"] == RECURRING or (
        not task.get("has_planning") and not task["plans"] and not task["deadline"]
    ):
        return task["due_at"][:10]
    return None


@dataclass
class Today:
    late: list[Row] = field(default_factory=list)
    planned: list[Row] = field(default_factory=list)
    waiting: list[Row] = field(default_factory=list)  # to ask about today
    worked: list[Row] = field(default_factory=list)  # worked today, and it goes on
    broken: list[Row] = field(default_factory=list)  # typed wrong by hand
    done: list[Row] = field(default_factory=list)


def today_board(tasks: Iterable[Row], today: dt.date) -> Today:
    """Each task once, in the first group that fits."""
    board = Today()
    iso = today.isoformat()
    for task in sorted(tasks, key=order):
        if task["form"]:
            continue
        active = is_active(task)
        wrong = invalid(task) if active else set()
        legacy = legacy_day(task)
        if wrong & {PLANS, DEADLINE}:  # where it belongs can't be known
            board.broken.append(task)
        elif to_follow_up(task, today):
            board.waiting.append(task)
        elif planned_on(task, today) or legacy == iso:
            board.planned.append(task)
        elif late_plans(task, today) or (legacy and legacy < iso):
            board.late.append(task)
        elif task["status"] == OPEN and worked_on(task, today):
            board.worked.append(task)
        elif (
            task["status"] == OPEN
            and task["mode"] != RECURRING
            and task["deadline"]
            and task["deadline"] <= iso
        ):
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
        if is_active(task) and task["mode"] != RECURRING:
            groups.setdefault(task["deadline"] or "", []).append(task)
    days = sorted(day for day in groups if day)
    out: list[tuple[dt.date | None, list[Row]]] = [
        (dt.date.fromisoformat(day), groups[day]) for day in days
    ]
    if "" in groups:
        out.append((None, groups[""]))
    return out


def waiting_board(tasks: Iterable[Row], today: dt.date) -> list[tuple[dt.date | None, list[Row]]]:
    """Waiting tasks by the day to ask again: today (or already due) first, never last."""
    groups: dict[dt.date, list[Row]] = {}
    for task in sorted(tasks, key=order):
        if task["status"] != WAITING or not is_active(task):
            continue
        if to_follow_up(task, today):
            day = today
        else:
            day = dt.date.fromisoformat(task["due_at"][:10]) if task["due_at"] else dt.date.max
        groups.setdefault(day, []).append(task)
    return [(None if day == dt.date.max else day, groups[day]) for day in sorted(groups)]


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
