"""Storage interface. Everything above this layer only knows these types."""

from __future__ import annotations

import posixpath
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

TEXT_EXTENSIONS = {".md", ".json", ".yaml", ".yml", ".base", ".canvas", ".csv", ".txt"}


class StorageError(Exception):
    pass


class NotFound(StorageError):
    pass


class AlreadyExists(StorageError):
    pass


class VersionConflict(StorageError):
    """The file changed since the version the caller read."""


class InvalidPath(StorageError):
    pass


class NotConnected(StorageError):
    """Remote storage is not usable yet: no account connected or no vault chosen."""


@dataclass(frozen=True)
class FileMeta:
    path: str
    version: str
    size: int
    modified_at: datetime | None = None
    item_id: str | None = None

    @property
    def is_text(self) -> bool:
        return is_text_path(self.path)


@dataclass(frozen=True)
class Change:
    path: str
    deleted: bool
    meta: FileMeta | None = None


def is_text_path(path: str) -> bool:
    return posixpath.splitext(path)[1].lower() in TEXT_EXTENSIONS


def is_ignored(path: str) -> bool:
    """Hidden files and folders (".obsidian/", ".trash/", temp files) are never indexed."""
    return any(part.startswith(".") for part in path.split("/"))


def normalize_path(path: str) -> str:
    """Validate and normalize a vault-relative path. Rejects anything outside the vault."""
    if not isinstance(path, str) or not path.strip():
        raise InvalidPath("caminho vazio")
    p = path.replace("\\", "/").strip()
    if p.startswith("/") or (len(p) > 1 and p[1] == ":"):
        raise InvalidPath(f"caminho absoluto não é permitido: {path}")
    norm = posixpath.normpath(p)
    if norm == "." or norm.startswith("../") or norm == "..":
        raise InvalidPath(f"caminho fora do vault: {path}")
    return norm


class Storage(Protocol):
    def changes(self) -> list[Change]:
        """Changes since the previous call. The first call returns every file."""

    def list_all(self) -> list[FileMeta]: ...

    def stat(self, path: str) -> FileMeta | None: ...

    def read(self, path: str) -> tuple[bytes, FileMeta]: ...

    def write(self, path: str, data: bytes, expected_version: str | None) -> FileMeta:
        """Write a file. expected_version=None means create (fails if it exists);
        otherwise the current version must match or VersionConflict is raised."""

    def move(self, source: str, destination: str) -> FileMeta: ...
