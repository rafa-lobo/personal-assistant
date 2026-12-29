"""The rules of planning, finishing and undoing a task.

Each function changes a task's document and returns its history lines; none of them
reads storage or the clock. No lines means nothing changed, so repeating is safe.
A rule that refuses raises TaskError and its caller writes nothing.

Planning never touches `quando`: only completing moves a reminder, as it always did.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Iterable
from typing import Any

from .document import TaskDocument
from .history import Completion, completion_line, last_completion, one_line, with_reason
from .model import (
    CANCELLED,
    DONE,
    OPEN,
    WAITING,
    Task,
    TaskError,
    format_when,
    new_id,
    preceding,
    yaml_when,
)
from .planning import DEADLINE, PLAN_CANCELLED, PLAN_DONE, PLANNED, PLANS, Plan, parse_day
from .recurrence import advance, compact_rule

NOT_DONE_IN_TIME = "não realizado até a conclusão"


def new_plan_id(task_id: str, text: str) -> str:
    """An id this note never had, also not in its history: plans that merged are gone."""
    while True:
        candidate = f"{task_id}-plano-{new_id()[:4]}"
        if candidate not in text:
            return candidate


def token_of(
    when: str | None,
    deadline: str | None,
    last_done: str | None,
    repeat: str | None,
    interval: str | None,
) -> str:
    """Names the occurrence on screen, so a repeated tap can't finish the next one too."""
    facts = "|".join(value or "" for value in (when, deadline, last_done, repeat, interval))
    return hashlib.sha256(facts.encode()).hexdigest()[:12]


def task_token(task: Task) -> str:
    return token_of(
        format_when(task.when),
        format_when(task.deadline),
        format_when(task.last_done),
        task.repeat,
        str(task.interval) if task.interval else None,
    )


def row_token(row: dict[str, Any]) -> str:
    return token_of(
        row["when_value"],
        row["deadline"],
        row["last_done"],
        row["repeat"],
        row["interval_after_done"],
    )


def check_token(task: Task, token: str | None) -> None:
    if token and token != task_token(task):
        raise TaskError("a tarefa mudou desde que foi exibida; atualize e tente de novo")


# ---- checks ---------------------------------------------------------------------


def _plans_readable(task: Task) -> None:
    if found := task.field_errors.get(PLANS):
        raise TaskError(f"corrija 'planejamentos' na nota antes: {'; '.join(found)}")


def _plannable(task: Task) -> None:
    if task.is_routine:
        raise TaskError("rotinas de check-in não são planejadas")
    if not task.active:
        raise TaskError(f"a tarefa está '{task.status}'; reabra antes de planejar")
    _plans_readable(task)


def day_to_plan(value: Any, today: dt.date) -> dt.date:
    try:
        day = parse_day(value, "dia do planejamento")
    except ValueError as exc:
        raise TaskError(str(exc)) from None
    if day < today:
        raise TaskError("o dia do planejamento não pode estar no passado")
    return day


def _active_plan(task: Task, ref: str) -> tuple[int, Plan]:
    """By id, or by the day of an active plan."""
    for index, plan in enumerate(task.plans):
        if plan.id == ref:
            return index, plan
    for index, plan in enumerate(task.plans):
        if plan.status == PLANNED and plan.day.isoformat() == ref:
            return index, plan
    raise TaskError(f"planejamento não encontrado nesta tarefa: {ref}")


def _named(plan: Plan) -> str:
    return f" ({plan.id})" if plan.id else ""


# ---- one plan -------------------------------------------------------------------


def _add(task: Task, doc: TaskDocument, day: dt.date) -> str:
    if not task.id:
        raise TaskError("a tarefa ainda não tem id; espere a próxima sincronização")
    plan_id = new_plan_id(task.id, doc.render())
    item = {"id": plan_id, "dia": day, "status": PLANNED}
    doc.add_item(PLANS, item, after=preceding(PLANS))
    return plan_id


