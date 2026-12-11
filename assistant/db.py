"""SQLite access and numbered SQL migrations (assistant/migrations/NNN_name.sql)."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


class Database:
    """One SQLite connection per thread, reused; transactions nest (only the
    outermost `connect()` commits or rolls back)."""

    def __init__(self, path: Path | str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")  # durable with WAL; no fsync per commit
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Yield this thread's connection; commits on success, rolls back on error."""
        local = self._local
        if getattr(local, "conn", None) is None:
            local.conn, local.depth = self._open(), 0
        conn = local.conn
        local.depth += 1
        try:
            yield conn
            if local.depth == 1:
                conn.commit()
        except BaseException:
            if local.depth == 1:
                conn.rollback()
            raise
        finally:
            local.depth -= 1

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def query(self, sql: str, params: tuple | dict = ()) -> list[sqlite3.Row]:
        with self.connect() as conn:
            return conn.execute(sql, params).fetchall()

    def query_one(self, sql: str, params: tuple | dict = ()) -> sqlite3.Row | None:
        with self.connect() as conn:
            return conn.execute(sql, params).fetchone()

    def execute(self, sql: str, params: tuple | dict = ()) -> None:
        with self.connect() as conn:
            conn.execute(sql, params)

    def migrate(self) -> list[str]:
        """Apply pending migrations in order. Returns the names applied."""
        applied: list[str] = []
        with self.connect() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "name TEXT PRIMARY KEY, applied_at TEXT DEFAULT CURRENT_TIMESTAMP)"
            )
            done = {r["name"] for r in conn.execute("SELECT name FROM schema_migrations")}
            for script in sorted(MIGRATIONS_DIR.glob("*.sql")):
                if script.name in done:
                    continue
                conn.executescript(script.read_text(encoding="utf-8"))
                conn.execute("INSERT INTO schema_migrations (name) VALUES (?)", (script.name,))
                applied.append(script.name)
        return applied
