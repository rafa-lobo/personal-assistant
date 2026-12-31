"""Semana and Amanhã: the days ahead, and what has no place in them yet.

Pure functions over indexed task rows, like tasks/board.py. `today` is always passed in.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass, field

from ..checkin.workday import Holidays
from . import board
from .board import Row
from .model import OPEN, RECURRING
from .planning import DEADLINE, PLANS

DAYS_AHEAD = 7  # with today it is 8 days, so the next Monday is always among them


def next_week_day(today: dt.date, holidays: Holidays) -> dt.date:
    """Where "some day next week" goes: its first working day in sight, else its Monday."""
    monday = today + dt.timedelta(days=7 - today.weekday())
    last = today + dt.timedelta(days=DAYS_AHEAD)
    day = monday
    while day <= last:
        if holidays.is_workday(day):
            return day
        day += dt.timedelta(days=1)
    return monday


@dataclass
class Planned:
    task: Row
    plan: dict  # the plan of that day: a task may be in several


@dataclass
class WeekDay:
    day: dt.date
    holiday: str | None = None  # its name; '' when it has none
    workday: bool = True
    next_week: bool = False
    tasks: list[Planned] = field(default_factory=list)


@dataclass
class Week:
    days: list[WeekDay]
    late: list[Row] = field(default_factory=list)
    unplanned: list[Row] = field(default_factory=list)
    later: list[Planned] = field(default_factory=list)
    broken: list[Row] = field(default_factory=list)

    @property
    def to_plan(self) -> int:
        return len(self.late) + len(self.unplanned) + len(self.later) + len(self.broken)


def _plan_of(task: Row, day: str) -> dict | None:
    return next((p for p in board.planned(task) if p["day"] == day), None)


def _comes_up(task: Row, last: str) -> bool:
    """A recurring task isn't waiting to be planned until its occurrence is near."""
    if task["mode"] != RECURRING:
        return True
    dates = [day[:10] for day in (task["deadline"], task["due_at"]) if day]
    return not dates or min(dates) <= last


def week_board(tasks: Iterable[Row], today: dt.date, holidays: Holidays) -> Week:
    """Each open task in every day it is planned for, or once among those to plan.

    An open past plan can appear alongside a separate plan for a coming day.
    """
    rows = [t for t in sorted(tasks, key=board.order) if board.is_active(t) and t["status"] == OPEN]
    monday = next_week_day(today, holidays)
    days = []
    for away in range(DAYS_AHEAD + 1):
        day = today + dt.timedelta(days=away)
        name = holidays.dates.get(day)
        days.append(WeekDay(day, name, holidays.is_workday(day), day == monday))
    week, last = Week(days), days[-1].day.isoformat()
    late = {t["path"] for t in board.today_board(rows, today).late}
    for task in rows:
        if PLANS in board.invalid(task):  # its days can't be known
            week.broken.append(task)
            continue
        placed = False
        for day in days:
            if plan := _plan_of(task, day.day.isoformat()):
                day.tasks.append(Planned(task, plan))
                placed = True
        past = board.late_plans(task, today) and not board.planned_on(task, today)
        if past or (task["path"] in late and not board.planned(task)):
            week.late.append(task)
        elif placed:
            continue
        elif coming := board.planned(task):
            week.later.append(Planned(task, coming[0]))
        elif DEADLINE in board.invalid(task):
            week.broken.append(task)
        elif _comes_up(task, last):
            week.unplanned.append(task)
    week.unplanned.sort(key=lambda t: (not t["deadline"], t["deadline"] or "", board.order(t)))
    week.later.sort(key=lambda p: (p.plan["day"], board.order(p.task)))
    return week


@dataclass
class Tomorrow:
    day: dt.date
    planned: list[Row] = field(default_factory=list)
    due: list[Row] = field(default_factory=list)  # due then, not planned for then
    notices: list[Row] = field(default_factory=list)  # the others it will notify about
    open_today: list[Row] = field(default_factory=list)


def tomorrow_board(tasks: Iterable[Row], today: dt.date) -> Tomorrow:
    """Tomorrow's tasks, each once, and what today still has open."""
    rows = list(tasks)
    out = Tomorrow(today + dt.timedelta(days=1))
    iso = out.day.isoformat()
    for task in sorted(rows, key=board.order):
        if not board.is_active(task):
            continue
        if board.planned_on(task, out.day):
            out.planned.append(task)
        elif task["deadline"] == iso:
            out.due.append(task)
        elif (task["due_at"] or "")[:10] == iso:
            out.notices.append(task)
    out.notices.sort(key=lambda t: (t["due_at"], board.order(t)))
    shown = board.today_board(rows, today)
    out.open_today = shown.late + shown.planned
    return out