def _close(
    doc: TaskDocument, index: int, plan: Plan, status: str, reason: str | None = None
) -> str:
    doc.set_item(PLANS, index, "status", status)
    verb = "concluído" if status == PLAN_DONE else "cancelado"
    return with_reason(f"planejamento de {plan.day.isoformat()} {verb}{_named(plan)}", reason)


def _move(
    task: Task, doc: TaskDocument, index: int, plan: Plan, day: dt.date, reason: str | None
) -> str:
    """A free day keeps this plan; a day that already has one keeps that one."""
    target = next((p for p in task.plans if p.status == PLANNED and p.day == day), None)
    text = f"planejamento movido de {plan.day.isoformat()} para {day.isoformat()}"
    if target is None:
        doc.set_item(PLANS, index, "dia", day)
        return with_reason(text + _named(plan), reason)
    doc.remove_item(PLANS, index)  # last: it shifts the items after it
    merged = f"{text}; unido a {target.id or day.isoformat()}"
    if plan.id:
        merged += f" (removido {plan.id})"
    return with_reason(merged, reason)


# ---- planning -------------------------------------------------------------------


def plan_days(task: Task, doc: TaskDocument, days: Iterable[Any], today: dt.date) -> list[str]:
    _plannable(task)
    wanted = sorted({day_to_plan(day, today) for day in days})
    if not wanted:
        raise TaskError("informe ao menos um dia (AAAA-MM-DD)")
    taken = {p.day for p in task.planned}
    return [
        f"planejada para {day.isoformat()} ({_add(task, doc, day)})"
        for day in wanted
        if day not in taken
    ]


def move_plan(
    task: Task, doc: TaskDocument, ref: str, value: Any, today: dt.date, reason: str | None
) -> list[str]:
    _plannable(task)
    index, plan = _active_plan(task, ref)
    if plan.status != PLANNED:
        raise TaskError(f"esse planejamento já está '{plan.status}'")
    day = day_to_plan(value, today)
    if day == plan.day:
        return []
    return [_move(task, doc, index, plan, day, reason)]


def replan(
    task: Task, doc: TaskDocument, value: Any, today: dt.date, reason: str | None
) -> list[str]:
    """The oldest late plan moves and the other late ones are cancelled."""
    _plannable(task)
    day = day_to_plan(value, today)
    late = sorted(
        ((i, p) for i, p in enumerate(task.plans) if p.status == PLANNED and p.day < today),
        key=lambda pair: pair[1].day,
    )
    if late:
        why = f"replanejada para {day.isoformat()}"
        lines = [_close(doc, i, p, PLAN_CANCELLED, why) for i, p in late[1:]]
        return [*lines, _move(task, doc, *late[0], day, reason)]
    if any(p.day == day for p in task.planned):
        return []
    if found := task.field_errors.get(DEADLINE):
        raise TaskError(f"corrija 'prazo' antes: {'; '.join(found)}")
    if task.deadline is not None and task.deadline <= today and not task.planned:
        plan_id = _add(task, doc, day)
        return [with_reason(f"replanejada para {day.isoformat()} ({plan_id})", reason)]
    raise TaskError("a tarefa não está atrasada; mova um planejamento ou planeje outro dia")


def cancel_plan(task: Task, doc: TaskDocument, ref: str, reason: str | None) -> list[str]:
    _plannable(task)
    index, plan = _active_plan(task, ref)
    if plan.status == PLAN_CANCELLED:
        return []
    if plan.status != PLANNED:
        raise TaskError(f"esse planejamento já está '{plan.status}'")
    return [_close(doc, index, plan, PLAN_CANCELLED, reason)]


# ---- finishing ------------------------------------------------------------------


