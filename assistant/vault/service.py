"""The single write path to the vault.

Every write goes through `Vault`: it writes to storage with a version check,
reindexes the file at once and records the operation in the audit log.
Nothing is ever deleted: "delete" moves the file to the trash folder.
"""

from __future__ import annotations

import datetime as dt
import logging
import posixpath
from collections.abc import Callable

from ..index.indexer import Indexer
from ..runtime import Runtime
from ..storage.base import AlreadyExists, FileMeta, NotFound, Storage, VersionConflict
from .frontmatter import normalize_newlines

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
    ) -> FileMeta:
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
    ) -> FileMeta:
        """Read-modify-write with optimistic concurrency.

        `transform` is reapplied once on a version conflict (re-reading the file),
        so it must only change what the operation is about. `create` builds the
        initial text when the file does not exist.
        """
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
                    path, new_text, version, actor=actor, action=action, summary=summary
                )
            except (VersionConflict, AlreadyExists):
                if attempt == 1:
                    raise
                log.info("version conflict on %s, retrying once", path)
        raise AssertionError("unreachable")

    def move(self, source: str, destination: str, *, actor: str, action: str = "move") -> FileMeta:
        meta = self.storage.move(source, destination)
        self.indexer.remove(source)
        self.indexer.index(meta)
        self.audit(actor, action, meta.path, f"de {source}")
        return meta

    def trash(self, path: str, *, actor: str) -> FileMeta:
        today = dt.datetime.now(self.runtime.tz).date().isoformat()
        base = f"{self.runtime.config.folder('lixeira')}/{today}/{path}"
        destination = unique_path(base, self.exists)
        return self.move(path, destination, actor=actor, action="delete")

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
    name = "".join("-" if c in INVALID_NAME_CHARS else c for c in title).strip().rstrip(".")
    return name or "Sem título"
