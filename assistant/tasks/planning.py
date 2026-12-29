"""The planning fields of a task: `categoria`, `prazo` and `planejamentos`.

Three dates answer three questions and never stand in for one another: `prazo` is
when the task is due, `planejamentos` the days the owner intends to work on it, and
`quando` when to be reminded (see tasks/schedule.py).

These rules live in code because a vault may override the JSON schema with an older
copy, and an override must not let invalid plans in.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any

CATEGORY, DEADLINE, PLANS = "categoria", "prazo", "planejamentos"
PLANNING_FIELDS = (CATEGORY, DEADLINE, PLANS)

DEFAULT_CATEGORY = "geral"
# In priority order: lists are sorted by it.
CATEGORIES = {
    "prioritario": "Prioritário",
    "importante": "Importante",
    "desejavel": "Desejável",
    "rotina_casa": "Rotinas da casa",
    "obrigacao_pagamento": "Obrigações e pagamentos",
    "geral": "Geral",
}

PLANNED, PLAN_DONE, PLAN_CANCELLED = "planejado", "concluido", "cancelado"
WORKED = "trabalhado"  # reserved for partial progress: read and kept, never written yet
PLAN_STATUSES = (PLANNED, PLAN_DONE, PLAN_CANCELLED, WORKED)

_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_PLAN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}")


@dataclass(frozen=True)
class Plan:
    id: str | None  # None until the app writes one (a plan typed in Obsidian)
    day: dt.date
    status: str


@dataclass
class Planning:
    category: str = DEFAULT_CATEGORY
    deadline: dt.date | None = None
    plans: tuple[Plan, ...] = ()
    errors: dict[str, list[str]] = field(default_factory=dict)


def parse_day(value: Any, label: str = "data") -> dt.date:
    """A calendar day as 'AAAA-MM-DD'. No time, and only days that exist."""
    if type(value) is dt.date:
        return value
    if not isinstance(value, str) or not _DAY.fullmatch(value):
        raise ValueError(f"{label}: valor {value!r} inválido; use AAAA-MM-DD, sem hora")
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"{label}: a data {value} não existe") from None


def one_of(value: Any, options: Collection[str], label: str) -> str:
    if isinstance(value, str) and value in options:
        return value
    raise ValueError(f"{label}: valor {value!r} inválido; esperado um de: {', '.join(options)}")


def read_planning(fm: dict[str, Any]) -> Planning:
    """Never raises: a field that can't be read gets its default and its errors."""
    out = Planning()
    if fm.get(CATEGORY) is not None:
        try:
            out.category = one_of(fm[CATEGORY], CATEGORIES, "campo 'categoria'")
        except ValueError as exc:
            out.errors[CATEGORY] = [str(exc)]
    if fm.get(DEADLINE) is not None:
        try:
            out.deadline = parse_day(fm[DEADLINE], "campo 'prazo'")
        except ValueError as exc:
            out.errors[DEADLINE] = [str(exc)]
    if fm.get(PLANS) is not None:
        plans, errors = _read_plans(fm[PLANS])
        if errors:  # half a list would show days that may be wrong
            out.errors[PLANS] = errors
        else:
            out.plans = plans
    return out


def _read_plans(value: Any) -> tuple[tuple[Plan, ...], list[str]]:
    if not isinstance(value, list):
        return (), ["campo 'planejamentos': esperado uma lista de {id, dia, status}"]
    plans: list[Plan] = []
    errors: list[str] = []
    ids: set[str] = set()
    active: set[dt.date] = set()
    for n, item in enumerate(value, 1):
        where = f"planejamentos, item {n}"
        if not isinstance(item, dict):
            errors.append(f"{where}: esperado {{id, dia, status}}")
            continue
        found: list[str] = []
        plan_id, day, status = item.get("id"), None, None
        if plan_id is not None:
            if not isinstance(plan_id, str) or not _PLAN_ID.fullmatch(plan_id):
                found.append(f"{where}: id {plan_id!r} inválido (letras, números, '-', '_', '.')")
            elif plan_id in ids:
                found.append(f"{where}: id repetido ({plan_id})")
            else:
                ids.add(plan_id)
        try:
            day = parse_day(item.get("dia"), f"{where}, dia")
        except ValueError as exc:
            found.append(str(exc))
        try:
            status = one_of(item.get("status"), PLAN_STATUSES, f"{where}, status")
        except ValueError as exc:
            found.append(str(exc))
        if status == PLANNED and day is not None:
            if day in active:
                found.append(f"{where}: já há um planejamento ativo em {day.isoformat()}")
            active.add(day)
        if found:
            errors.extend(found)
        else:
            plans.append(Plan(plan_id, day, status))
    return tuple(plans), errors