def _plans_of_completion(
    task: Task, doc: TaskDocument, today: dt.date
) -> tuple[list[str], str | None]:
    """Today's plan is the one done, else the latest late one. The others are cancelled."""
    active = task.planned
    done = next((p for p in active if p.day == today), None)
    if done is None:
        done = next((p for p in reversed(active) if p.day < today), None)
    lines = []
    for index, plan in enumerate(task.plans):
        if plan.status != PLANNED:
            continue
        if plan is done:
            lines.append(_close(doc, index, plan, PLAN_DONE))
        else:
            why = NOT_DONE_IN_TIME if plan.day < today else "tarefa concluída"
            lines.append(_close(doc, index, plan, PLAN_CANCELLED, why))
    return lines, done.id if done else None


def complete(
    task: Task,
    doc: TaskDocument,
    today: dt.date,
    note: str | None = None,
    *,
    token: str | None = None,
    named: bool = False,
) -> list[str]:
    """`named`: the caller said which occurrence (a token, or a notification's)."""
    if not task.active:
        raise TaskError(f"a tarefa já está '{task.status}'")
    check_token(task, token)
    if not task.is_routine:
        _plans_readable(task)
        if task.recurring:
            if found := task.field_errors.get(DEADLINE):
                raise TaskError(f"corrija 'prazo' antes: {'; '.join(found)}")
            done_today = format_when(task.last_done) or ""
            if not (named or token) and done_today[:10] == today.isoformat():
                raise TaskError(
                    "já foi concluída hoje; para concluir a próxima ocorrência,"
                    f" informe occurrence={task_token(task)}"
                )
    if not task.recurring:
        lines, plan_id = _plans_of_completion(task, doc, today)
        doc.set("status", DONE)
        return [*lines, completion_line(task.status, plan_id=plan_id, note=note)]

    result = advance(task, today)
    changes: dict[str, tuple[str | None, str | None]] = {}
    if result.ended:
        doc.set("status", DONE)
    else:
        if result.when != task.when:
            doc.set("quando", yaml_when(result.when), after=preceding("quando"))
        if result.deadline != task.deadline:
            doc.set("prazo", result.deadline, after=preceding("prazo"))
        # Both dates are written down even when they stay: undo refuses once either was
        # edited, and one that isn't in the line was empty.
        for name, old, new in (
            ("quando", task.when, result.when),
            ("prazo", task.deadline, result.deadline),
        ):
            if old is not None or new is not None:
                changes[name] = (format_when(old), format_when(new))
        if result.repeat != task.repeat:
            doc.set("repetir", result.repeat)
            changes["repetir"] = (compact_rule(task.repeat), compact_rule(result.repeat))
        if task.status == WAITING:
            doc.set("status", OPEN)
            doc.delete("aguardando_desde")
            changes["aguardando_desde"] = (format_when(task.waiting_since), None)
    if task.last_done != today:
        doc.set("ultima_conclusao", today, after=["intervalo_apos_conclusao", "repetir"])
        changes["ultima_conclusao"] = (format_when(task.last_done), today.isoformat())
    moved = any(old != new for old, new in changes.values())
    if not moved and not result.ended and not task.planned:
        raise TaskError("já foi concluída hoje")
    lines, plan_id = ([], None) if task.is_routine else _plans_of_completion(task, doc, today)
    following = None if result.ended else format_when(result.deadline or result.when)
    line = completion_line(
        task.status,
        following=following,
        ended=result.ended,
        changes=changes,
        plan_id=plan_id,
        note=note,
    )
    return [*lines, line]


def _now_holds(task: Task) -> dict[str, str | None]:
    return {
        "quando": format_when(task.when),
        "prazo": format_when(task.deadline),
        "repetir": compact_rule(task.repeat),
        "ultima_conclusao": format_when(task.last_done),
        "aguardando_desde": format_when(task.waiting_since),
    }


def undoable(task: Task, body: str, today: dt.date) -> tuple[bool, Completion | None]:
    """A finished task always; a recurring one only its completion of today, untouched since."""
    if task.is_routine:
        return False, None
    if task.status == DONE:
        return True, last_completion(body)
    if not task.active or not task.recurring:
        return False, None
    last = last_completion(body)
    if not last or last.day != today or not last.previous:
        return False, None
    now = _now_holds(task)
    if any(now[name] != new for name, (_, new) in last.changes.items()):
        return False, None
    if any(now[name] for name in ("quando", "prazo") if name not in last.changes):
        return False, None  # a date given since
    return True, last


