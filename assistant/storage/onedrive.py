"""OneDrive storage through Microsoft Graph.

- Changes come from the delta API on the vault folder. Delta responses do not
  carry full paths, so every item is kept in `drive_items` as (name, parent) and
  paths are derived from that tree; renaming a folder moves everything below it.
- Text files are cached in a local mirror (`<data>/espelho/<item id>`), keyed by
  cTag (content tag), so renames never re-download. Other files are downloaded
  on demand.
- The version of a file is its eTag. Writes send `If-Match`; new files use
  `conflictBehavior=fail`. A 412 refreshes the item so the caller's retry reads
  the current content.
- `changes()` diffs the tree against what the indexer acknowledged
  (`drive_emitted`), so a failed indexing run gets the same changes next time.
"""

from __future__ import annotations

import contextlib
import logging
import posixpath
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import quote

from ..vault.config import CONFIG_PATH
from .base import (
    AlreadyExists,
    Change,
    FileMeta,
    NotConnected,
    NotFound,
    StorageError,
    VersionConflict,
    is_ignored,
    is_text_path,
    normalize_path,
)
from .graph import GraphClient, ResyncRequired, raise_for_status

log = logging.getLogger(__name__)

SELECT = "id,name,parentReference,file,folder,deleted,eTag,cTag,size,lastModifiedDateTime"
UPSERT_ITEM = """
INSERT INTO drive_items (id, name, parent_id, is_folder, etag, ctag, size, modified_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(id) DO UPDATE SET
    name = excluded.name, parent_id = excluded.parent_id, is_folder = excluded.is_folder,
    etag = excluded.etag, ctag = excluded.ctag, size = excluded.size,
    modified_at = excluded.modified_at
"""
SIMPLE_UPLOAD_MAX = 4 * 1024 * 1024
UPLOAD_CHUNK = 320 * 1024 * 10  # multiple of 320 KiB, as Graph requires


@dataclass(frozen=True)
class Location:
    drive_id: str
    item_id: str
    path: str  # drive-relative, for display ("Documentos/MyVault")


@dataclass(frozen=True)
class Folder:
    id: str
    name: str
    path: str
    parent_id: str | None = None


def drive_path(item: dict) -> str:
    """Drive-relative path of an item, from its parentReference.path."""
    parent = (item.get("parentReference") or {}).get("path") or ""
    parent = parent.split(":", 1)[1] if ":" in parent else ""
    return posixpath.join(parent.strip("/"), item.get("name", "")).strip("/")


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


