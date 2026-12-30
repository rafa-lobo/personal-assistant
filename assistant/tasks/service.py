"""Task use cases: create, list and transition tasks (spec §5.4).

Every change is a frontmatter edit on the task file through the vault's single
write path, so a version conflict re-reads the file and reapplies only the keys
of that operation.
"""

from __future__ import annotations

import datetime as dt
import logging
import posixpath
import re
import sqlite3
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..storage.base import AlreadyExists, InvalidPath, NotFound, VersionConflict
from ..vault.frontmatter import FrontmatterError, normalize_newlines, to_jsonable
from ..vault.paths import check_writable
from ..vault.service import Vault, safe_filename, unique_path
from . import board, transitions
from .document import TaskDocument
from .durations import Duration, DurationError
from .history import (
    HISTORY_HEADING,
    append_history,
    description_of,
    history_entries,
    history_start,
    one_line,
)
from .model import (
    CANCELLED,
    DATE_FIELDS,
    DONE,
    FIELD_ORDER,
    ONCE,
    OPEN,
    RECURRING,
    WAITING,
    Task,
    TaskError,
    as_date,
    format_when,
    new_id,
    parse_when,
    preceding,
    yaml_when,
)
from .planning import DEFAULT_CATEGORY, PLANNED, PLANNING_FIELDS, PLANS
from .schedule import (
    follow_up,
    occurrence_key,
    reminder_basis,
    schedule_error,
)
from .transitions import day_to_plan, new_plan_id

__all__ = [
    "ActionResult",
    "TaskError",
    "TaskService",
    "append_history",
    "description_of",
    "history_entries",
    "parse_link",
]

log = logging.getLogger(__name__)
_FIELD_NAME = re.compile(r"\w(?:[\w .-]*\w)?")
_WIKILINK = re.compile(r"^\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]$")
# History says what these changed from and to.
SAID_WITH_VALUES = ("categoria", "prazo", "quando")
FILTERS = (
    "today",
    "overdue",
    "deadlines",
    "reminders",
    "waiting",
    "upcoming",
    "recurring",
    "finished_today",
    "invalid",
    "done",
    "all",
)


@dataclass
class ActionResult:
    task_id: str | None
    path: str
    message: str
    version: str | None = None
    plans: list[dict[str, Any]] | None = None


def _next_date(task: dict[str, Any]) -> tuple:
    """The first of a task's dates, whichever kind it is."""
    days = [plan["day"] for plan in board.planned(task)]
    days += [day[:10] for day in (task["deadline"], task["due_at"]) if day]
    return (not days, min(days, default=""), board.order(task))


def parse_link(link: str | None) -> tuple[str, str] | None:
    """'[[2. Areas/Casa/_Casa|Casa]]' -> ('2. Areas/Casa/_Casa', 'Casa')."""
    if not link:
        return None
    m = _WIKILINK.match(str(link).strip())
    if not m:
        return None
    target = m.group(1).strip()
    label = (m.group(2) or posixpath.basename(target).lstrip("_")).strip()
    return target, label


