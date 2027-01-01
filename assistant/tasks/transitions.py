"""The rules of planning, finishing and undoing a task.

Each function changes a task's document and returns its history lines; none of them
reads storage or the clock. No lines means nothing changed, so repeating is safe.
A rule that refuses raises TaskError and its caller writes nothing.

Planning never touches `quando`: only completing moves a reminder, as it always did.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Iterable
from typing import Any

from .checklist import check_only, checklist_items, fingerprint, progress_text
from .document import TaskDocument
from .history import (
    DAY_UNDONE,
    Completion,
    WorkedDay,
    completion_line,
    history_entries,
    last_completion,
    last_worked_day,
    minutes_text,
    with_reason,
    worked_line,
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
    one_line,
    preceding,
    yaml_when,
)
from .planning import (
    DEADLINE,
    MAX_MINUTES,
    MINUTES,
    PLAN_CANCELLED,
    PLAN_DONE,
    PLANNED,
    PLANS,
    PROGRESS,
    WORK_NOTE,
    WORKED,
    Plan,
    parse_day,
    read_planning,
)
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
    if task.status == WAITING:
        raise TaskError("a tarefa está aguardando; retome antes de planejar (resume_task)")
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


def _add(task: Task, doc: TaskDocument, day: dt.date, status: str = PLANNED) -> str:
    if not task.id:
        raise TaskError("a tarefa ainda não tem id; espere a próxima sincronização")
    plan_id = new_plan_id(task.id, doc.render())
    item = {"id": plan_id, "dia": day, "status": status}
    doc.add_item(PLANS, item, after=preceding(PLANS))
    return plan_id


def _close(
    doc: TaskDocument, index: int, plan: Plan, status: str, reason: str | None = None
) -> str:
    doc.set_item(PLANS, index, "status", status)
    verb = "concluído" if status == PLAN_DONE else "cancelado"
    return with_reason(f"planejamento de {plan.day.isoformat()} {verb}{_named(plan)}", reason)


def kept_work(task: Task, day: dt.date, today: dt.date) -> Plan | None:
    """The plan with the time and note of a day's work that was undone, to end it again."""
    late = sorted((p for p in task.planned if p.day < today), key=lambda p: p.day)
    own = [p for p in task.planned if p.day == day]
    undone = [p for p in reversed(task.plans) if p.status == PLAN_CANCELLED and p.day == day]
    return next((p for p in (*own, *late, *undone) if p.minutes or p.note), None)


def _drop_kept_work(doc: TaskDocument, index: int, plan: Plan) -> None:
    """Only what an undo left there, which the history has. A note typed by hand stays."""
    if plan.id and f"{DAY_UNDONE} ({plan.id})" in doc.body:
        for name in (MINUTES, WORK_NOTE):
            doc.unset_item(PLANS, index, name)


def _move(
    task: Task, doc: TaskDocument, index: int, plan: Plan, day: dt.date, reason: str | None
) -> str:
    """A free day keeps this plan; a day that already has one keeps that one."""
    target = next((p for p in task.plans if p.status == PLANNED and p.day == day), None)
    text = f"planejamento movido de {plan.day.isoformat()} para {day.isoformat()}"
    if target is None:
        doc.set_item(PLANS, index, "dia", day)
        _drop_kept_work(doc, index, plan)  # moved: it wasn't worked that day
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


# ---- undoing a change of days -----------------------------------------------------


def _facts(plan: Plan) -> list:
    return [plan.id, plan.day.isoformat(), plan.status, plan.minutes, plan.note]


def plans_version(plans: Iterable[Plan]) -> str:
    return hashlib.sha256(json.dumps([_facts(p)[:3] for p in plans]).encode()).hexdigest()[:12]


def planning_undo(before: Iterable[Plan], after: Iterable[Plan]) -> str | None:
    """What it takes to put the plans back as they were, for whoever asked for the change.

    It is only good while the plans stay as that change left them.
    """
    before, after = list(before), list(after)
    if any(not p.id for p in (*before, *after)):
        return None
    now = {p.id: p for p in after}
    changed = [_facts(p) for p in before if now.get(p.id) != p]
    old = {p.id for p in before}
    added = [p.id for p in after if p.id not in old]
    if not changed and not added:
        return None
    data = {"antes": changed, "novos": added, "marca": plans_version(after)}
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))