def undo(task: Task, doc: TaskDocument, today: dt.date, token: str | None = None) -> list[str]:
    check_token(task, token)
    possible, last = undoable(task, doc.body, today)
    if not possible:
        if task.active and task.recurring:
            raise TaskError(
                "só dá para desfazer a última conclusão no mesmo dia,"
                " sem datas alteradas desde então"
            )
        raise TaskError("a tarefa não está concluída")
    _plans_readable(task)

    held = _now_holds(task)
    waiting_since = held["aguardando_desde"]
    for name, (old, new) in (last.changes if last else {}).items():
        if old == new or held[name] != new:
            continue  # nothing to restore, or edited since it was finished: the edit stays
        if name == "aguardando_desde":
            waiting_since = old
        if old is None:
            doc.delete(name)
        elif name == "repetir":
            doc.set(name, old)
        else:
            doc.set(name, yaml_when(old), after=preceding(name))
    status = last.previous if last and last.previous in (OPEN, WAITING) else None
    if status is None:  # finished before the history said it, or by hand
        status = WAITING if waiting_since else OPEN
    if status == WAITING and not waiting_since:
        status = OPEN
    doc.set("status", status)

    lines: list[str] = []
    revived = False
    has_today = any(p.day == today for p in task.planned)
    for index, plan in enumerate(task.plans):
        if plan.status == PLANNED:
            if task.status == DONE and plan.day != today:  # left by hand or by an older app
                lines.append(_close(doc, index, plan, PLAN_CANCELLED, "tarefa estava concluída"))
        elif plan.status == PLAN_DONE:
            finished = plan.id == last.plan_id if last and last.plan_id else False
            if last is None and plan.day == today:
                finished = True  # finished by hand, today
            if not finished:
                continue
            if plan.day == today and not has_today and not revived:
                doc.set_item(PLANS, index, "status", PLANNED)
                lines.append(f"planejamento de {plan.day.isoformat()} retomado{_named(plan)}")
                revived = True
            else:
                lines.append(_close(doc, index, plan, PLAN_CANCELLED, "conclusão desfeita"))
    if not revived and not has_today:
        lines.append(f"planejada para {today.isoformat()} ({_add(task, doc, today)})")
    return [*lines, f"conclusão desfeita; status: {status}"]


def cancel(task: Task, doc: TaskDocument, reason: str | None) -> list[str]:
    if task.status == CANCELLED:
        raise TaskError("a tarefa já está cancelada")
    lines = []
    if not task.is_routine:
        _plans_readable(task)
        for index, plan in enumerate(task.plans):
            if plan.status == PLANNED:
                lines.append(_close(doc, index, plan, PLAN_CANCELLED, "tarefa cancelada"))
    doc.set("status", CANCELLED)
    reason = one_line(reason)
    return [*lines, f"cancelada: {reason}" if reason else "cancelada"]


def resume(
    task: Task,
    doc: TaskDocument,
    today: dt.date,
    note: str | None,
    token: str | None = None,
) -> list[str]:
    if task.status == OPEN:
        raise TaskError("a tarefa já está aberta")
    if task.status == DONE and not task.is_routine:
        return undo(task, doc, today, token)
    lines = []
    if task.status == CANCELLED and not task.is_routine:
        for index, plan in enumerate(task.plans):  # cancelled by hand, with plans left
            if plan.status == PLANNED:
                lines.append(_close(doc, index, plan, PLAN_CANCELLED, "tarefa estava cancelada"))
    doc.set("status", OPEN)
    doc.delete("aguardando_desde")
    text = f"retomada ({one_line(note)})" if one_line(note) else "retomada"
    return [*lines, text]
