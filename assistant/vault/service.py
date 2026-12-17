"""The single write path to the vault.

Every write goes through `Vault`: it refuses protected paths (see `paths`),
writes to storage with a version check, reindexes the file at once and records
the operation in the audit log.
Nothing is ever deleted: "delete" moves the file to the trash folder.
"""

from __future__ import annotations

import datetime as dt
import logging
import posixpath
from collections.abc import Callable

from ..index.indexer import Indexer
from ..runtime import Runtime
from ..storage.base import (
    AlreadyExists,
    FileMeta,
    NotFound,
    Storage,
    VersionConflict,
    normalize_path,
)
from .frontmatter import normalize_newlines
from .paths import check_changeable, check_writable, in_trash

log = logging.getLogger(__name__)

INVALID_NAME_CHARS = '\\/:*?"<>|'


class Vault:
    def __init__(self, storage: Storage, db, indexer: Indexer, runtime: Runtime):
        self.storage = storage
        self.db = db
        self.indexer = indexer
        self.runtime = runtime

    # ---- reading -------------------------------------------------------

    def read_text(self, path: str) -> tuple[str, FileMeta]:
        data, meta = self.storage.read(path)
        return normalize_newlines(data.decode("utf-8")), meta

    def exists(self, path: str) -> bool:
        return self.storage.stat(path) is not None

    # ---- writing -------------------------------------------------------

    def write_text(
        self,
        path: str,
        text: str,
        expected_version: str | None,
        *,
        actor: str,
        action: str,
        summary: str = "",
        finance: bool = False,
    ) -> FileMeta:
        check_writable(path, self.runtime.config, finance=finance)
        data = normalize_newlines(text).encode("utf-8")
        meta = self.storage.write(path, data, expected_version)
        self.indexer.index(meta, data)
        self.audit(actor, action, meta.path, summary)
        return meta

    def update_text(
        self,
        path: str,
        transform: Callable[[str], str],
        *,
        actor: str,
        action: str,
        summary: str = "",
        create: Callable[[], str] | None = None,
        finance: bool = False,
    ) -> FileMeta:
        """Read-modify-write with optimistic concurrency.

        `transform` is reapplied once on a version conflict (re-reading the file),
        so it must only change what the operation is about. `create` builds the
        initial text when the file does not exist. `finance` is only for the
        finance service (see `paths.check_changeable`).
        """
        check_writable(path, self.runtime.config, finance=finance)
        for attempt in range(2):
            try:
                text, meta = self.read_text(path)
                version: str | None = meta.version
            except NotFound:
                if create is None:
                    raise
                text, version = create(), None
            new_text = transform(text)
            if version is not None and new_text == text:
                return meta
            try:
                return self.write_text(
                    path,
                    new_text,
                    version,
                    actor=actor,
                    action=action,
                    summary=summary,
                    finance=finance,
                )
            except (VersionConflict, AlreadyExists):
                if attempt == 1:
                    raise
                log.info("version conflict on %s, retrying once", path)
        raise AssertionError("unreachable")

    def move(self, source: str, destination: str, *, actor: str, action: str = "move") -> FileMeta:
        source = normalize_path(source)  # resolve ".." before asking whether it is in the trash
        if not in_trash(source, self.runtime.config):  # moving out of the trash restores
            check_changeable(source, self.runtime.config)
        check_writable(destination, self.runtime.config)
        return self._move(source, destination, actor, action)

    def _move(self, source: str, destination: str, actor: str, action: str) -> FileMeta:
        meta = self.storage.move(source, destination)
        self.indexer.remove(source)
        self.indexer.index(meta)
        self.audit(actor, action, meta.path, f"de {source}")
        return meta

    def trash(self, path: str, *, actor: str) -> FileMeta:
        path = check_changeable(path, self.runtime.config)
        today = dt.datetime.now(self.runtime.tz).date().isoformat()
        base = f"{self.runtime.config.folder('lixeira')}/{today}/{path}"
        destination = unique_path(base, self.exists)
        return self._move(path, destination, actor, "delete")

    def audit(self, actor: str, action: str, path: str | None, summary: str = "") -> None:
        self.db.execute(
            "INSERT INTO audit_log (at, actor, action, path, summary) VALUES (?, ?, ?, ?, ?)",
            (dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), actor, action, path, summary),
        )


def unique_path(path: str, exists: Callable[[str], bool]) -> str:
    """'a/b.md' -> 'a/b (2).md', 'a/b (3).md'... until free."""
    if not exists(path):
        return path
    stem, ext = posixpath.splitext(path)
    n = 2
    while exists(f"{stem} ({n}){ext}"):
        n += 1
    return f"{stem} ({n}){ext}"


def safe_filename(title: str) -> str:
    name = "".join("-" if c in INVALID_NAME_CHARS or ord(c) < 32 else c for c in title)
    name = name.strip(" .")  # a leading dot would make a hidden file
    return name or "Sem título"
