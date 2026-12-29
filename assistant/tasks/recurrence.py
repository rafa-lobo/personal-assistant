"""What completing a recurring task does to its dates.

- `quando` (the reminder) follows the rule, past the occurrence being finished, so
  finishing early doesn't land on the same day again.
- In a rule of weekdays `prazo` lands on the chosen days.
- Otherwise it keeps its distance to the rule's day: repeats on the 1st and due on the
  5th is due on the 5th of the next month, however late or early it was finished and
  wherever the reminder was snoozed to.
- A monthly day from 29 to 31 is the last day of a shorter month. A rule that took its
  day from the date gets it written, so that February doesn't turn a 31 into a 28.
- A task with a deadline and no reminder never gains a reminder.
- `COUNT` says how many occurrences remain, since the rule restarts from the current
  one: each completion counts it down.
"""

from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, replace

from .model import Task, TaskError, as_date, parse_rrule
from .schedule import next_occurrence

_COUNT = re.compile(r"(COUNT\s*=\s*)(\d+)", re.IGNORECASE)
_DAY_PARTS = {"BYDAY", "BYMONTHDAY", "BYYEARDAY", "BYWEEKNO", "BYEASTER"}
_SUBDAILY = {"HOURLY", "MINUTELY", "SECONDLY"}
_LOOK_BACK = dt.timedelta(days=1464)  # four years: finds a 29th of February too


@dataclass(frozen=True)
class Advance:
    when: dt.date | dt.datetime | None
    deadline: dt.date | None
    repeat: str | None
    ended: bool = False


def compact_rule(rule: str | None) -> str | None:
    """A rule on one line without spaces around ';', as the history quotes it."""
    return re.sub(r"\s*;\s*", ";", " ".join(rule.split())) if rule else None


def advance(task: Task, today: dt.date) -> Advance:
    try:
        if task.interval is not None:
            return _after_interval(task, today)
        return _by_rule(task, today)
    except (OverflowError, ValueError) as exc:
        if isinstance(exc, TaskError):
            raise
        raise TaskError("não foi possível calcular a próxima ocorrência; confira as datas") from exc


def _after_interval(task: Task, today: dt.date) -> Advance:
    following = next_occurrence(task, today)
    if task.deadline is None:
        return Advance(following, None, task.repeat)
    distance = max(0, (task.deadline - as_date(task.when)).days) if task.when else 0
    deadline = as_date(following) + dt.timedelta(days=distance)
    return Advance(following if task.when else None, deadline, task.repeat)


def _by_rule(task: Task, today: dt.date) -> Advance:
    time = task.when.time() if isinstance(task.when, dt.datetime) else dt.time()
    # The reminder's own day, kept through short months.
    by_when = task
    if task.when is not None:
        by_when = replace(task, repeat=_with_day(task.repeat, as_date(task.when)))
    if task.deadline is None:
        rule = by_when.repeat
        start = dt.datetime.combine(as_date(task.when) if task.when else today, time)
        when = next_occurrence(by_when, today)
        if when is None:
            return Advance(task.when, None, task.repeat, ended=True)
        reached = when if isinstance(when, dt.datetime) else dt.datetime.combine(when, time)
        deadline = None
    else:
        base = _rule_day(task)
        rule = _with_day(task.repeat, base)
        if _on_weekdays(rule):
            distance, finishing = dt.timedelta(0), task.deadline
        else:
            distance, finishing = task.deadline - base, base
        # The next one still to come, not the next month's when this one was finished late.
        after = max(finishing, today - distance)
        start = dt.datetime.combine(base, time)
        reached = parse_rrule(rule, start).after(dt.datetime.combine(after, dt.time.max))
        if reached is None:
            return Advance(task.when, task.deadline, task.repeat, ended=True)
        deadline = reached.date() + distance
        when = None
        if task.when is not None:
            when = next_occurrence(by_when, today, finishing=finishing) or task.when
    repeat = _count_down(rule, start, reached)
    if repeat is None:
        return Advance(task.when, task.deadline, task.repeat, ended=True)
    return Advance(when, deadline, repeat)


def _on_weekdays(rule: str) -> bool:
    parts = dict(_parts(rule))
    return parts.get("FREQ", "").upper() in ("WEEKLY", "DAILY") and "BYDAY" in parts


def _with_day(rule: str, day: dt.date) -> str:
    """A monthly rule that takes its day from the date, with the day written if 29 to 31."""
    parts = dict(_parts(rule))
    if day.day < 29 or "\n" in rule or "DTSTART" in rule.upper():
        return rule
    if parts.get("FREQ", "").upper() != "MONTHLY" or (_DAY_PARTS | {"BYSETPOS"}) & set(parts):
        return rule
    return f"{rule.strip().rstrip(';')};BYMONTHDAY={day.day}"


def _parts(rule: str) -> list[tuple[str, str]]:
    text = re.sub(r"^RRULE:", "", rule.strip(), flags=re.IGNORECASE)
    pairs = (part.split("=", 1) for part in text.split(";") if "=" in part)
    return [(key.strip().upper(), value.strip()) for key, value in pairs]


def _rule_day(task: Task) -> dt.date:
    """The day of the rule that the current deadline belongs to."""
    deadline, rule = task.deadline, task.repeat
    if "\n" in rule or "DTSTART" in rule.upper():
        return deadline
    parts = [(k, v) for k, v in _parts(rule) if k not in ("COUNT", "UNTIL")]
    if dict(parts).get("FREQ", "").upper() in _SUBDAILY:
        return deadline
    end = dt.datetime.combine(deadline, dt.time.max)

    def latest(kept: list[tuple[str, str]], start: dt.date) -> dt.date | None:
        text = ";".join(f"{k}={v}" for k, v in kept)
        found = parse_rrule(text, dt.datetime.combine(start, dt.time())).before(end, inc=True)
        return found.date() if found else None

    reminded = as_date(task.when) if task.when else None
    # The reminder also carries the phase of an every-other-week rule.
    if reminded and reminded <= deadline and (found := latest(parts, reminded)):
        return found
    if _DAY_PARTS & {k for k, _ in parts}:
        every = [(k, v) for k, v in parts if k != "INTERVAL"]
        if found := latest(every, deadline - _LOOK_BACK):
            return found
    return deadline


def _count_down(rule: str, start: dt.datetime, reached: dt.datetime) -> str | None:
    """The rule with what remains of its COUNT. None when nothing does."""
    count = _COUNT.search(rule)
    if not count or "DTSTART" in rule.upper():
        return rule
    used = 0
    for occurrence in parse_rrule(rule, start):
        if occurrence >= reached:
            break
        used += 1
    left = int(count.group(2)) - max(1, used)
    return _COUNT.sub(rf"\g<1>{left}", rule, count=1) if left > 0 else None
