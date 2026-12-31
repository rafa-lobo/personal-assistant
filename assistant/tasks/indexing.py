"""Index handler for `tipo: tarefa` files: validates and fills the `tasks` table."""

from __future__ import annotations

import sqlite3

from ..runtime import Runtime
from ..vault.frontmatter import Document
from .checklist import progress
from .model import NO_FOLLOW_UP, format_when
from .schedule import due_moment, schedule_error


def _held_before(conn: sqlite3.Connection, task_id: str) -> str | None:
    """During a full reindex: the path that held this id before it started."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_temp_master WHERE name = 'previous_task_ids'"
    ).fetchone()
    if not exists:
        return None
    row = conn.execute(
        "SELECT path FROM temp.previous_task_ids WHERE id = ?", (task_id,)
    ).fetchone()
    return row[0] if row else None


def make_task_handler(runtime: Runtime):
    def handler(conn: sqlite3.Connection, path: str, fm: dict, text: str) -> list[str]:
        task, errors = runtime.task_validator.validate(path, fm)
        if errors:
            return errors
        if problem := schedule_error(task, runtime.config):
            return [problem]
        warnings = [message for found in task.field_errors.values() for message in found]
        task_id = task.id
        if task_id:
            other = conn.execute(
                "SELECT path FROM tasks WHERE id = ? AND path != ?", (task_id, path)
            ).fetchone()
            if other and _held_before(conn, task_id) == path:
                # Full reindex: this file had the id and a copy was indexed first.
                conn.execute("UPDATE tasks SET id = NULL WHERE path = ?", (other[0],))
            elif other:
                # A copied file: the app gives this one a new id on the next sync.
                warnings.append(f"id repetido ({task_id}) com {other[0]}; um novo id será gravado")
                task_id = None
        due = None if task.is_routine else due_moment(task, runtime.config)
        conn.execute(
            "INSERT OR REPLACE INTO tasks (path, id, title, status, mode, when_value, remind_at,"
            " repeat, interval_after_done, nag_every, nag_max, waiting_since, follow_up, last_done,"
            " area, project, form, ignore_silence, created_at, created_by, due_at,"
            " category, deadline, invalid_fields, waiting_for, checklist_done, checklist_total)"
            f" VALUES ({', '.join('?' * 27)})",
            (
                path,
                task_id,
                task.title,
                task.status,
                task.mode,
                format_when(task.when),
                task.remind.strftime("%H:%M") if task.remind else None,
                task.repeat,
                str(task.interval) if task.interval else None,
                "não" if task.nag_off else (str(task.nag) if task.nag else None),
                task.nag_max,
                format_when(task.waiting_since),
                NO_FOLLOW_UP if task.follow_up_off else str(task.follow_up or "") or None,
                format_when(task.last_done),
                task.area,
                task.project,
                task.form,
                int(task.ignore_silence),
                task.created_at,
                task.created_by,
                due.strftime("%Y-%m-%d %H:%M") if due else None,
                task.category,
                task.deadline.isoformat() if task.deadline else None,
                ",".join(sorted(task.field_errors)) or None,
                task.waiting_for,
                *progress(Document.parse(text).body),
            ),
        )
        conn.execute("DELETE FROM task_plans WHERE path = ?", (path,))
        conn.executemany(
            "INSERT INTO task_plans (path, id, day, status, minutes) VALUES (?, ?, ?, ?, ?)",
            [(path, p.id, p.day.isoformat(), p.status, p.minutes) for p in task.plans],
        )
        return warnings

    def remove(conn: sqlite3.Connection, path: str) -> None:
        conn.execute("DELETE FROM tasks WHERE path = ?", (path,))
        conn.execute("DELETE FROM task_plans WHERE path = ?", (path,))

    return handler, remove
