"""Index of the vault in SQLite: files, full-text search, check-ins, problems.

Everything here is derived from the files and can be rebuilt with `reindex`.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import posixpath
import sqlite3
from collections.abc import Callable

from ..checkin.daily import daily_path_regex, normalize_status
from ..runtime import Runtime
from ..storage.base import Change, FileMeta, NotFound, Storage, is_ignored
from ..tasks.document import TaskDocument
from ..vault.frontmatter import (
    Document,
    FrontmatterError,
    frontmatter_hint,
    normalize_newlines,
    to_jsonable,
)
from ..vault.paths import in_shared_export, in_trash, search_excluded, within

log = logging.getLogger(__name__)

INDEX_TABLES = (
    "files",
    "notes_fts",
    "checkins",
    "problems",
    "tasks",
    "task_plans",
    "finance_accounts",
    "finance_recurrences",
    "finance_categories",
    "finance_transactions",
    "finance_balances",
    "finance_bills",
    "finance_sources",
)

# Type handlers index typed files (e.g. tasks). They receive the connection,
# path, parsed frontmatter and text, and return validation messages (empty = valid).
TypeHandler = Callable[[sqlite3.Connection, str, dict, str], list[str]]
# Path handlers index files known by where they are (e.g. CSV ledgers). They receive
# the connection, path and text, and ignore paths that aren't theirs.
PathHandler = Callable[[sqlite3.Connection, str, str], list[str]]
# Called when a path leaves the index, to drop rows owned by the handlers.
RemoveHook = Callable[[sqlite3.Connection, str], None]


def _now() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _task_with_impossible_date(doc: Document) -> dict | None:
    try:
        found = to_jsonable(TaskDocument(doc.lines, doc.body, doc.has_frontmatter).data())
    except FrontmatterError:
        return None
    return found if found.get("tipo") == "tarefa" else None


class Indexer:
    def __init__(self, db, storage: Storage, runtime: Runtime):
        self.db = db
        self.storage = storage
        self.runtime = runtime
        self.type_handlers: dict[str, TypeHandler] = {}
        self.path_handlers: list[PathHandler] = []
        self.remove_hooks: list[RemoveHook] = []
        self._rule_roots: frozenset[str] | None = None

    # ---- public API ------------------------------------------------------

    def sync(self) -> int:
        """Apply storage changes since the last call. Returns the number applied."""
        changes = self.storage.changes()
        self.apply_changes(changes)
        self.apply_path_rules({c.path for c in changes})
        ack = getattr(self.storage, "ack", None)  # remote storage re-delivers unacked changes
        if ack is not None:
            ack(changes)
        return len(changes)

    def clear(self) -> None:
        """Forget the whole index (used when the vault folder changes)."""
        with self.db.connect() as conn:
            for table in INDEX_TABLES:
                conn.execute(f"DELETE FROM {table}")

    def apply_changes(self, changes: list[Change]) -> None:
        watched = self.runtime.watched_paths()
        # Configuration first, so the rest is indexed with the current schema.
        ordered = sorted(changes, key=lambda c: (c.path not in watched, c.path))
        for change in ordered:
            if is_ignored(change.path):
                continue
            if change.deleted:
                self.remove(change.path)
            elif change.meta is not None:
                self.index(change.meta)
        if changes:
            self.refresh_conflicts()

    def apply_path_rules(self, fresh: set[str] | frozenset[str] = frozenset()) -> None:
        """Re-index the folders with special indexing rules, when the config moves those
        rules. On startup also every typed note: the index may come from another version
        of the app, and remote storage only reports files that changed since. `fresh`
        paths were just indexed by this version."""
        config = self.runtime.config
        roots = frozenset(
            [config.folder("lixeira"), config.folder("financas"), *search_excluded(config)]
        )
        if roots == self._rule_roots:
            return
        startup = self._rule_roots is None
        affected = roots | (self._rule_roots or frozenset())
        rows = self.db.query("SELECT path, item_id, version, size, is_text, type FROM files")
        for row in rows:
            path = row["path"]
            typed = startup and row["type"] in self.type_handlers and path not in fresh
            if in_shared_export(path, config) or (
                row["is_text"] and (typed or any(within(path, root) for root in affected))
            ):
                meta = FileMeta(row["path"], row["version"], row["size"], item_id=row["item_id"])
                self.index(meta, reload_runtime=False)
        if startup:  # an older app removes a task without knowing of its plans
            self.db.execute("DELETE FROM task_plans WHERE path NOT IN (SELECT path FROM tasks)")
        self._rule_roots = roots

    def reindex_all(self) -> dict[str, int]:
        with self.db.connect() as conn:
            # Who held each task id, so a copy indexed first cannot take it over
            # (see tasks.indexing). Temp table: lives on this thread's connection.
            conn.execute("CREATE TEMP TABLE IF NOT EXISTS previous_task_ids (path TEXT, id TEXT)")
            conn.execute("DELETE FROM temp.previous_task_ids")
            conn.execute(
                "INSERT INTO temp.previous_task_ids SELECT path, id FROM tasks WHERE id IS NOT NULL"
            )
            for table in INDEX_TABLES:
                conn.execute(f"DELETE FROM {table}")
        self.runtime.reload()
        watched = self.runtime.watched_paths()
        metas = sorted(self.storage.list_all(), key=lambda m: (m.path not in watched, m.path))
        for meta in metas:
            if not is_ignored(meta.path):
                self.index(meta, reload_runtime=False)
        with self.db.connect() as conn:
            conn.execute("DROP TABLE IF EXISTS temp.previous_task_ids")
        mark = getattr(self.storage, "mark_indexed", None)
        if mark is not None:
            mark(metas)
        with self.db.connect() as conn:
            self._record_runtime_problems(conn)
        self.refresh_conflicts()
        return self.counts()

    def counts(self) -> dict[str, int]:
        with self.db.connect() as conn:
            return {
                t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in INDEX_TABLES
            }

    def index(self, meta: FileMeta, data: bytes | None = None, reload_runtime: bool = True) -> None:
        path = meta.path
        if in_shared_export(path, self.runtime.config):
            self.remove(path)
            return
        if not meta.is_text:
            with self.db.connect() as conn:
                self._clear_path(conn, path)
                self._upsert_file(conn, meta, None, None, None, None)
            return
        if data is None:
            try:
                data, meta = self.storage.read(path)
            except NotFound:
                self.remove(path)
                return
        problems: list[tuple[str, str]] = []
        try:
            text = normalize_newlines(data.decode("utf-8"))
        except UnicodeDecodeError:
            text = None
            problems.append(("leitura", "arquivo não está em UTF-8"))

        fm: dict = {}
        if text is not None and path.endswith(".md") and (hint := frontmatter_hint(text)):
            problems.append(("leitura", hint))
        if text is not None and path.endswith(".md"):
            doc = Document.parse(text)
            try:
                fm = to_jsonable(doc.data())
            except FrontmatterError as exc:
                if (task_fm := _task_with_impossible_date(doc)) is None:
                    problems.append(("leitura", str(exc)))
                else:  # still a task, and still reminds: validation names the field
                    fm = task_fm
                    message = "há uma data que não existe no frontmatter; corrija na nota"
                    problems.append(("validacao", message))
            for key in doc.duplicate_keys():
                problems.append(("validacao", f"chave repetida no frontmatter: {key}"))

        ftype = fm.get("tipo") if isinstance(fm.get("tipo"), str) else None
        title = (
            fm.get("titulo") or fm.get("title") or posixpath.splitext(posixpath.basename(path))[0]
        )
        content_hash = hashlib.sha256(data).hexdigest()

        if reload_runtime and path in self.runtime.watched_paths():
            before = (self.runtime.schema, self.runtime.task_validator)
            self.runtime.reload()
            after = (self.runtime.schema, self.runtime.task_validator)
            schema_changed = any(a is not b for a, b in zip(before, after, strict=True))
        else:
            schema_changed = False

        with self.db.connect() as conn:
            self._clear_path(conn, path)
            self._upsert_file(conn, meta, content_hash, ftype, str(title), fm)
            if text is not None:
                excluded = search_excluded(self.runtime.config)
                if not any(within(path, folder) for folder in excluded):
                    conn.execute(
                        "INSERT INTO notes_fts (path, title, body) VALUES (?, ?, ?)",
                        (path, str(title), text),
                    )
                self._index_checkin(conn, path, fm)
            if (
                ftype in self.type_handlers
                and not in_trash(path, self.runtime.config)  # trashed tasks are not tasks
                and not any(k == "leitura" for k, _ in problems)
            ):
                for msg in self.type_handlers[ftype](conn, path, fm, text or ""):
                    problems.append(("validacao", msg))
            if text is not None and not in_trash(path, self.runtime.config):
                for path_handler in self.path_handlers:
                    for msg in path_handler(conn, path, text):
                        problems.append(("validacao", msg))
            for kind, msg in problems:
                self._add_problem(conn, path, kind, msg)
            if reload_runtime and path in self.runtime.watched_paths():
                self._record_runtime_problems(conn)

        if schema_changed:
            self._reindex_dependents()

    def remove(self, path: str) -> None:
        with self.db.connect() as conn:
            self._clear_path(conn, path)
            conn.execute("DELETE FROM files WHERE path = ?", (path,))

    def refresh_conflicts(self) -> None:
        """Flag OneDrive conflict copies: '<name>-<MACHINE>.<ext>' next to '<name>.<ext>'."""
        machines = self.runtime.config.machine_names
        with self.db.connect() as conn:
            conn.execute("DELETE FROM problems WHERE kind = 'conflito'")
            if not machines:
                return
            paths = {r[0] for r in conn.execute("SELECT path FROM files")}
            for path in sorted(paths):
                stem, ext = posixpath.splitext(path)
                for machine in machines:
                    suffix = f"-{machine}"
                    if stem.endswith(suffix) and stem[: -len(suffix)] + ext in paths:
                        original = stem[: -len(suffix)] + ext
                        self._add_problem(
                            conn, path, "conflito", f"cópia de conflito de {original}"
                        )

    # ---- internals -------------------------------------------------------

    def _clear_path(self, conn: sqlite3.Connection, path: str) -> None:
        conn.execute("DELETE FROM notes_fts WHERE path = ?", (path,))
        conn.execute("DELETE FROM checkins WHERE path = ?", (path,))
        conn.execute("DELETE FROM problems WHERE path = ? AND kind != 'conflito'", (path,))
        for hook in self.remove_hooks:
            hook(conn, path)

    def _upsert_file(self, conn, meta: FileMeta, content_hash, ftype, title, fm) -> None:
        conn.execute(
            "INSERT INTO files (path, item_id, version, content_hash, is_text, size, modified_at,"
            " type, title, frontmatter) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(path) DO UPDATE SET item_id=excluded.item_id, version=excluded.version,"
            " content_hash=excluded.content_hash, is_text=excluded.is_text, size=excluded.size,"
            " modified_at=excluded.modified_at, type=excluded.type, title=excluded.title,"
            " frontmatter=excluded.frontmatter",
            (
                meta.path,
                meta.item_id,
                meta.version,
                content_hash,
                int(meta.is_text),
                meta.size,
                meta.modified_at.strftime("%Y-%m-%dT%H:%M:%SZ") if meta.modified_at else None,
                ftype,
                title,
                json.dumps(fm, ensure_ascii=False, sort_keys=True) if fm is not None else None,
            ),
        )

    def _add_problem(self, conn, path: str, kind: str, message: str) -> None:
        conn.execute(
            "INSERT INTO problems (path, kind, message, detected_at) VALUES (?, ?, ?, ?)",
            (path, kind, message, _now()),
        )

    def _record_runtime_problems(self, conn) -> None:
        for path in self.runtime.watched_paths():
            conn.execute("DELETE FROM problems WHERE path = ? AND kind = 'leitura'", (path,))
        for path, msg in self.runtime.errors.items():
            self._add_problem(conn, path, "leitura", msg)

    def _index_checkin(self, conn, path: str, fm: dict) -> None:
        schema = self.runtime.schema
        m = daily_path_regex(self.runtime.config.folder("checkins")).match(path)
        if not m or schema is None:
            return
        statuses = {
            name: normalize_status(fm.get(k.status_key)) if k.status_key else None
            for name, k in schema.kinds.items()
        }
        workday = fm.get(schema.workday_key)
        conn.execute(
            "INSERT OR REPLACE INTO checkins (date, path, mode, workday, statuses, fields)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                m.group("data"),
                path,
                fm.get(schema.mode_key),
                None if workday is None else int(bool(workday)),
                json.dumps(statuses, sort_keys=True),
                json.dumps(fm, ensure_ascii=False, sort_keys=True),
            ),
        )

    def _reindex_dependents(self) -> None:
        """Configuration changed: re-index files whose derived rows depend on it
        (daily check-ins and typed files such as tasks)."""
        regex = daily_path_regex(self.runtime.config.folder("checkins"))
        rows = self.db.query(
            "SELECT path, item_id, version, size, type FROM files WHERE is_text = 1"
        )
        for row in rows:
            if regex.match(row["path"]) or row["type"] in self.type_handlers:
                meta = FileMeta(row["path"], row["version"], row["size"], item_id=row["item_id"])
                self.index(meta, reload_runtime=False)