def undo_planning(task: Task, doc: TaskDocument, undo: str) -> list[str]:
    """Back to the days of before, also past ones. The days that were added are cancelled."""
    _plannable(task)
    try:
        data = json.loads(undo)
        mark, added = data["marca"], set(data["novos"])
        before = [
            Plan(str(ref), parse_day(day), status, minutes_of(minutes), one_line(note) or None)
            for ref, day, status, minutes, note in data["antes"]
        ]
    except (ValueError, KeyError, TypeError):
        raise TaskError("não há o que desfazer") from None
    if mark != plans_version(task.plans):
        raise TaskError("os dias desta tarefa mudaram desde então; não dá mais para desfazer")
    if any(p.status not in (PLANNED, PLAN_CANCELLED) for p in before):
        raise TaskError("não há o que desfazer")
    lines = [
        _close(doc, index, plan, PLAN_CANCELLED, "mudança desfeita")
        for index, plan in enumerate(task.plans)
        if plan.id in added and plan.status == PLANNED
    ]
    place = {plan.id: index for index, plan in enumerate(task.plans)}
    total = len(task.plans)
    for plan in before:
        if plan.id in place:
            index = place[plan.id]
            doc.set_item(PLANS, index, "status", plan.status)
            doc.set_item(PLANS, index, "dia", plan.day)
        else:  # it had been joined to another
            item = {"id": plan.id, "dia": plan.day, "status": plan.status}
            doc.add_item(PLANS, item, after=preceding(PLANS))
            index, total = total, total + 1
        for name, value in ((MINUTES, plan.minutes), (WORK_NOTE, plan.note)):
            if value:
                doc.set_item(PLANS, index, name, value)
    days = ", ".join(p.day.isoformat() for p in before if p.status == PLANNED)
    return [*lines, f"mudança de dias desfeita; de volta a {days or 'antes'}"]


# ---- ending a day's work ----------------------------------------------------------


def minutes_of(value: Any) -> int | None:
    """Minutes worked, as typed. None: not said."""
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not str(value).strip().isdecimal():
        raise TaskError("informe o tempo em minutos, um número inteiro")
    minutes = int(value)
    if minutes > MAX_MINUTES:
        raise TaskError("o tempo trabalhado num dia vai até 24 horas")
    return minutes or None


def _past_or_today(value: Any, today: dt.date) -> dt.date:
    if value is None or value == "":
        return today
    try:
        day = parse_day(value, "dia trabalhado")
    except ValueError as exc:
        raise TaskError(str(exc)) from None
    if day > today:
        raise TaskError("o dia trabalhado não pode estar no futuro")
    return day


def end_day(
    task: Task,
    doc: TaskDocument,
    today: dt.date,
    *,
    days: Iterable[Any] = (),
    minutes: Any = None,
    note: str | None = None,
    worked_on: Any = None,
    plan: str | None = None,
    seen_plans: str | None = None,
) -> list[str]:
    """The day counts as worked and the task stays open.

    A plan of that day is the one worked, else the oldest late plan is brought to today;
    other late ones are cancelled. `days` are added to those planned, which stay. `plan`
    is the one the caller saw; `seen_plans` verifies the displayed schedule. Without
    `minutes` or `note`, what an undo kept is used; 0 or '' is none.
    """
    _plannable(task)
    day, spent = _past_or_today(worked_on, today), minutes_of(minutes)
    if seen_plans is not None and seen_plans != plans_version(task.plans):
        raise TaskError("esse dia já foi encerrado ou mudou; atualize e tente de novo")
    following = sorted({day_to_plan(value, today) for value in days})
    if day in following:
        raise TaskError("para continuar, escolha um dia depois do que foi trabalhado")

    active = [(i, p) for i, p in enumerate(task.plans) if p.status == PLANNED]
    late = sorted(((i, p) for i, p in active if p.day < today), key=lambda pair: pair[1].day)
    chosen = next(((i, p) for i, p in active if p.day == day), None)
    if chosen is None and day == today and late:
        chosen = late[0]
    if plan and (chosen is None or plan not in (chosen[1].id, chosen[1].day.isoformat())):
        raise TaskError("esse dia já foi encerrado ou mudou; atualize e tente de novo")
    if chosen is None and any(p.day == day and p.status == WORKED for p in task.plans):
        raise TaskError(
            f"{day.isoformat()} já está como trabalhado; para corrigir o tempo ou a nota,"
            " use Dias trabalhados (update_work_log)"
        )

    kept = kept_work(task, day, today)
    if minutes is None and kept:
        spent = kept.minutes
    note = one_line(kept.note if note is None and kept else note)

    lines, dropped = [], []
    for index, other in late:
        if chosen is None or index != chosen[0]:
            why = f"trabalhada em {day.isoformat()}"
            lines.append(_close(doc, index, other, PLAN_CANCELLED, why))
            dropped.append(other.id or "")
            _drop_kept_work(doc, index, other)
    if chosen:
        index, worked = chosen
        plan_id, planned_for = worked.id, worked.day
        if not plan_id:
            raise TaskError("o planejamento ainda não tem id; espere a próxima sincronização")
        doc.set_item(PLANS, index, "status", WORKED)
        if worked.day != day:
            doc.set_item(PLANS, index, "dia", day)
    else:
        plan_id, planned_for, index = _add(task, doc, day, WORKED), None, len(task.plans)
    done = progress_text(doc.body)
    for name, value in ((MINUTES, spent), (WORK_NOTE, note), (PROGRESS, done)):
        if value:
            doc.set_item(PLANS, index, name, value)
        elif chosen:
            doc.unset_item(PLANS, index, name)

    taken, added = {p.day for _, p in active}, []
    for new in following:
        if new not in taken:
            added.append(_add(task, doc, new))
            lines.append(f"planejada para {new.isoformat()} ({added[-1]})")
    return [
        *lines,
        worked_line(
            day,
            plan_id,
            planned_for=planned_for,
            minutes=spent,
            progress=done,
            added=added,
            dropped=[ref for ref in dropped if ref],
            plans_version=plans_version(read_planning(doc.data()).plans)
            if added or dropped
            else None,
            note=note,
        ),
    ]


