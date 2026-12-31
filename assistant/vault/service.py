"""The single write path to the vault.

Every write goes through `Vault`: it refuses protected paths and the properties
of finance notes (see `paths`), writes to storage with a version check, reindexes
the file at once and records the operation in the audit log.
Nothing is ever deleted: "delete" moves the file to the trash folder.
"""

from __future__ import annotations

import datetime as dt
import logging
import posixpath
import re
import threading
from collections.abc import Callable

from ..index.indexer import Indexer
from ..runtime import Runtime
from ..storage.base import (
    AlreadyExists,
    FileMeta,
    InvalidPath,
    NotFound,
    Storage,
    VersionConflict,
    normalize_path,
)
from .frontmatter import normalize_newlines
from .paths import (
    ProtectedPath,
    canonical,
    check_changeable,
    check_writable,
    in_finance_notes,
    in_trash,
    is_holidays,
    locked_part,
    public_holidays,
    shared_export_folder,
)

log = logging.getLogger(__name__)

INVALID_NAME_CHARS = '\\/:*?"<>|'
NAME_BYTES_MAX = 150  # leaves room for " (2).md" within the 255 bytes a file system allows


class Vault:
    def __init__(self, storage: Storage, db, indexer: Indexer, runtime: Runtime):
        self.storage = storage
        self.db = db
        self.indexer = indexer
        self.runtime = runtime
        self._locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()

    def _lock(self, path: str) -> threading.RLock:
        """One writer per file in this process: a read-modify-write never loses another's."""
        with self._locks_guard:
            return self._locks.setdefault(canonical(path), threading.RLock())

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
        with self._lock(path):
            return self._write(path, text, expected_version, actor, action, summary, finance)

    def _write(
        self,
        path: str,
        text: str,
        expected_version: str | None,
        actor: str,
        action: str,
        summary: str,
        finance: bool,
    ) -> FileMeta:
        rel = check_writable(path, self.runtime.config, finance=finance)
        data = normalize_newlines(text).encode("utf-8")
        note = not finance and in_finance_notes(rel, self.runtime.config)
        calendar = is_holidays(rel, self.runtime.config)
        if note or calendar:
            current = None
            if expected_version is not None:
                current, found = self.storage.read(path)
                if found.version != expected_version:
                    raise VersionConflict(f"o arquivo mudou: {rel}")
            if note and locked_part(current) != locked_part(data):
                raise _finance_note(rel)
            if calendar and public_holidays(current) != public_holidays(data):
                raise _holidays(rel)
        meta = self.storage.write(path, data, expected_version)
        self.indexer.index(meta, data)
        self.audit(actor, action, meta.path, summary)
        return meta

    def write_shared_workbook(self, month: str, data: bytes, expected: str | None) -> FileMeta:
        """Generated files use the storage conflict checks and audit, bypassing the index."""
        config = self.runtime.config
        folder = shared_export_folder(config)
        if (
            not folder
            or not config.finance_enabled
            or not config.data["financas"]["exportacao_compartilhada"]["ativa"]
            or not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", month)
        ):
            raise InvalidPath("destino de exportação inválido")
        rel = normalize_path(f"{folder}/{folder.rsplit('/', 1)[-1]}-{month}.xlsx")
        # Apply ordinary vault protections to the parent of the managed folder.
        check_writable(f"{folder}/../relatorio.xlsx", config)
        from ..storage.local import LocalStorage

        if isinstance(self.storage, LocalStorage):
            target = self.storage.root / rel
            if target.resolve() != target:
                raise InvalidPath("destino de exportação apontado por link simbólico")
        meta = self.storage.write(rel, data, expected)
        self.audit("app", "finance_shared_export", meta.path)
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
        expected_version: str | None = None,
    ) -> FileMeta:
        """Read-modify-write with optimistic concurrency.

        `transform` is reapplied once on a version conflict (re-reading the file),
        so it must only change what the operation is about. `create` builds the
        initial text when the file does not exist. `finance` is only for the
        finance service: it opens the finance data and the properties of finance
        notes (see `paths`). With `expected_version`, a stale edit is refused.
        """
        check_writable(path, self.runtime.config, finance=finance)
        with self._lock(path):
            return self._update(
                path, transform, actor, action, summary, create, finance, expected_version
            )

    def _update(
        self,
        path: str,
        transform: Callable[[str], str],
        actor: str,
        action: str,
        summary: str,
        create: Callable[[], str] | None,
        finance: bool,
        expected_version: str | None,
    ) -> FileMeta:
        for attempt in range(2):
            try:
                text, meta = self.read_text(path)
                version: str | None = meta.version
            except NotFound:
                if create is None:
                    raise
                text, version = create(), None
            if expected_version is not None and version != expected_version:
                raise VersionConflict(f"o arquivo mudou: {path}")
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
        target = check_writable(destination, self.runtime.config)
        self._check_movable(source, source, target)
        return self._move(source, destination, actor, action)

    def _move(self, source: str, destination: str, actor: str, action: str) -> FileMeta:
        with self._lock(source):
            meta = self.storage.move(source, destination)
            self.indexer.remove(source)
            self.indexer.index(meta)
        self.audit(actor, action, meta.path, f"de {source}")
        return meta

    def trash(self, path: str, *, actor: str) -> FileMeta:
        path = check_changeable(path, self.runtime.config)
        self._check_movable(path, path)
        today = dt.datetime.now(self.runtime.tz).date().isoformat()
        base = f"{self.runtime.config.folder('lixeira')}/{today}/{path}"
        destination = unique_path(base, self.exists)
        return self._move(path, destination, actor, "delete")

    def _check_movable(self, source: str, *places: str) -> None:
        """A finance note is neither moved, trashed nor made by moving a file into the folder."""
        config = self.runtime.config
        if any(is_holidays(place, config) for place in places):
            data, _ = self.storage.read(source)
            if public_holidays(data) != {}:
                raise _holidays(source)
        if any(in_finance_notes(place, config) for place in places):
            data, _ = self.storage.read(source)
            if locked_part(data) is not None:
                raise _finance_note(source)

    def audit(self, actor: str, action: str, path: str | None, summary: str = "") -> None:
        self.db.execute(
            "INSERT INTO audit_log (at, actor, action, path, summary) VALUES (?, ?, ?, ?, ?)",
            (dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), actor, action, path, summary),
        )


def _finance_note(path: str) -> ProtectedPath:
    return ProtectedPath(
        f"protegido: as propriedades de contas e categorias ({path}) mudam só pelas"
        " ferramentas de finanças (save_account, save_category) ou pelo dono, no app ou no"
        " Obsidian. Essas notas também não são movidas nem apagadas. O texto abaixo das"
        " propriedades pode ser editado"
    )


def _holidays(path: str) -> ProtectedPath:
    return ProtectedPath(
        f"protegido: os feriados ({path}) movem vencimentos de fatura e só o dono muda as"
        " listas feriados_AAAA, no Obsidian. Folgas pessoais (pessoais_AAAA) podem ser editadas"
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
    name = name.encode()[:NAME_BYTES_MAX].decode(errors="ignore").rstrip(" .")
    return name or "Sem título"
