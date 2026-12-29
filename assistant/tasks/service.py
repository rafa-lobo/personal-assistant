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
from . import board
from .document import TaskDocument
from .durations import Duration, DurationError
from .model import (
    CANCELLED,
    DONE,
    ONCE,
    OPEN,
    RECURRING,
    WAITING,
    Task,
    as_date,
    format_when,
    new_id,
    parse_when,
)
from .planning import PLAN_DONE, PLANNING_FIELDS, PLANS
from .schedule import (
    follow_up,
    next_occurrence,
    occurrence_key,
    reminder_basis,
    schedule_error,
)

log = logging.getLogger(__name__)
HISTORY_HEADING = "## Histórico"
_FIELD_NAME = re.compile(r"\w(?:[\w .-]*\w)?")
_WIKILINK = re.compile(r"^\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]$")
FIELD_ORDER = [
    "tipo",
    "id",
    "titulo",
    "status",
    "modo",
    "categoria",
    "prazo",
    "planejamentos",
    "quando",
    "lembrar",
    "repetir",
    "intervalo_apos_conclusao",
    "insistir",
    "insistir_max",
    "aguardando_desde",
    "cobrar_em",
    "ultima_conclusao",
    "area",
    "projeto",
    "espaco",
    "formulario",
    "ignorar_silencio",
    "criada_em",
    "criada_por",
]


class TaskError(ValueError):
    pass


DATE_FIELDS = ("prazo", "quando", "aguardando_desde", "ultima_conclusao")


def one_line(text: object) -> str:
    """Free text as one history line: it can neither add entries nor open a section."""
    return " ".join(str(text or "").split())


def new_plan_id(task_id: str, text: str) -> str:
    """An id this note never had, also not in its history: plans that merged are gone."""
    while True:
        candidate = f"{task_id}-plano-{new_id()[:4]}"
        if candidate not in text:
            return candidate