def day_undoable(task: Task, body: str, today: dt.date) -> WorkedDay | None:
    """The day's work ended today, while nothing else happened to it or to its days."""
    if task.is_routine or task.status != OPEN or PLANS in task.field_errors:
        return None
    last = last_worked_day(body)
    if not last or last.said_on != today:
        return None
    if last.plans_version is None:
        # Older history only names affected plans, without recording their resulting dates.
        if any(
            (p.id in last.added and p.status == PLANNED)
            or (p.id in last.dropped and p.status == PLAN_CANCELLED)
            for p in task.plans
        ):
            return None
    elif last.plans_version != plans_version(task.plans):
        return None
    worked = next((p for p in task.plans if p.id == last.plan_id), None)
    if worked is None or worked.status != WORKED or worked.day != last.day:
        return None
    back = last.planned_for or worked.day
    if not last.unplanned and any(p.day == back for p in task.planned):
        return None  # planned again since
    return last


def undo_day(task: Task, doc: TaskDocument, today: dt.date, plan: str | None = None) -> list[str]:
    """The plans are as before ending the day, and the days it added are cancelled.

    The time and the note stay in the plan, for when the day is ended again or finished."""
    last = day_undoable(task, doc.body, today)
    if last is None or (plan and plan != last.plan_id):
        raise TaskError("só dá para desfazer o último encerramento, no mesmo dia e sem mudanças")
    why, lines = "encerramento desfeito", []
    # What was typed by hand since keeps one active plan a day.
    taken = {p.day for p in task.planned if p.id not in last.added}
    for index, item in enumerate(task.plans):
        if item.id == last.plan_id:
            doc.unset_item(PLANS, index, PROGRESS)
            if last.unplanned:
                doc.set_item(PLANS, index, "status", PLAN_CANCELLED)
                continue
            back = last.planned_for or item.day
            doc.set_item(PLANS, index, "status", PLANNED)
            doc.set_item(PLANS, index, "dia", back)
            taken.add(back)
        elif item.id in last.added and item.status == PLANNED:
            lines.append(_close(doc, index, item, PLAN_CANCELLED, why))
    for index, item in enumerate(task.plans):
        if item.id in last.dropped and item.status == PLAN_CANCELLED and item.day not in taken:
            doc.set_item(PLANS, index, "status", PLANNED)
            lines.append(f"planejamento de {item.day.isoformat()} retomado{_named(item)}")
            taken.add(item.day)
    return [*lines, f"{DAY_UNDONE} ({last.plan_id})"]


