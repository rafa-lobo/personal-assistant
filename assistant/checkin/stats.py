"""Habit statistics from indexed check-ins: streaks, rates, maps and scale series."""

from __future__ import annotations

import datetime as dt
import json
from dataclasses import dataclass, field
from typing import Any

from .daily import COMPLETE

DONE, MISSED, NO_DATA, FUTURE = "feito", "nao_feito", "sem_dado", "futuro"
RECENT_DAYS = 7


@dataclass
class HabitStats:
    field: str
    label: str
    current_streak: int
    best_streak: int
    done_4w: int
    answered_4w: int
    last_days: list[dict[str, Any]]  # the last RECENT_DAYS, oldest first
    grid: list[list[dict[str, Any]]]  # 7 rows (Mon..Sun) x N week columns

    @property
    def rate_4w(self) -> int | None:
        return round(100 * self.done_4w / self.answered_4w) if self.answered_4w else None


@dataclass
class ScaleSeries:
    field: str
    label: str
    points: list[tuple[dt.date, int | None]]

    @property
    def average(self) -> float | None:
        vals = [v for _, v in self.points if v is not None]
        return round(sum(vals) / len(vals), 1) if vals else None


@dataclass
class Adherence:
    days: int
    complete_all: int
    per_kind: dict[str, int] = field(default_factory=dict)


def load_checkins(db) -> dict[dt.date, dict[str, Any]]:
    out: dict[dt.date, dict[str, Any]] = {}
    for row in db.query("SELECT date, statuses, fields FROM checkins"):
        try:
            day = dt.date.fromisoformat(row["date"])
        except ValueError:
            continue
        out[day] = {"fields": json.loads(row["fields"]), "statuses": json.loads(row["statuses"])}
    return out


def tracked(habits: list[Any]) -> list[dict[str, Any]]:
    """The configured habits that can be read: each needs a `campo`."""
    return [h for h in habits if isinstance(h, dict) and "campo" in h]


def habit_state(habit: dict[str, Any], fields: dict[str, Any] | None) -> str:
    if fields is None:
        return NO_DATA
    value = fields.get(habit["campo"])
    if value is None:
        return NO_DATA
    if isinstance(value, bool):
        value = "sim" if value else "não"
    value = str(value)
    if "conta_se" in habit:
        expected = habit["conta_se"]
        if isinstance(expected, bool):
            expected = "sim" if expected else "não"
        return DONE if value == str(expected) else MISSED
    if "conta_se_diferente_de" in habit:
        return DONE if value != str(habit["conta_se_diferente_de"]) else MISSED
    return DONE if value not in ("não", "nao", "0", "") else MISSED


def habit_stats(
    habit: dict[str, Any],
    checkins: dict[dt.date, dict[str, Any]],
    today: dt.date,
    weeks: int = 8,
) -> HabitStats:
    def state(day: dt.date) -> str:
        if day > today:
            return FUTURE
        entry = checkins.get(day)
        return habit_state(habit, entry["fields"] if entry else None)

    # Current streak: consecutive done days ending today. Today, and yesterday
    # while it has no record yet (evening check-in pending), are still open:
    # they don't break the streak.
    streak, day = 0, today
    if state(day) != DONE:
        day -= dt.timedelta(days=1)
        if state(day) == NO_DATA:
            day -= dt.timedelta(days=1)
    while state(day) == DONE:
        streak += 1
        day -= dt.timedelta(days=1)

    best = run = 0
    if checkins:
        day, last = min(checkins), today
        while day <= last:
            run = run + 1 if state(day) == DONE else 0
            best = max(best, run)
            day += dt.timedelta(days=1)

    done = answered = 0
    for i in range(28):
        s = state(today - dt.timedelta(days=i))
        if s in (DONE, MISSED):
            answered += 1
            done += s == DONE

    recent = [today - dt.timedelta(days=i) for i in range(RECENT_DAYS - 1, -1, -1)]

    # Grid: columns are weeks (oldest first), rows Monday..Sunday; last column holds today.
    last_monday = today - dt.timedelta(days=today.weekday())
    first_monday = last_monday - dt.timedelta(weeks=weeks - 1)
    grid = []
    for weekday in range(7):
        row = []
        for w in range(weeks):
            d = first_monday + dt.timedelta(weeks=w, days=weekday)
            row.append({"date": d, "state": state(d)})
        grid.append(row)

    return HabitStats(
        field=habit["campo"],
        label=str(habit.get("rotulo") or habit["campo"]),
        current_streak=streak,
        best_streak=best,
        done_4w=done,
        answered_4w=answered,
        last_days=[{"date": d, "state": state(d)} for d in recent],
        grid=grid,
    )


def scale_series(
    name: str, label: str, checkins: dict[dt.date, dict[str, Any]], today: dt.date, days: int = 30
) -> ScaleSeries:
    points: list[tuple[dt.date, int | None]] = []
    for i in range(days - 1, -1, -1):
        d = today - dt.timedelta(days=i)
        v = (checkins.get(d) or {}).get("fields", {}).get(name)
        try:
            v = int(v) if v is not None and not isinstance(v, bool) else None
        except (TypeError, ValueError):
            v = None
        points.append((d, v if v is None or 1 <= v <= 5 else None))
    return ScaleSeries(field=name, label=label, points=points)


def adherence(
    checkins: dict[dt.date, dict[str, Any]], kinds: list[str], today: dt.date, days: int = 30
) -> Adherence:
    result = Adherence(days=days, complete_all=0, per_kind={k: 0 for k in kinds})
    for i in range(days):
        entry = checkins.get(today - dt.timedelta(days=i))
        if not entry:
            continue
        statuses = entry["statuses"]
        done = [k for k in kinds if statuses.get(k) == COMPLETE]
        for k in done:
            result.per_kind[k] += 1
        if kinds and len(done) == len(kinds):
            result.complete_all += 1
    return result