class OneDriveStorage:
    def __init__(
        self,
        db,
        graph: GraphClient,
        mirror_dir: Path,
        *,
        prefetch_workers: int = 8,
        simple_upload_max: int = SIMPLE_UPLOAD_MAX,
        upload_chunk: int = UPLOAD_CHUNK,
    ):
        self.db = db
        self.graph = graph
        self.skip_prefetch = lambda path: False
        self.mirror_dir = Path(mirror_dir)
        self.prefetch_workers = prefetch_workers
        self.simple_upload_max = simple_upload_max
        self.upload_chunk = upload_chunk
        self._lock = threading.RLock()

    # ---- location (which folder is the vault) ----------------------------

    def location(self) -> Location | None:
        row = self.db.query_one(
            "SELECT drive_id, vault_item_id, vault_path FROM sync_state WHERE id = 1"
        )
        if row is None or not row["drive_id"] or not row["vault_item_id"]:
            return None
        return Location(row["drive_id"], row["vault_item_id"], row["vault_path"] or "")

    def _loc(self) -> Location:
        loc = self.location()
        if loc is None:
            raise NotConnected("nenhuma pasta do OneDrive escolhida como vault")
        return loc

    def configure(self, drive_id: str, item_id: str, path: str) -> None:
        """Point at a vault folder, forgetting everything about the previous one."""
        with self._lock, self.db.connect() as conn:
            conn.execute("DELETE FROM drive_items")
            conn.execute("DELETE FROM drive_emitted")
            conn.execute(
                "INSERT INTO sync_state (id, drive_id, vault_item_id, vault_path, delta_link)"
                " VALUES (1, ?, ?, ?, NULL) ON CONFLICT(id) DO UPDATE SET"
                " drive_id = excluded.drive_id, vault_item_id = excluded.vault_item_id,"
                " vault_path = excluded.vault_path, delta_link = NULL",
                (drive_id, item_id, path),
            )
            shutil.rmtree(self.mirror_dir, ignore_errors=True)

    # ---- browsing (folder picker) -----------------------------------------

    def my_drive_id(self) -> str:
        return self.graph.get_json("/me/drive", params={"$select": "id"})["id"]

    def folder(self, drive_id: str, item_id: str | None) -> Folder:
        path = f"/drives/{drive_id}/items/{item_id}" if item_id else f"/drives/{drive_id}/root"
        item = self.graph.get_json(path, params={"$select": "id,name,parentReference,root"})
        if "root" in item:
            return Folder(item["id"], "", "")
        parent = (item.get("parentReference") or {}).get("id")
        return Folder(item["id"], item.get("name", ""), drive_path(item), parent)

    def folder_by_path(self, drive_id: str, path: str) -> Folder:
        clean = path.strip("/")
        item = self.graph.get_json(
            f"/drives/{drive_id}/root:/{quote(clean)}",
            params={"$select": "id,name,parentReference,folder"},
        )
        if "folder" not in item:
            raise NotFound(f"não é uma pasta: {clean}")
        return Folder(item["id"], item["name"], drive_path(item))

    def subfolders(self, drive_id: str, item_id: str | None) -> list[Folder]:
        base = f"/drives/{drive_id}/items/{item_id}" if item_id else f"/drives/{drive_id}/root"
        url: str | None = f"{base}/children"
        params: dict | None = {"$select": "id,name,folder,parentReference", "$top": "200"}
        out: list[Folder] = []
        while url:
            data = self.graph.get_json(url, params=params)
            for item in data.get("value", []):
                if "folder" in item and not item["name"].startswith("."):
                    out.append(Folder(item["id"], item["name"], drive_path(item)))
            url, params = data.get("@odata.nextLink"), None
        return sorted(out, key=lambda f: f.name.lower())

    # ---- rows ----------------------------------------------------------------

    def _row(self, path: str):
        rel = normalize_path(path)
        row = self.db.query_one(
            "SELECT * FROM drive_items WHERE path = ? AND is_folder = 0", (rel,)
        ) or self.db.query_one(  # OneDrive paths are case-insensitive
            "SELECT * FROM drive_items WHERE path = ? COLLATE NOCASE AND is_folder = 0", (rel,)
        )
        return row

    @staticmethod
    def _meta(row) -> FileMeta:
        return FileMeta(
            path=row["path"],
            version=row["etag"] or "",
            size=row["size"] or 0,
            modified_at=_parse_time(row["modified_at"]),
            item_id=row["id"],
        )

    def _upsert(self, conn, item: dict) -> None:
        conn.execute(
            UPSERT_ITEM,
            (
                item["id"],
                item.get("name", ""),
                (item.get("parentReference") or {}).get("id"),
                1 if "folder" in item else 0,
                item.get("eTag"),
                item.get("cTag"),
                item.get("size"),
                item.get("lastModifiedDateTime"),
            ),
        )

    def _recompute_paths(self, conn, vault_id: str) -> None:
        rows = conn.execute("SELECT id, name, parent_id, path FROM drive_items").fetchall()
        tree = {r["id"]: (r["name"], r["parent_id"]) for r in rows}
        memo: dict[str, str | None] = {vault_id: ""}

        def resolve(item_id: str, depth: int = 0) -> str | None:
            if item_id in memo:
                return memo[item_id]
            node = tree.get(item_id)
            if node is None or depth > 64:
                return None
            name, parent = node
            base = resolve(parent, depth + 1) if parent else None
            # Hidden folders (".obsidian", ".trash") are never part of the vault.
            path = None if base is None or name.startswith(".") else posixpath.join(base, name)
            memo[item_id] = path
            return path

        for r in rows:
            path = resolve(r["id"])
            if path != r["path"]:
                conn.execute("UPDATE drive_items SET path = ? WHERE id = ?", (path, r["id"]))

    # ---- changes ---------------------------------------------------------------

    def _fetch_delta(self, loc: Location, delta_link: str | None) -> tuple[list[dict], str, bool]:
        """All pages of one delta round. Returns (items, new delta link, full)."""
        full = delta_link is None
        for _ in range(3):
            url = delta_link or f"/drives/{loc.drive_id}/items/{loc.item_id}/delta"
            params: dict | None = None if delta_link else {"$select": SELECT}
            items: list[dict] = []
            try:
                while True:
                    data = raise_for_status(self.graph.request("GET", url, params=params)).json()
                    items.extend(data.get("value", []))
                    if data.get("@odata.nextLink"):
                        url, params = data["@odata.nextLink"], None
                        continue
                    return items, data["@odata.deltaLink"], full
            except ResyncRequired:
                log.warning("OneDrive delta token expired; enumerating the vault again")
                delta_link, full = None, True
        raise StorageError("não foi possível ler as mudanças do OneDrive")

    def changes(self) -> list[Change]:
        loc = self._loc()
        # The lock spans fetch and apply, so a write in between cannot be
        # overwritten by the older state the delta round saw.
        with self._lock:
            state = self.db.query_one("SELECT delta_link FROM sync_state WHERE id = 1")
            items, delta_link, full = self._fetch_delta(loc, state["delta_link"] if state else None)
            self._apply_delta(loc, items, delta_link, full)
        self._drop_stale_mirror()
        changes = self.pending_changes()
        # The config is indexed first and may change which folder is private to the exporter.
        if not any(c.path == CONFIG_PATH for c in changes):
            self._prefetch(
                [
                    c.meta
                    for c in changes
                    if c.meta is not None and c.meta.is_text and not self.skip_prefetch(c.path)
                ]
            )
        return changes

    def _apply_delta(self, loc: Location, items: list[dict], delta_link: str, full: bool) -> None:
        with self.db.connect() as conn:
            if full:
                # Everything is reported again: rebuild the tree, keep the mirror.
                mirror = dict(
                    conn.execute(
                        "SELECT id, mirror_ctag FROM drive_items WHERE mirror_ctag IS NOT NULL"
                    ).fetchall()
                )
                conn.execute("DELETE FROM drive_items")
            touched = False
            for item in items:
                if item.get("id") == loc.item_id:
                    continue
                touched = True
                if "deleted" in item:
                    conn.execute("DELETE FROM drive_items WHERE id = ?", (item["id"],))
                else:
                    self._upsert(conn, item)
            if full:
                for item_id, ctag in mirror.items():
                    conn.execute(
                        "UPDATE drive_items SET mirror_ctag = ? WHERE id = ?", (ctag, item_id)
                    )
            if touched or full:
                self._recompute_paths(conn, loc.item_id)
            conn.execute("UPDATE sync_state SET delta_link = ? WHERE id = 1", (delta_link,))

    def pending_changes(self) -> list[Change]:
        """Differences between the tree and what the indexer acknowledged."""
        rows = self.db.query("SELECT * FROM drive_items WHERE path IS NOT NULL AND is_folder = 0")
        current = {r["path"]: r for r in rows if not is_ignored(r["path"])}
        emitted = {r["path"]: r["etag"] for r in self.db.query("SELECT * FROM drive_emitted")}
        out = [
            Change(path, False, self._meta(row))
            for path, row in sorted(current.items())
            if emitted.get(path) != row["etag"]
        ]
        out += [Change(path, True) for path in sorted(set(emitted) - set(current))]
        return out

    def ack(self, changes: list[Change]) -> None:
        """The indexer applied these changes."""
        with self.db.connect() as conn:
            for c in changes:
                if c.deleted:
                    conn.execute("DELETE FROM drive_emitted WHERE path = ?", (c.path,))
                elif c.meta is not None:
                    self._emitted(conn, c.path, c.meta.version)

    def mark_indexed(self, metas: list[FileMeta]) -> None:
        """After a full reindex: exactly these files are in the index."""
        with self.db.connect() as conn:
            conn.execute("DELETE FROM drive_emitted")
            for meta in metas:
                self._emitted(conn, meta.path, meta.version)

    @staticmethod
    def _emitted(conn, path: str, etag: str) -> None:
        conn.execute(
            "INSERT INTO drive_emitted (path, etag) VALUES (?, ?)"
            " ON CONFLICT(path) DO UPDATE SET etag = excluded.etag",
            (path, etag),
        )

    def list_all(self) -> list[FileMeta]:
        synced = self.db.query_one(
            "SELECT 1 FROM sync_state WHERE id = 1 AND delta_link IS NOT NULL"
        )
        if synced is None:
            self.changes()
        rows = self.db.query(
            "SELECT * FROM drive_items WHERE path IS NOT NULL AND is_folder = 0 ORDER BY path"
        )
        return [self._meta(r) for r in rows if not is_ignored(r["path"])]

    # ---- mirror ------------------------------------------------------------------

    def _mirror_file(self, item_id: str) -> Path:
        return self.mirror_dir / item_id.replace("!", "_")

    def _download(self, item_id: str) -> bytes:
        loc = self._loc()
        r = self.graph.request("GET", f"/drives/{loc.drive_id}/items/{item_id}/content")
        return raise_for_status(r, item_id).content

    def _store_mirror(self, item_id: str, ctag: str | None, data: bytes) -> None:
        self.mirror_dir.mkdir(parents=True, exist_ok=True)
        target = self._mirror_file(item_id)
        tmp = target.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(target)
        self.db.execute("UPDATE drive_items SET mirror_ctag = ? WHERE id = ?", (ctag, item_id))

    def _prefetch(self, metas: list[FileMeta]) -> None:
        stale = []
        for meta in metas:
            row = self.db.query_one(
                "SELECT id, ctag, mirror_ctag FROM drive_items WHERE id = ?", (meta.item_id,)
            )
            if row and (
                row["mirror_ctag"] != row["ctag"] or not self._mirror_file(row["id"]).exists()
            ):
                stale.append((row["id"], row["ctag"]))
        if not stale:
            return

        def fetch(entry: tuple[str, str]) -> None:
            item_id, ctag = entry
            with contextlib.suppress(NotFound):  # deleted meanwhile; the next delta says so
                self._store_mirror(item_id, ctag, self._download(item_id))

        with ThreadPoolExecutor(max_workers=self.prefetch_workers) as pool:
            list(pool.map(fetch, stale))

    def _drop_stale_mirror(self) -> None:
        if not self.mirror_dir.is_dir():
            return
        known = {r["id"].replace("!", "_") for r in self.db.query("SELECT id FROM drive_items")}
        for f in self.mirror_dir.iterdir():
            if f.is_file() and f.name not in known and not f.name.endswith(".tmp"):
                f.unlink(missing_ok=True)

    # ---- read ---------------------------------------------------------------------

    def stat(self, path: str) -> FileMeta | None:
        row = self._row(path)
        return self._meta(row) if row else None

    def read(self, path: str) -> tuple[bytes, FileMeta]:
        row = self._row(path)
        if row is None:
            raise NotFound(f"arquivo não encontrado: {path}")
        cached = self._mirror_file(row["id"])
        if is_text_path(row["path"]) and row["mirror_ctag"] == row["ctag"] and cached.exists():
            return cached.read_bytes(), self._meta(row)
        data = self._download(row["id"])
        if is_text_path(row["path"]):
            self._store_mirror(row["id"], row["ctag"], data)
        return data, self._meta(row)

    # ---- write -----------------------------------------------------------------

    def _item_url(self, loc: Location, rel: str) -> str:
        return f"/drives/{loc.drive_id}/items/{loc.item_id}:/{quote(rel)}:"

    def _upload_session(self, url: str, data: bytes, headers: dict | None = None) -> dict:
        body = {
            "item": {"@microsoft.graph.conflictBehavior": "fail" if headers is None else "replace"}
        }
        r = self.graph.request("POST", f"{url}/createUploadSession", json=body, headers=headers)
        upload_url = raise_for_status(r).json()["uploadUrl"]
        total = len(data)
        start = 0
        while True:
            end = min(start + self.upload_chunk, total) - 1
            chunk = data[start : end + 1]
            r = self.graph.request(
                "PUT",
                upload_url,
                auth=False,  # the upload URL is pre-authorized
                content=chunk,
                headers={"Content-Range": f"bytes {start}-{end}/{total}"},
            )
            if r.status_code in (200, 201):
                return r.json()
            raise_for_status(r)
            start = end + 1
            if start >= total:
                raise StorageError("upload do OneDrive terminou sem confirmação")

    def _fetch_item(self, loc: Location, item_id: str) -> dict:
        return self.graph.get_json(
            f"/drives/{loc.drive_id}/items/{item_id}", params={"$select": SELECT}
        )

    def _refresh_item(self, loc: Location, item_id: str) -> None:
        try:
            item = self._fetch_item(loc, item_id)
        except NotFound:
            with self.db.connect() as conn:
                conn.execute("DELETE FROM drive_items WHERE id = ?", (item_id,))
                self._recompute_paths(conn, loc.item_id)
            return
        with self.db.connect() as conn:
            self._upsert(conn, item)
            self._recompute_paths(conn, loc.item_id)

    def _remember(self, loc: Location, item: dict, data: bytes | None) -> FileMeta:
        """Store an item returned by a write/move, including unknown parent folders."""
        with self._lock:
            parent = (item.get("parentReference") or {}).get("id")
            missing = []
            while parent and parent != loc.item_id:
                if self.db.query_one("SELECT 1 FROM drive_items WHERE id = ?", (parent,)):
                    break
                folder = self._fetch_item(loc, parent)
                missing.append(folder)
                parent = (folder.get("parentReference") or {}).get("id")
            with self.db.connect() as conn:
                for folder in missing:
                    self._upsert(conn, folder)
                self._upsert(conn, item)
                self._recompute_paths(conn, loc.item_id)
                row = conn.execute(
                    "SELECT * FROM drive_items WHERE id = ?", (item["id"],)
                ).fetchone()
                if row["path"] is None:
                    raise StorageError("item gravado fora do vault")
                self._emitted(conn, row["path"], row["etag"] or "")
            if data is not None and is_text_path(row["path"]):
                self._store_mirror(item["id"], item.get("cTag"), data)
            return self._meta(row)

    def write(self, path: str, data: bytes, expected_version: str | None) -> FileMeta:
        loc = self._loc()
        rel = normalize_path(path)
        if expected_version is None:
            if self._row(rel) is not None:
                raise AlreadyExists(f"arquivo já existe: {rel}")
            url = self._item_url(loc, rel)
            if len(data) <= self.simple_upload_max:
                r = self.graph.request(
                    "PUT",
                    f"{url}/content",
                    params={"@microsoft.graph.conflictBehavior": "fail"},
                    content=data,
                )
                item = raise_for_status(r, rel).json()
            else:
                item = self._upload_session(url, data)
            return self._remember(loc, item, data)

        row = self._row(rel)
        if row is None:
            raise NotFound(f"arquivo não encontrado: {rel}")
        headers = {"If-Match": expected_version}
        url = f"/drives/{loc.drive_id}/items/{row['id']}"
        try:
            if len(data) <= self.simple_upload_max:
                r = self.graph.request("PUT", f"{url}/content", content=data, headers=headers)
                item = raise_for_status(r, rel).json()
            else:
                item = self._upload_session(url, data, headers)
        except (VersionConflict, NotFound):
            self._refresh_item(loc, row["id"])
            raise
        return self._remember(loc, item, data)

    def _ensure_folder(self, loc: Location, folder: str) -> str:
        parent = loc.item_id
        if folder in ("", "."):
            return parent
        for name in folder.split("/"):
            row = self.db.query_one(
                "SELECT id FROM drive_items WHERE parent_id = ? AND is_folder = 1"
                " AND name = ? COLLATE NOCASE",
                (parent, name),
            )
            if row:
                parent = row["id"]
                continue
            r = self.graph.request(
                "POST",
                f"/drives/{loc.drive_id}/items/{parent}/children",
                json={"name": name, "folder": {}, "@microsoft.graph.conflictBehavior": "fail"},
            )
            if r.status_code == 409:
                r = self.graph.request(
                    "GET",
                    f"/drives/{loc.drive_id}/items/{parent}:/{quote(name)}",
                    params={"$select": SELECT},
                )
            item = raise_for_status(r, name).json()
            with self.db.connect() as conn:
                self._upsert(conn, item)
            parent = item["id"]
        with self.db.connect() as conn:
            self._recompute_paths(conn, loc.item_id)
        return parent

    def move(self, source: str, destination: str) -> FileMeta:
        loc = self._loc()
        src, dst = normalize_path(source), normalize_path(destination)
        row = self._row(src)
        if row is None:
            raise NotFound(f"arquivo não encontrado: {src}")
        if self._row(dst) is not None:
            raise AlreadyExists(f"destino já existe: {dst}")
        parent = self._ensure_folder(loc, posixpath.dirname(dst))
        r = self.graph.request(
            "PATCH",
            f"/drives/{loc.drive_id}/items/{row['id']}",
            params={"@microsoft.graph.conflictBehavior": "fail"},
            json={"name": posixpath.basename(dst), "parentReference": {"id": parent}},
        )
        item = raise_for_status(r, src).json()
        with self.db.connect() as conn:
            conn.execute("DELETE FROM drive_emitted WHERE path = ?", (src,))
        return self._remember(loc, item, None)