def update_work(
    task: Task, doc: TaskDocument, ref: str, minutes: Any = None, note: str | None = None
) -> list[str]:
    """Correct a worked day, also of a finished task. None keeps, 0 or '' removes."""
    _plans_readable(task)
    kinds = (WORKED, PLAN_DONE)
    found = [(i, p) for i, p in enumerate(task.plans) if p.status in kinds and p.id == ref]
    found = found or [
        (i, p) for i, p in enumerate(task.plans) if p.status in kinds and p.day.isoformat() == ref
    ]
    if not found:
        raise TaskError(f"dia trabalhado não encontrado nesta tarefa: {ref}")
    if len(found) > 1:
        ids = ", ".join(p.id or "sem id" for _, p in found)
        raise TaskError(f"há mais de um registro em {ref}; informe o id ({ids})")
    index, plan = found[0]
    changed = []
    if minutes is not None:
        spent = minutes_of(minutes)
        if spent != plan.minutes:
            if spent:
                doc.set_item(PLANS, index, MINUTES, spent)
            else:
                doc.unset_item(PLANS, index, MINUTES)
            old, new = (minutes_text(m) if m else "nenhum" for m in (plan.minutes, spent))
            changed.append(f"tempo: {old} → {new}")
    said = ""
    if note is not None:
        said = one_line(note)
        if said != (plan.note or ""):
            if said:
                doc.set_item(PLANS, index, WORK_NOTE, said)
            else:
                doc.unset_item(PLANS, index, WORK_NOTE)
            changed.append(f"observação: {said or 'nenhuma'}")
    if not changed:
        return []
    return [f"registro de {plan.day.isoformat()} alterado{_named(plan)}; {'; '.join(changed)}"]


# ---- waiting for someone or something ------------------------------------------------


def stop_plans(
    task: Task,
    doc: TaskDocument,
    today: dt.date,
    *,
    worked_today: bool = False,
    minutes: Any = None,
    note: str | None = None,
) -> list[str]:
    """A task that waits has no days to work on it. Today may have been worked all the same."""
    _plans_readable(task)
    lines, left = [], task.planned
    if worked_today:
        lines = end_day(task, doc, today, minutes=minutes, note=note)
        left = [p for p in left if p.day > today]
    for index, plan in enumerate(task.plans):
        if plan in left:
            lines.append(_close(doc, index, plan, PLAN_CANCELLED, "aguardando"))
    return lines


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
    unchecked = [item.number for item in checklist_items(doc.body) if item.done]
    if following is None or task.is_routine:
        unchecked = []
    mark = fingerprint(doc.body)
    doc.body = check_only(doc.body, unchecked, False)
    moved = any(old != new for old, new in changes.values())
    if not moved and following is not None:
        raise TaskError("já foi concluída hoje")
    return [
        completion_line(
            task.status,
            following=format_when(following),
            ended=following is None,
            changes=changes,
            unchecked=unchecked,
            checklist=mark,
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
    if last and last.unchecked and last.checklist == fingerprint(doc.body):
        doc.body = check_only(doc.body, last.unchecked, True)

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
    days: Iterable[Any] = (),
) -> list[str]:
    """`days` to work on it from now on. The days cancelled when it stopped don't return."""
    wanted = sorted({day_to_plan(day, today) for day in days})
    if task.status == OPEN:
        raise TaskError("a tarefa já está aberta")
    if task.status == DONE and not task.is_routine:
        if wanted:
            raise TaskError("desfaça a conclusão primeiro e depois planeje os dias")
        return undo(task, doc, today, token)
    if wanted:
        if task.is_routine:
            raise TaskError("rotinas de check-in não são planejadas")
        if task.recurring:
            raise TaskError("tarefas recorrentes continuam sendo agendadas pelo campo 'quando'")
        _plans_readable(task)
    lines = []
    kept = {p.day for p in task.planned if p.day >= today} if task.status == WAITING else set()
    if task.status == WAITING and not task.is_routine:
        for index, plan in enumerate(task.plans):  # planned by an older app, or by hand
            if plan.status == PLANNED and plan.day < today:
                lines.append(_close(doc, index, plan, PLAN_CANCELLED, "tarefa estava aguardando"))
    if task.status == CANCELLED and not task.is_routine:
        for index, plan in enumerate(task.plans):  # cancelled by hand, with plans left
            if plan.status == PLANNED:
                lines.append(_close(doc, index, plan, PLAN_CANCELLED, "tarefa estava cancelada"))
    doc.set("status", OPEN)
    for name in ("aguardando_desde", "aguardando_por", "cobrar_em"):
        doc.delete(name)
    for day in wanted:
        if day not in kept:
            lines.append(f"planejada para {day.isoformat()} ({_add(task, doc, day)})")
    text = f"retomada ({one_line(note)})" if one_line(note) else "retomada"
    return [*lines, text]
