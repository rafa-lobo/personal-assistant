"""When a task is due, and what comes after completing a recurring one.

All times are naive local datetimes in the vault's timezone.
"""

from __future__ import annotations

import datetime as dt

from ..vault.config import VaultConfig
from .durations import Duration
from .model import OPEN, WAITING, Task, as_date, parse_rrule, parse_time


def default_time(cfg: VaultConfig) -> dt.time:
    return parse_time(cfg.data.get("lembrar_padrao")) or dt.time(9, 0)


def remind_time(task: Task, cfg: VaultConfig) -> dt.time:
    return task.remind or default_time(cfg)


def follow_up(task: Task, cfg: VaultConfig) -> Duration:
    if task.follow_up:
        return task.follow_up
    return Duration.parse(cfg.data["acompanhamento"]["cobrar_em_padrao"])


def nag_settings(task: Task, cfg: VaultConfig) -> tuple[Duration | None, int]:
    """(interval between pushes, max pushes per occurrence)."""
    n = cfg.data["notificacoes"]
    if task.nag_off:
        return None, 1
    nag = task.nag or Duration.parse(n["insistir_padrao"])
    return nag, int(task.nag_max or n["insistir_max_padrao"])


def at_time(day: dt.date, time: dt.time) -> dt.datetime:
    return dt.datetime.combine(day, time)


def due_moment(task: Task, cfg: VaultConfig) -> dt.datetime | None:
    """Next due moment of a regular (non-routine) task, or None (no reminder)."""
    if task.status == OPEN and task.when is not None:
        if isinstance(task.when, dt.datetime):
            return task.when
        return at_time(task.when, remind_time(task, cfg))
    if task.status == WAITING and task.waiting_since is not None:
        span = follow_up(task, cfg)
        since = task.waiting_since
        if span.is_subday:
            base = (
                since if isinstance(since, dt.datetime) else at_time(since, remind_time(task, cfg))
            )
            return span.add(base)
        return at_time(span.add(as_date(since)), remind_time(task, cfg))
    return None


def schedule_error(task: Task, cfg: VaultConfig) -> str | None:
    """Why this task's reminder can't be placed on the calendar, or None."""
    if task.is_routine:
        return None
    try:
        due_moment(task, cfg)
    except (OverflowError, ValueError):
        return "lembrete fora do calendário: confira 'quando', 'aguardando_desde' e 'cobrar_em'"
    return None


def occurrence_key(task: Task, cfg: VaultConfig) -> str | None:
    """The occurrence that a reminder of this task would be about now."""
    due = None if task.is_routine else due_moment(task, cfg)
    return due.strftime("%Y-%m-%d %H:%M") if due else None


def reminder_basis(task: Task, cfg: VaultConfig) -> tuple:
    """What decides the occurrence: changing it makes an open one obsolete."""
    if task.is_routine:
        return (task.status, task.when, task.remind, task.repeat, task.form)
    return (occurrence_key(task, cfg),)


def routine_occurs_on(task: Task, day: dt.date) -> bool:
    """Whether a routine (check-in task) has an occurrence on `day`."""
    if not task.repeat:
        return task.when is not None and as_date(task.when) == day
    start = dt.datetime(2000, 1, 1)
    rule = parse_rrule(task.repeat, start)
    probe = rule.after(dt.datetime.combine(day, dt.time.min), inc=True)
    return probe is not None and probe.date() == day


def routine_due(task: Task, cfg: VaultConfig, day: dt.date) -> dt.datetime | None:
    if task.status != OPEN or not routine_occurs_on(task, day):
        return None
    return at_time(day, remind_time(task, cfg))


def next_occurrence(
    task: Task, today: dt.date, finishing: dt.date | None = None
) -> dt.date | dt.datetime | None:
    """New `quando` after completing a recurring task today. None = rule exhausted.

    `finishing` is the rule's day of the occurrence being finished (default: `quando`).
    """
    keep_time = task.when.time() if isinstance(task.when, dt.datetime) else None
    if task.interval is not None:
        if task.interval.is_subday:
            base = dt.datetime.combine(today, keep_time or dt.time(0, 0))
            return task.interval.add(base)
        nxt = task.interval.add(today)
        return dt.datetime.combine(nxt, keep_time) if keep_time else nxt
    if task.repeat:
        start = task.when if task.when is not None else today
        dtstart = start if isinstance(start, dt.datetime) else dt.datetime.combine(start, dt.time())
        rule = parse_rrule(task.repeat, dtstart)
        if finishing is None and task.when is not None:
            finishing = as_date(task.when)
        after = max(today, finishing) if finishing else today  # finished early: past that one
        nxt = rule.after(dt.datetime.combine(after, dt.time.max))
        if nxt is None:
            return None
        return nxt if keep_time else nxt.date()
    return None
