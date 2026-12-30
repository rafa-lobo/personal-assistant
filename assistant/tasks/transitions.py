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
from .history import (
    Completion,
    completion_line,
    history_entries,
    last_completion,
    one_line,
    with_reason,
)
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
from .schedule import next_occurrence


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
    if task.recurring:
        raise TaskError("tarefas recorrentes continuam sendo agendadas pelo campo 'quando'")
    if not task.active:
        raise TaskError(f"a tarefa está '{task.status}'; reabra antes de planejar")
    _plans_readable(task)


def parse_plan_day(value: Any) -> dt.date:
    try:
        return parse_day(value, "dia do planejamento")
    except ValueError as exc:
        raise TaskError(str(exc)) from None


def day_to_plan(value: Any, today: dt.date) -> dt.date:
    day = parse_plan_day(value)
    if day < today:
        raise TaskError("o dia do planejamento não pode estar no passado")
    return day


def _active_plan(task: Task, ref: str) -> tuple[int, Plan]:
    for index, plan in enumerate(task.plans):
        if plan.id == ref:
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
    wanted = {parse_plan_day(day) for day in days}
    if not wanted:
        raise TaskError("informe ao menos um dia (AAAA-MM-DD)")
    taken = {p.day for p in task.planned}
    new_days = [day_to_plan(day, today) for day in sorted(wanted - taken)]
    return [f"planejada para {day.isoformat()} ({_add(task, doc, day)})" for day in new_days]


def move_plan(
    task: Task,
    doc: TaskDocument,
    ref: str,
    day: dt.date,
    today: dt.date,
    reason: str | None,
    *,
    from_day: dt.date | None = None,
) -> list[str]:
    _plannable(task)
    try:
        index, plan = _active_plan(task, ref)
    except TaskError:
        target = next((p for p in task.planned if p.day == day), None)
        if target is not None and any(
            f" para {day}; unido a {target.id} (removido {ref})" in entry.partition("; motivo: ")[0]
            for entry in history_entries(doc.body)
            if ": planejamento movido de " in entry
        ):
            return []
        raise
    if plan.status != PLANNED:
        raise TaskError(f"esse planejamento já está '{plan.status}'")
    if day == plan.day:
        return []
    if from_day is not None and from_day != plan.day:
        raise TaskError("o dia do planejamento mudou; abra a tarefa de novo e confira as datas")
    return [_move(task, doc, index, plan, day_to_plan(day, today), reason)]


def replan(
    task: Task, doc: TaskDocument, value: Any, today: dt.date, reason: str | None
) -> list[str]:
    """Give a due task its first active plan. Moving an existing plan requires its ID."""
    _plannable(task)
    day = day_to_plan(value, today)
    if any(p.day < today for p in task.planned):
        raise TaskError("informe o ID do planejamento a mover; consulte a tarefa com get_task")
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
    return [
        with_reason(_close(doc, index, plan, PLAN_CANCELLED) + "; cancelamento voluntário", reason)
    ]


# ---- finishing ------------------------------------------------------------------


def _plans_of_completion(
    task: Task, doc: TaskDocument, today: dt.date
) -> tuple[list[str], str | None, tuple[str, ...]]:
    """Finish today's plan and record every other active plan closed by completion."""
    finished = None
    cancelled = []
    lines = []
    for index, plan in enumerate(task.plans):
        if plan.status != PLANNED:
            continue
        if plan.day == today:
            lines.append(_close(doc, index, plan, PLAN_DONE))
            finished = plan.id
        else:
            lines.append(_close(doc, index, plan, PLAN_CANCELLED, "tarefa concluída"))
            cancelled.append(plan.id)
    return lines, finished, tuple(cancelled)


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
    if not task.recurring:
        _plans_readable(task)
        lines, plan_id, cancelled = _plans_of_completion(task, doc, today)
        doc.set("status", DONE)
        doc.set("ultima_conclusao", today, after=preceding("ultima_conclusao"))
        return [
            *lines,
            completion_line(
                task.status,
                changes={"ultima_conclusao": (format_when(task.last_done), today.isoformat())},
                plan_id=plan_id,
                cancelled_plans=cancelled,
                note=note,
            ),
        ]

    done_today = format_when(task.last_done) or ""
    if not task.is_routine and not (named or token) and done_today[:10] == today.isoformat():
        raise TaskError(
            "já foi concluída hoje; para concluir a próxima ocorrência,"
            f" informe occurrence={task_token(task)}"
        )
    following = next_occurrence(task, today)
    changes: dict[str, tuple[str | None, str | None]] = {}
    if task.status == WAITING:
        doc.set("status", OPEN)
        doc.delete("aguardando_desde")
        changes["aguardando_desde"] = (format_when(task.waiting_since), None)
    if following is None:
        doc.set("status", DONE)
    else:
        doc.set("quando", yaml_when(following), after=preceding("quando"))
    if task.when is not None or following is not None:
        changes["quando"] = (format_when(task.when), format_when(following or task.when))
    if task.deadline is not None:
        deadline = task.deadline.isoformat()
        changes["prazo"] = (deadline, deadline)
    if task.last_done != today:
        doc.set("ultima_conclusao", today, after=["intervalo_apos_conclusao", "repetir"])
        changes["ultima_conclusao"] = (format_when(task.last_done), today.isoformat())
    moved = any(old != new for old, new in changes.values())
    if not moved and following is not None:
        raise TaskError("já foi concluída hoje")
    return [
        completion_line(
            task.status,
            following=format_when(following),
            ended=following is None,
            changes=changes,
            note=note,
        )
    ]


def _now_holds(task: Task) -> dict[str, str | None]:
    return {
        "quando": format_when(task.when),
        "prazo": format_when(task.deadline),
        "repetir": task.repeat,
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
    restore = {}
    if last and not task.recurring:
        restore.update(dict.fromkeys(last.cancelled_plans, PLAN_CANCELLED))
        if last.plan_id:
            restore[last.plan_id] = PLAN_DONE
    for index, plan in enumerate(task.plans):
        if restore.get(plan.id) == plan.status:
            doc.set_item(PLANS, index, "status", PLANNED)
            lines.append(f"planejamento de {plan.day.isoformat()} retomado{_named(plan)}")
    return [*lines, f"conclusão desfeita; status: {status}"]


def close_plans(task: Task, doc: TaskDocument, reason: str) -> list[str]:
    _plans_readable(task)
    return [
        _close(doc, index, plan, PLAN_CANCELLED, reason)
        for index, plan in enumerate(task.plans)
        if plan.status == PLANNED
    ]


def cancel(task: Task, doc: TaskDocument, reason: str | None) -> list[str]:
    if task.status == CANCELLED:
        raise TaskError("a tarefa já está cancelada")
    lines = [] if task.is_routine else close_plans(task, doc, "tarefa cancelada")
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
