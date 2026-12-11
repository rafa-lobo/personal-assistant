"""Local folder storage: for development, tests and running from example/vault.

The version of a file is a hash of its content; changes are found by scanning.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from .base import (
    AlreadyExists,
    Change,
    FileMeta,
    NotFound,
    VersionConflict,
    is_ignored,
    normalize_path,
)


def content_version(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


class LocalStorage:
    def __init__(self, root: Path | str):
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise NotFound(f"pasta do vault não existe: {self.root}")
        # path -> (mtime_ns, size, version)
        self._snapshot: dict[str, tuple[int, int, str]] = {}

    def _abs(self, path: str) -> Path:
        return self.root / normalize_path(path)

    def _meta(self, rel: str, st: os.stat_result, version: str) -> FileMeta:
        return FileMeta(
            path=rel,
            version=version,
            size=st.st_size,
            modified_at=datetime.fromtimestamp(st.st_mtime, UTC),
        )

    def _scan(self) -> dict[str, tuple[int, int, str, os.stat_result]]:
        found: dict[str, tuple[int, int, str, os.stat_result]] = {}
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".")]
            for name in filenames:
                full = Path(dirpath) / name
                rel = full.relative_to(self.root).as_posix()
                if is_ignored(rel):
                    continue
                try:
                    st = full.stat()
                except FileNotFoundError:
                    continue
                prev = self._snapshot.get(rel)
                if prev and prev[0] == st.st_mtime_ns and prev[1] == st.st_size:
                    version = prev[2]
                else:
                    version = content_version(full.read_bytes())
                found[rel] = (st.st_mtime_ns, st.st_size, version, st)
        return found

    def changes(self) -> list[Change]:
        found = self._scan()
        out: list[Change] = []
        for rel, (_mtime, _size, version, st) in sorted(found.items()):
            prev = self._snapshot.get(rel)
            if prev is None or prev[2] != version:
                out.append(Change(rel, False, self._meta(rel, st, version)))
        for rel in sorted(set(self._snapshot) - set(found)):
            out.append(Change(rel, True))
        self._snapshot = {k: v[:3] for k, v in found.items()}
        return out

    def list_all(self) -> list[FileMeta]:
        return [self._meta(rel, v[3], v[2]) for rel, v in sorted(self._scan().items())]

    def stat(self, path: str) -> FileMeta | None:
        full = self._abs(path)
        if not full.is_file():
            return None
        data = full.read_bytes()
        return self._meta(normalize_path(path), full.stat(), content_version(data))

    def read(self, path: str) -> tuple[bytes, FileMeta]:
        full = self._abs(path)
        if not full.is_file():
            raise NotFound(f"arquivo não encontrado: {path}")
        data = full.read_bytes()
        return data, self._meta(normalize_path(path), full.stat(), content_version(data))

    def write(self, path: str, data: bytes, expected_version: str | None) -> FileMeta:
        rel = normalize_path(path)
        full = self.root / rel
        if expected_version is None:
            if full.exists():
                raise AlreadyExists(f"arquivo já existe: {rel}")
        else:
            if not full.is_file():
                raise NotFound(f"arquivo não encontrado: {rel}")
            if content_version(full.read_bytes()) != expected_version:
                raise VersionConflict(f"o arquivo mudou: {rel}")
        full.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=full.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
            os.replace(tmp, full)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        version = content_version(data)
        st = full.stat()
        self._snapshot[rel] = (st.st_mtime_ns, st.st_size, version)
        return self._meta(rel, st, version)

    def move(self, source: str, destination: str) -> FileMeta:
        src, dst = normalize_path(source), normalize_path(destination)
        full_src, full_dst = self.root / src, self.root / dst
        if not full_src.is_file():
            raise NotFound(f"arquivo não encontrado: {src}")
        if full_dst.exists():
            raise AlreadyExists(f"destino já existe: {dst}")
        full_dst.parent.mkdir(parents=True, exist_ok=True)
        os.rename(full_src, full_dst)
        prev = self._snapshot.pop(src, None)
        st = full_dst.stat()
        version = prev[2] if prev else content_version(full_dst.read_bytes())
        self._snapshot[dst] = (st.st_mtime_ns, st.st_size, version)
        return self._meta(dst, st, version)