def yaml_when(value: dt.date | dt.datetime | str | None):
    """Value to write for a date field: plain YAML date when there is no time,
    'AAAA-MM-DD HH:MM' text otherwise (matches hand-written vault files)."""
    if isinstance(value, str):
        try:
            value = parse_when(value)
        except ValueError:
            return value
    if isinstance(value, dt.datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    return value


@dataclass
class ActionResult:
    task_id: str | None
    path: str
    message: str


def append_history(body: str, stamp: str, text: str) -> str:
    """Append '- stamp: text' at the end of the '## Histórico' section (created if missing)."""
    line = f"- {stamp}: {text}"
    lines = body.split("\n")
    try:
        start = next(i for i, ln in enumerate(lines) if ln.strip() == HISTORY_HEADING)
    except StopIteration:
        trimmed = body.rstrip("\n")
        sep = "\n\n" if trimmed else ""
        return f"{trimmed}{sep}{HISTORY_HEADING}\n{line}\n"
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if re.match(r"^#{1,2} ", lines[i]):
            end = i
            break
    insert_at = end
    while insert_at > start + 1 and not lines[insert_at - 1].strip():
        insert_at -= 1
    lines.insert(insert_at, line)
    out = "\n".join(lines)
    return out if out.endswith("\n") else out + "\n"


def history_entries(body: str) -> list[str]:
    lines = body.split("\n")
    out, inside = [], False
    for ln in lines:
        if ln.strip() == HISTORY_HEADING:
            inside = True
            continue
        if inside and re.match(r"^#{1,2} ", ln):
            break
        if inside and ln.startswith("- "):
            out.append(ln[2:])
    return out


def history_start(body: str) -> int:
    """Where the history section starts, or -1."""
    pos = 0
    for line in body.split("\n"):
        if line.strip() == HISTORY_HEADING:
            return pos
        pos += len(line) + 1
    return -1


def description_of(body: str) -> str:
    idx = history_start(body)
    return (body[:idx] if idx >= 0 else body).strip()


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

    def list(self, filter_: str = "all", limit: int = 200) -> list[dict[str, Any]]:
        today = self.now().date().isoformat()
        tomorrow = (self.now().date() + dt.timedelta(days=1)).isoformat()
        where = {
            "today": "status = 'aberta' AND due_at >= :today AND due_at < :tomorrow",
            "overdue": "status = 'aberta' AND due_at < :today",
            "waiting": "status = 'aguardando'",
            "upcoming": "status = 'aberta' AND (due_at >= :tomorrow OR due_at IS NULL)",
            "recurring": "mode = 'recorrente' AND status IN ('aberta', 'aguardando')",
            "done": "status IN ('feita', 'cancelada')",
            "all": "1 = 1",
        }.get(filter_)
        if where is None:
            raise TaskError(
                f"filtro inválido: {filter_}"
                " (use today, overdue, waiting, upcoming, recurring, all)"
            )
        if filter_ not in ("recurring", "all"):
            where += " AND form IS NULL"
        order = "f.modified_at DESC" if filter_ == "done" else "t.due_at IS NULL, t.due_at, t.title"
        rows = self.db.query(
            f"SELECT t.*, f.modified_at FROM tasks t JOIN files f ON f.path = t.path"
            f" WHERE {where}"
            f" ORDER BY {order} LIMIT :limit",
            {"today": today, "tomorrow": tomorrow, "limit": limit},
        )
        return [dict(r) for r in rows]

    # ---- screens ---------------------------------------------------------

    def rows(self, where: str = "1 = 1", params: tuple | dict = ()) -> list[dict[str, Any]]:
        """Indexed tasks, each with all its plans. No limit: the screens show every task."""
        found = self.db.query(
            f"SELECT t.*, f.modified_at FROM tasks t JOIN files f ON f.path = t.path WHERE {where}",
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
            "t.form IS NULL AND (t.status IN ('aberta', 'aguardando') OR t.path IN"
            " (SELECT path FROM task_plans WHERE day = :day AND status = :done))",
            {"day": today.isoformat(), "done": PLAN_DONE},
        )
        return board.today_board(found, today)

    def deadline_board(self) -> list[tuple[dt.date | None, list[dict[str, Any]]]]:
        return board.deadline_board(self.active_rows())

    def reminder_board(self) -> board.Reminders:
        return board.reminder_board(self.active_rows(), self.now().date())

    def counts(self) -> dict[str, int]:
        return {f: len(self.list(f)) for f in ("today", "overdue", "waiting")}

    # ---- writing helpers -------------------------------------------------

    def _edit(
        self,
        ref: str,
        actor: str,
        action: str,
        change: Callable[[Task, TaskDocument, dt.datetime], str | None],
        *,
        resolution: str | None = None,
        expect: str | None = None,
    ) -> ActionResult:
        """One read-modify-write of a task.

        `resolution` closes the open reminder occurrence, and only if the edit moved the
        reminder. `expect` is the occurrence a notification was about.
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
            note = change(task, doc, now)
            if not note:
                return text
            done["message"] = note
            if not task.is_routine:
                doc.body = append_history(doc.body, now.strftime("%Y-%m-%d %H:%M"), one_line(note))
            new_text = doc.render()
            written = TaskDocument.parse(new_text)
            after = self._validate(path, written)  # never write an invalid task
            new_raw = to_jsonable(written.data())
            for name in PLANNING_FIELDS:
                # What was typed wrong by hand may stay; the app doesn't write more of it.
                if name in after.field_errors and raw.get(name) != new_raw.get(name):
                    raise TaskError("tarefa inválida: " + "; ".join(after.field_errors[name]))
            cfg = self.runtime.config
            done["moved"] = reminder_basis(task, cfg) != reminder_basis(after, cfg)
            return new_text

        try:
            self.vault.update_text(path, transform, actor=actor, action=action, summary=action)
        except NotFound:
            raise TaskError(f"arquivo da tarefa não encontrado: {path}") from None
        except InvalidPath as exc:
            raise TaskError(str(exc)) from None
        if resolution and row["id"] and done.get("moved"):
            self.resolve_occurrences(row["id"], resolution)
        return ActionResult(row["id"], path, done.get("message", "sem alterações"))

    def resolve_occurrences(self, task_id: str, resolution: str) -> None:
        self.db.execute(
            "UPDATE reminder_occurrences SET resolution = ?, resolved_at = ?"
            " WHERE task_id = ? AND resolution IS NULL",
            (resolution, dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), task_id),
        )

    @staticmethod
    def _with_note(text: str, note: str | None) -> str:
        return f"{text} ({one_line(note)})" if note and note.strip() else text

    # ---- transitions -----------------------------------------------------

    def complete(
        self, ref: str, note: str | None = None, *, actor: str, expect: str | None = None
    ) -> ActionResult:
        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> str | None:
            if not task.active:
                raise TaskError(f"a tarefa já está '{task.status}'")
            if not task.recurring:
                doc.set("status", DONE)
                return self._with_note("concluída", note)
            nxt = next_occurrence(task, now.date())
            doc.set("ultima_conclusao", now.date(), after=["intervalo_apos_conclusao", "repetir"])
            if task.status == WAITING:
                doc.set("status", OPEN)
                doc.delete("aguardando_desde")
            if nxt is None:
                doc.set("status", DONE)
                return self._with_note("concluída (repetição encerrada)", note)
            doc.set("quando", yaml_when(nxt), after=["modo"])
            return self._with_note(f"concluída; próxima em {format_when(nxt)}", note)

        return self._edit(ref, actor, "complete_task", change, resolution="feita", expect=expect)

    def snooze(
        self,
        ref: str,
        until: str | dt.date | dt.datetime,
        *,
        actor: str,
        expect: str | None = None,
    ) -> ActionResult:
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
                    doc.set("lembrar", target.strftime("%H:%M"), after=["quando", "modo"])
                return f"cobrança adiada para {format_when(target)}"
            doc.set("quando", yaml_when(target), after=["modo"])
            return f"adiada para {format_when(target)}"

        return self._edit(ref, actor, "snooze_task", change, resolution="adiada", expect=expect)

    def snooze_for(
        self, ref: str, span: str, *, actor: str, expect: str | None = None
    ) -> ActionResult:
        try:
            d = Duration.parse(span)
        except DurationError as exc:
            raise TaskError(str(exc)) from None
        target = d.add(self.now()) if d.is_subday else d.add(self.now().date())
        return self.snooze(ref, target, actor=actor, expect=expect)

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

        return self._edit(ref, actor, "still_waiting", change, resolution="adiada", expect=expect)

    def resume(
        self, ref: str, note: str | None = None, *, actor: str, expect: str | None = None
    ) -> ActionResult:
        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> str | None:
            if task.status == OPEN:
                raise TaskError("a tarefa já está aberta")
            doc.set("status", OPEN)
            doc.delete("aguardando_desde")
            return self._with_note("retomada", note)

        return self._edit(ref, actor, "resume_task", change, resolution="alterada", expect=expect)

    def cancel(self, ref: str, reason: str, *, actor: str) -> ActionResult:
        if not reason or not str(reason).strip():
            raise TaskError("informe o motivo do cancelamento")

        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> str | None:
            if task.status == CANCELLED:
                raise TaskError("a tarefa já está cancelada")
            doc.set("status", CANCELLED)
            return f"cancelada: {one_line(reason)}"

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
        for key, value in fields.items():
            if not _FIELD_NAME.fullmatch(str(key)):
                raise TaskError(f"nome de campo inválido: {key!r}")
            if value is not None and not isinstance(value, str | int | float | dt.date):
                raise TaskError(f"campo '{key}': use texto, número, data ou null")
        if description is not None:
            description = normalize_newlines(str(description)).strip()
            if history_start(description) >= 0:
                raise TaskError(f"a descrição não pode ter uma linha '{HISTORY_HEADING}'")

        def change(task: Task, doc: TaskDocument, now: dt.datetime) -> str | None:
            changed = []
            for key, value in fields.items():
                if value is None or value == "":
                    if doc.delete(key):
                        changed.append(key)
                else:
                    if key in DATE_FIELDS:
                        value = yaml_when(value)
                    if doc.set(key, value, after=_preceding(key)):
                        changed.append(key)
            if description is not None and description != description_of(doc.body):
                start = history_start(doc.body)
                tail = doc.body[start:] if start >= 0 else ""
                doc.body = "\n\n".join(part for part in (description, tail) if part)
                if doc.body and not doc.body.endswith("\n"):
                    doc.body += "\n"
                changed.append("descrição")
            return f"editada ({', '.join(changed)})" if changed else None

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
    ) -> ActionResult:
        title = one_line(title)
        if not title:
            raise TaskError("informe o título da tarefa")
        if repeat and interval_after_done:
            raise TaskError("use 'repeat' ou 'interval_after_done', não os dois")
        if when is not None and isinstance(when, dt.date):
            when = format_when(when)
        fm: dict[str, Any] = {
            "tipo": "tarefa",
            "id": self._unique_id(),
            "titulo": title,
            "status": OPEN,
            "modo": RECURRING if (repeat or interval_after_done) else ONCE,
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
        if fm["modo"] == RECURRING and not fm["quando"]:
            fm["quando"] = self.now().date().isoformat()
        fm = {k: v for k, v in fm.items() if v is not None}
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
            if key in fm:
                doc.set(key, yaml_when(fm[key]) if key in DATE_FIELDS else fm[key])
        body = normalize_newlines(description or "").strip()
        doc.body = append_history(body + "\n" if body else "", self.stamp(), "criada")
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
        return ActionResult(fm["id"], meta.path, "criada")

    def _unique_id(self) -> str:
        while True:
            candidate = new_id()
            if not self.db.query_one("SELECT 1 FROM tasks WHERE id = ?", (candidate,)):
                return candidate

    def ensure_ids(self) -> int:
        """Write the ids that tasks and plans lack (hand-made or copied files)."""
        rows = self.db.query(
            "SELECT path, id FROM tasks WHERE id IS NULL"
            " OR path IN (SELECT path FROM task_plans WHERE id IS NULL)"
        )
        for row in rows:
            new = self._unique_id() if row["id"] is None else None

            def transform(text: str, new=new) -> str:
                doc = TaskDocument.parse(text)
                if new:
                    doc.set("id", new, after=["tipo"])
                    data = doc.data()
                    if not data.get("criada_por"):
                        doc.set("criada_por", "obsidian")
                    if not data.get("criada_em"):
                        doc.set("criada_em", self.stamp(), before=["criada_por"])
                task, errors = self.runtime.task_validator.validate("", to_jsonable(doc.data()))
                if task and not errors and task.id and PLANS not in task.field_errors:
                    for index, plan in enumerate(task.plans):
                        if plan.id is None:
                            plan_id = new_plan_id(task.id, doc.render())
                            doc.set_item(PLANS, index, "id", plan_id)
                return doc.render()

            try:
                self.vault.update_text(
                    row["path"],
                    transform,
                    actor="app",
                    action="assign_id",
                    summary=new or "planejamentos",
                )
            except NotFound:
                continue
            except (InvalidPath, VersionConflict, FrontmatterError) as exc:
                # one unwritable file must not stop the sync
                log.warning("cannot write an id into %s: %s", row["path"], type(exc).__name__)
        return len(rows)


def _preceding(key: str) -> list[str]:
    if key in FIELD_ORDER:
        return FIELD_ORDER[: FIELD_ORDER.index(key)]
    return FIELD_ORDER