class TaskService:
    def __init__(self, vault: Vault):
        self.vault = vault
        self.db = vault.db
        self.runtime = vault.runtime
        self._creating = threading.Lock()  # picking a free file name and taking it

    # ---- time ------------------------------------------------------------

    def now(self) -> dt.datetime:
        return dt.datetime.now(self.runtime.tz).replace(tzinfo=None, second=0, microsecond=0)

    def stamp(self) -> str:
        return self.now().strftime("%Y-%m-%d %H:%M")

    # ---- lookup ----------------------------------------------------------

    def resolve(self, ref: str) -> sqlite3.Row:
        ref = str(ref).strip()
        row = self.db.query_one("SELECT * FROM tasks WHERE id = ? OR path = ?", (ref, ref))
        if row is None and not ref.endswith(".md"):
            row = self.db.query_one("SELECT * FROM tasks WHERE path = ?", (ref + ".md",))
        if row is None:
            raise TaskError(f"tarefa não encontrada: {ref}")
        return row

    def load(self, ref: str) -> tuple[Task, TaskDocument]:
        row = self.resolve(ref)
        text, _ = self.vault.read_text(row["path"])
        doc = TaskDocument.parse(text)
        return self._validate(row["path"], doc), doc

    def _validate(self, path: str, doc: TaskDocument) -> Task:
        try:
            fm = to_jsonable(doc.data())
        except FrontmatterError as exc:
            raise TaskError(f"{path}: {exc}") from None
        task, errors = self.runtime.task_validator.validate(path, fm)
        if not errors and (problem := schedule_error(task, self.runtime.config)):
            errors = [problem]
        if errors:
            raise TaskError("tarefa inválida: " + "; ".join(errors))
        return task

    def list(self, filter_: str = "all", limit: int | None = None) -> list[dict[str, Any]]:
        """The tasks of one view. `today` and `overdue` are what Hoje shows: plans and
        deadlines. Reminders are their own view, `reminders`."""
        found = self._view(filter_)
        return found if limit is None else found[:limit]

    def _view(self, name: str) -> list[dict[str, Any]]:
        today = self.now().date()
        if name in ("today", "overdue", "invalid", "finished_today"):
            shown = self.today_board()
            return {
                "today": shown.planned,
                "overdue": shown.late,
                "invalid": shown.broken,
                "finished_today": shown.done,
            }[name]
        if name == "deadlines":
            return [task for _, tasks in self.deadline_board() for task in tasks]
        if name == "reminders":
            shown = self.reminder_board()
            return shown.past + shown.today + shown.coming
        if name == "upcoming":
            active = self.active_rows()
            now_shown = board.today_board(active, today)
            skip = {t["path"] for t in now_shown.late + now_shown.planned + now_shown.broken}
            return sorted((t for t in active if t["path"] not in skip), key=_next_date)
        where = {
            "waiting": "t.status = 'aguardando' AND t.form IS NULL",
            "recurring": "t.mode = 'recorrente' AND t.status IN ('aberta', 'aguardando')",
            "done": "t.status IN ('feita', 'cancelada') AND t.form IS NULL",
            "all": "1 = 1",
        }.get(name)
        if where is None:
            raise TaskError(f"filtro inválido: {name} (use {', '.join(FILTERS)})")
        found = self.rows(where)
        if name == "done":
            return sorted(found, key=lambda t: t["modified_at"] or "", reverse=True)
        return sorted(found, key=lambda t: (t["due_at"] is None, t["due_at"] or "", t["title"]))

    def details(self, ref: str) -> dict[str, Any]:
        """One task with all that its screen, or an AI, needs to act on it."""
        path = self.resolve(ref)["path"]
        row = self.rows("t.path = ?", (path,))[0]
        try:
            task, doc = self.load(path)
        except NotFound:
            raise TaskError(f"arquivo da tarefa não encontrado: {path}") from None
        today = self.now().date()
        return {
            "task": row,
            "fields": to_jsonable(doc.data()),
            "description": description_of(doc.body),
            "history": history_entries(doc.body),
            "token": transitions.task_token(task),
            "can_undo": transitions.undoable(task, doc.body, today)[0],
            "can_replan": board.can_replan(row, today),
            "problems": [m for found in task.field_errors.values() for m in found],
        }

    # ---- screens ---------------------------------------------------------

    def rows(self, where: str = "1 = 1", params: tuple | dict = ()) -> list[dict[str, Any]]:
        """Indexed tasks, each with all its plans. No limit: the screens show every task."""
        found = self.db.query(
            "SELECT t.*, f.modified_at, f.version,"
            " json_type(f.frontmatter, '$.planejamentos') IS NOT NULL AS has_planning"
            f" FROM tasks t JOIN files f ON f.path = t.path WHERE {where}",
            params,
        )
        tasks = {r["path"]: {**dict(r), "plans": []} for r in found}
        plans = self.db.query(
            "SELECT p.path, p.id, p.day, p.status FROM task_plans p"
            f" WHERE p.path IN (SELECT t.path FROM tasks t WHERE {where})"
            " ORDER BY p.day, p.rowid",
            params,
        )
        for p in plans:
            if p["path"] in tasks:
                tasks[p["path"]]["plans"].append({k: p[k] for k in ("id", "day", "status")})
        return list(tasks.values())

    def active_rows(self) -> list[dict[str, Any]]:
        return self.rows("t.form IS NULL AND t.status IN ('aberta', 'aguardando')")

    def today_board(self) -> board.Today:
        today = self.now().date()
        found = self.rows(
            "t.form IS NULL AND (t.status IN ('aberta', 'aguardando')"
            " OR (t.status = 'feita' AND substr(t.last_done, 1, 10) = :day))",
            {"day": today.isoformat()},
        )
        return board.today_board(found, today)

    def deadline_board(self) -> list[tuple[dt.date | None, list[dict[str, Any]]]]:
        return board.deadline_board(self.active_rows())

    def reminder_board(self) -> board.Reminders:
        return board.reminder_board(self.active_rows(), self.now().date())

    def counts(self) -> dict[str, int]:
        active = self.active_rows()
        today = self.now().date()
        shown = board.today_board(active, today)
        return {
            "today": len(shown.planned),
            "overdue": len(shown.late),
            "waiting": sum(1 for t in active if t["status"] == WAITING),
            "reminders": board.reminder_board(active, today).until_today,
            "invalid": len(shown.broken),
        }

    # ---- writing helpers -------------------------------------------------

    def _edit(
        self,
        ref: str,
        actor: str,
        action: str,
        change: Callable[[Task, TaskDocument, dt.datetime], str | list[str] | None],
        *,
        resolution: str | None = None,
        always_resolves: bool = False,
        expect: str | None = None,
        version: str | None = None,
    ) -> ActionResult:
        """One read-modify-write of a task.

        `change` edits the document and returns what the history says: none means nothing
        changed. `resolution` closes the open reminder occurrence if the edit moved the
        reminder, or in any case with `always_resolves` (answers to the reminder itself).
        `expect` is the occurrence a notification was about.
        """
        row = self.resolve(ref)
        path = row["path"]
        done: dict[str, Any] = {}

        def transform(text: str) -> str:
            done.clear()
            doc = TaskDocument.parse(text)
            task = self._validate(path, doc)
            raw = to_jsonable(doc.data())
            if expect is not None and occurrence_key(task, self.runtime.config) != expect:
                raise TaskError("este aviso é de outra ocorrência ou já foi resolvido")
            now = self.now()
            try:
                said = change(task, doc, now)
            except FrontmatterError as exc:
                raise TaskError(str(exc)) from None
            if not said:
                return text
            lines = [said] if isinstance(said, str) else said
            done["message"] = lines[-1]
            if not task.is_routine:
                stamp = now.strftime("%Y-%m-%d %H:%M")
                for line in lines:
                    doc.body = append_history(doc.body, stamp, one_line(line))
            new_text = doc.render()
            written = TaskDocument.parse(new_text)
            after = self._validate(path, written)  # never write an invalid task
            new_raw = to_jsonable(written.data())
            for name in PLANNING_FIELDS:
                # What was typed wrong by hand may stay; the app doesn't write more of it.
                if name in after.field_errors and raw.get(name) != new_raw.get(name):
                    raise TaskError("tarefa inválida: " + "; ".join(after.field_errors[name]))
            cfg = self.runtime.config
            moved = reminder_basis(task, cfg) != reminder_basis(after, cfg)
            done["resolves"] = moved or always_resolves
            return new_text

        try:
            meta = self.vault.update_text(
                path,
                transform,
                actor=actor,
                action=action,
                summary=action,
                expected_version=version,
            )
        except NotFound:
            raise TaskError(f"arquivo da tarefa não encontrado: {path}") from None
        except InvalidPath as exc:
            raise TaskError(str(exc)) from None
        if resolution and row["id"] and done.get("resolves"):
            self.resolve_occurrences(row["id"], resolution)
        return ActionResult(row["id"], path, done.get("message", "sem alterações"), meta.version)

    def resolve_occurrences(self, task_id: str, resolution: str) -> None:
        self.db.execute(
            "UPDATE reminder_occurrences SET resolution = ?, resolved_at = ?"
            " WHERE task_id = ? AND resolution IS NULL",
            (resolution, dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), task_id),
        )

    @staticmethod
    def _with_note(text: str, note: str | None) -> str:
        note = one_line(note)
        return f"{text} ({note})" if note else text

    # ---- transitions -----------------------------------------------------

    def complete(
        self,
        ref: str,
        note: str | None = None,
        *,
        actor: str,
        token: str | None = None,
        expect: str | None = None,
    ) -> ActionResult:
        """`token` (see transitions.token_of) or a notification's `expect` name the
        occurrence, so repeating the call can't finish the next one."""

        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> list[str]:
            named = expect is not None
            return transitions.complete(task, doc, now.date(), note, token=token, named=named)

        return self._edit(
            ref,
            actor,
            "complete_task",
            change,
            resolution="feita",
            always_resolves=True,
            expect=expect,
        )

    def undo_completion(
        self, ref: str, *, actor: str, token: str | None = None, version: str | None = None
    ) -> ActionResult:
        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> list[str]:
            return transitions.undo(task, doc, now.date(), token)

        if version is None:
            version = self.rows("t.path = ?", (self.resolve(ref)["path"],))[0]["version"]
        return self._edit(
            ref, actor, "undo_task_completion", change, resolution="alterada", version=version
        )

    def can_undo(self, ref: str) -> bool:
        try:
            task, doc = self.load(ref)
        except (TaskError, NotFound):
            return False
        return transitions.undoable(task, doc.body, self.now().date())[0]

    # ---- planning --------------------------------------------------------
    # None of these touches a reminder.

    def plan(self, ref: str, days: Any, *, actor: str) -> ActionResult:
        wanted = [days] if isinstance(days, str | dt.date) else list(days or [])

        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> list[str]:
            return transitions.plan_days(task, doc, wanted, now.date())

        result = self._edit(ref, actor, "plan_task", change)
        applied = {transitions.parse_plan_day(day).isoformat() for day in wanted}
        row = self.rows("t.path = ?", (result.path,))[0]
        result.plans = [p for p in board.planned(row) if p["day"] in applied]
        return result

    def move_plan(
        self,
        ref: str,
        plan: str,
        day: Any,
        reason: str | None = None,
        *,
        actor: str,
        from_day: Any = None,
    ) -> ActionResult:
        destination = transitions.parse_plan_day(day)
        origin = transitions.parse_plan_day(from_day) if from_day is not None else None
        before = None

        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> list[str]:
            nonlocal before
            affected = frozenset(
                p
                for p in task.plans
                if p.id == plan or (p.day == destination and p.status == PLANNED)
            )
            if before is not None and affected != before:
                raise TaskError(
                    "o planejamento mudou enquanto salvava; confira as datas e tente de novo"
                )
            before = affected
            return transitions.move_plan(
                task, doc, plan, destination, now.date(), reason, from_day=origin
            )

        return self._edit(ref, actor, "move_task_plan", change)

    def replan(
        self,
        ref: str,
        day: Any,
        reason: str | None = None,
        *,
        actor: str,
        plan: str | None = None,
        from_day: Any = None,
    ) -> ActionResult:
        if plan is not None:
            return self.move_plan(ref, plan, day, reason, actor=actor, from_day=from_day)

        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> list[str]:
            return transitions.replan(task, doc, day, now.date(), reason)

        return self._edit(ref, actor, "replan_task", change)

    def cancel_plan(
        self, ref: str, plan: str, reason: str | None = None, *, actor: str
    ) -> ActionResult:
        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> list[str]:
            return transitions.cancel_plan(task, doc, str(plan), reason)

        return self._edit(ref, actor, "cancel_task_plan", change)

    # ---- reminders and status --------------------------------------------

    def snooze(
        self,
        ref: str,
        until: str | dt.date | dt.datetime,
        *,
        actor: str,
        keep_time: bool = False,
        expect: str | None = None,
    ) -> ActionResult:
        """`keep_time`: a day alone keeps the time the reminder had."""
        try:
            target = parse_when(until) if not isinstance(until, dt.date) else until
        except ValueError as exc:
            raise TaskError(str(exc)) from None
        if target is None:
            raise TaskError("informe a nova data (AAAA-MM-DD ou AAAA-MM-DD HH:MM)")
        if as_date(target) < self.now().date():
            raise TaskError("a nova data não pode estar no passado")

        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> str | None:
            if not task.active:
                raise TaskError(f"a tarefa está '{task.status}'")
            if task.status == WAITING:
                # A waiting task is due at aguardando_desde + cobrar_em: move the follow-up.
                days = (as_date(target) - as_date(task.waiting_since)).days
                if days < 1:
                    raise TaskError("para cobrar hoje, use 'Ainda esperando' ou retome a tarefa")
                doc.set("cobrar_em", f"{days} {'dia' if days == 1 else 'dias'}", after=["status"])
                if isinstance(target, dt.datetime):
                    doc.set("lembrar", target.strftime("%H:%M"), after=preceding("lembrar"))
                return f"cobrança adiada para {format_when(target)}"
            new = target
            timed = isinstance(task.when, dt.datetime) and not isinstance(target, dt.datetime)
            if keep_time and timed:
                new = dt.datetime.combine(target, task.when.time())
            doc.set("quando", yaml_when(new), after=preceding("quando"))
            return f"adiada para {format_when(new)}"

        return self._edit(
            ref,
            actor,
            "snooze_task",
            change,
            resolution="adiada",
            always_resolves=True,
            expect=expect,
        )

    def snooze_for(
        self, ref: str, span: str, *, actor: str, expect: str | None = None
    ) -> ActionResult:
        try:
            d = Duration.parse(span)
        except DurationError as exc:
            raise TaskError(str(exc)) from None
        target = d.add(self.now()) if d.is_subday else d.add(self.now().date())
        return self.snooze(ref, target, actor=actor, keep_time=True, expect=expect)

    def mark_waiting(
        self,
        ref: str,
        follow_up_in: str | None = None,
        note: str | None = None,
        *,
        actor: str,
    ) -> ActionResult:
        if follow_up_in:
            try:
                Duration.parse(follow_up_in)
            except DurationError as exc:
                raise TaskError(str(exc)) from None

        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> str | None:
            if task.status in (DONE, CANCELLED):
                raise TaskError(f"a tarefa está '{task.status}'")
            doc.set("status", WAITING)
            doc.set("aguardando_desde", now.date(), after=["status"])
            span = follow_up_in or str(follow_up(task, self.runtime.config))
            doc.set("cobrar_em", span, after=["aguardando_desde"])
            return self._with_note(f"aguardando; cobrar em {span}", note)

        return self._edit(ref, actor, "mark_waiting", change, resolution="alterada")

    def still_waiting(self, ref: str, *, actor: str, expect: str | None = None) -> ActionResult:
        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> str | None:
            if task.status != WAITING:
                raise TaskError("a tarefa não está aguardando")
            doc.set("aguardando_desde", now.date())
            return "ainda esperando; contagem reiniciada"

        return self._edit(
            ref,
            actor,
            "still_waiting",
            change,
            resolution="adiada",
            always_resolves=True,
            expect=expect,
        )

    def resume(
        self,
        ref: str,
        note: str | None = None,
        *,
        actor: str,
        token: str | None = None,
        expect: str | None = None,
    ) -> ActionResult:
        """Back to open. From 'feita' it is undoing the completion."""

        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> list[str]:
            return transitions.resume(task, doc, now.date(), note, token)

        return self._edit(ref, actor, "resume_task", change, resolution="alterada", expect=expect)

    def cancel(self, ref: str, reason: str | None = None, *, actor: str) -> ActionResult:
        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> list[str]:
            return transitions.cancel(task, doc, reason)

        return self._edit(ref, actor, "cancel_task", change, resolution="alterada")

    def update(
        self, ref: str, fields: dict[str, Any], description: str | None = None, *, actor: str
    ) -> ActionResult:
        """Set frontmatter fields (Portuguese names); None removes a field."""
        if not isinstance(fields, dict):
            raise TaskError("'fields' deve ser um dicionário de campos do frontmatter")
        if "tipo" in fields and fields["tipo"] != "tarefa":
            raise TaskError("não é possível mudar o 'tipo' de uma tarefa")
        if "id" in fields:
            raise TaskError("o 'id' de uma tarefa não pode ser alterado")
        if "status" in fields:
            raise TaskError(
                "'status' muda só pelas ações: complete_task, undo_task_completion,"
                " cancel_task, mark_waiting ou resume_task"
            )
        if PLANS in fields:
            raise TaskError(
                "'planejamentos' muda só pelas ações: plan_task, move_task_plan,"
                " replan_task ou cancel_task_plan"
            )
        for key, value in fields.items():
            if not _FIELD_NAME.fullmatch(str(key)):
                raise TaskError(f"nome de campo inválido: {key!r}")
            if value is not None and not isinstance(value, str | int | float | dt.date):
                raise TaskError(f"campo '{key}': use texto, número, data ou null")
        if description is not None:
            description = normalize_newlines(str(description)).strip()
            if history_start(description) >= 0:
                raise TaskError(f"a descrição não pode ter uma linha '{HISTORY_HEADING}'")

        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> list[str] | None:
            changed = []
            was = to_jsonable(doc.data())
            for key, value in fields.items():
                if key == "titulo" and isinstance(value, str):
                    value = value.strip()
                if key == "prazo" and value is None and key in was:
                    edited = doc.set(key, None)
                elif value is None or value == "":
                    edited = doc.delete(key)
                else:
                    if key in DATE_FIELDS:
                        value = yaml_when(value)
                    edited = doc.set(key, value, after=preceding(key))
                if not edited:
                    continue
                if key in SAID_WITH_VALUES:
                    unset = DEFAULT_CATEGORY if key == "categoria" else "nenhum"
                    new = to_jsonable(value) if value not in (None, "") else unset
                    changed.append(f"{key}: {was.get(key) or unset} → {new}")
                else:
                    changed.append(key)
            if description is not None and description != description_of(doc.body):
                start = history_start(doc.body)
                tail = doc.body[start:] if start >= 0 else ""
                doc.body = "\n\n".join(part for part in (description, tail) if part)
                if doc.body and not doc.body.endswith("\n"):
                    doc.body += "\n"
                changed.append("descrição")
            if not changed:
                return None
            history = []
            if fields and not task.is_routine:
                after = self._validate(task.path, TaskDocument.parse(doc.render()))
                if after.recurring and "prazo" in fields and after.deadline is not None:
                    raise TaskError("o prazo é para tarefas únicas; use 'quando' para recorrências")
                if after.recurring and not task.recurring:
                    history = transitions.close_plans(task, doc, "tarefa virou recorrente")
            return [*history, f"editada ({', '.join(changed)})"]

        return self._edit(ref, actor, "update_task", change, resolution="alterada")

    def apply_action(
        self, ref: str, action: str, *, actor: str, occurrence: str | None = None
    ) -> ActionResult:
        """One-tap actions. `occurrence` is what a notification was about: a stale one
        changes nothing."""
        known = {"actor": actor, "expect": occurrence}
        if action in ("done", "resolved"):
            return self.complete(ref, **known)
        if action == "snooze1h":
            return self.snooze_for(ref, "1 hora", **known)
        if action == "tomorrow":
            return self.snooze_for(ref, "1 dia", **known)
        if action == "still_waiting":
            return self.still_waiting(ref, **known)
        if action == "resume":
            return self.resume(ref, **known)
        raise TaskError(f"ação desconhecida: {action}")

    # ---- creation --------------------------------------------------------

    def folder_for(self, link: str | None) -> str | None:
        parsed = parse_link(link)
        if parsed is None:
            return None
        target = parsed[0]
        if "/" in target:
            target = target[:-3] if target.endswith(".md") else target
            return posixpath.dirname(target) or None
        row = self.db.query_one(
            "SELECT path FROM files WHERE path LIKE ? OR path LIKE ? ORDER BY length(path) LIMIT 1",
            (f"%/{target}.md", f"%/_{target}.md"),
        )
        return posixpath.dirname(row["path"]) if row else None

    def create(
        self,
        title: str,
        *,
        actor: str,
        when: str | dt.date | None = None,
        remind_at: str | None = None,
        repeat: str | None = None,
        interval_after_done: str | None = None,
        area: str | None = None,
        project: str | None = None,
        description: str | None = None,
        nag_every: str | None = None,
        nag_max: int | None = None,
        ignore_silence: bool = False,
        due: str | dt.date | None = None,
        category: str | None = None,
        planned_days: Any = None,
    ) -> ActionResult:
        """`when` reminds, `due` is the deadline, `planned_days` are days to work on it."""
        title = (title or "").strip()
        if not title:
            raise TaskError("informe o título da tarefa")
        if repeat and interval_after_done:
            raise TaskError("use 'repeat' ou 'interval_after_done', não os dois")
        if when is not None and isinstance(when, dt.date):
            when = format_when(when)
        if isinstance(due, dt.date):
            due = format_when(due)
        if isinstance(planned_days, str | dt.date):
            planned_days = [planned_days]
        today = self.now().date()
        recurring = bool(repeat or interval_after_done)
        if recurring and (planned_days or due):
            raise TaskError("tarefas recorrentes usam 'when', sem prazo ou planejamentos")
        if not recurring and planned_days is None and not when:
            planned_days = [today]
        days = sorted({day_to_plan(day, today) for day in planned_days or []})
        fm: dict[str, Any] = {
            "tipo": "tarefa",
            "id": self._unique_id(),
            "titulo": title,
            "status": OPEN,
            "modo": RECURRING if recurring else ONCE,
            "categoria": category or DEFAULT_CATEGORY,
            "prazo": due or None,
            "quando": when or None,
            "lembrar": remind_at or None,
            "repetir": repeat or None,
            "intervalo_apos_conclusao": interval_after_done or None,
            "insistir": nag_every or None,
            "insistir_max": nag_max,
            "area": area or None,
            "projeto": project or None,
            "ignorar_silencio": "sim" if ignore_silence else None,
            "criada_em": self.stamp(),
            "criada_por": actor,
        }
        fm = {k: v for k, v in fm.items() if v is not None}
        plans: list[dict[str, Any]] = []
        for day in days:
            plan_id = new_plan_id(fm["id"], str(plans))
            plans.append({"id": plan_id, "dia": day, "status": PLANNED})
        if not recurring:
            fm[PLANS] = to_jsonable(plans)
        task, errors = self.runtime.task_validator.validate("(nova)", fm)
        if not errors and (problem := schedule_error(task, self.runtime.config)):
            errors = [problem]
        if not errors:
            errors = [m for found in task.field_errors.values() for m in found]
        if errors:
            raise TaskError("tarefa inválida: " + "; ".join(errors))

        folder = self.folder_for(project) or self.folder_for(area)
        base = f"{folder}/Tarefas" if folder else self.runtime.config.folder("tarefas_sem_area")
        try:
            wanted = check_writable(f"{base}/{safe_filename(title)}.md", self.runtime.config)
        except InvalidPath as exc:
            raise TaskError(str(exc)) from None
        doc = TaskDocument(has_frontmatter=True)
        for key in FIELD_ORDER:
            if key == PLANS:
                if not recurring and not plans:
                    doc.lines.append(f"{PLANS}: []")
                for plan in plans:
                    doc.add_item(PLANS, plan, after=preceding(PLANS))
            elif key in fm:
                doc.set(key, yaml_when(fm[key]) if key in DATE_FIELDS else fm[key])
        body = normalize_newlines(description or "").strip()
        if history_start(body) >= 0:
            raise TaskError(f"a descrição não pode ter uma linha '{HISTORY_HEADING}'")
        stamp = self.stamp()
        doc.body = append_history(body + "\n" if body else "", stamp, "criada")
        for plan in plans:
            line = f"planejada para {plan['dia'].isoformat()} ({plan['id']})"
            doc.body = append_history(doc.body, stamp, line)
        taken: set[str] = set()  # names the storage refused though the index didn't know them
        with self._creating:
            while True:
                path = unique_path(wanted, lambda p: p in taken or self.vault.exists(p))
                try:
                    meta = self.vault.write_text(
                        path, doc.render(), None, actor=actor, action="create_task", summary=title
                    )
                    break
                except AlreadyExists:
                    if len(taken) >= 20:
                        raise
                    taken.add(path)
        return ActionResult(fm["id"], meta.path, "criada", meta.version)

    def _unique_id(self) -> str:
        while True:
            candidate = new_id()
            if not self.db.query_one("SELECT 1 FROM tasks WHERE id = ?", (candidate,)):
                return candidate

    def ensure_ids(self) -> int:
        """Keep assigning task IDs to hand-made and copied notes as before."""
        rows = self.db.query("SELECT path FROM tasks WHERE id IS NULL")
        for row in rows:
            new = self._unique_id()

            def transform(text: str, new=new) -> str:
                doc = TaskDocument.parse(text)
                doc.set("id", new, after=["tipo"])
                data = doc.data()
                if not data.get("criada_por"):
                    doc.set("criada_por", "obsidian")
                if not data.get("criada_em"):
                    doc.set("criada_em", self.stamp(), before=["criada_por"])
                return doc.render()

            try:
                self.vault.update_text(
                    row["path"],
                    transform,
                    actor="app",
                    action="assign_id",
                    summary=new,
                )
            except NotFound:
                continue
            except (InvalidPath, VersionConflict, FrontmatterError) as exc:
                # one unwritable file must not stop the sync
                log.warning("cannot write an id into %s: %s", row["path"], type(exc).__name__)
        return len(rows)
