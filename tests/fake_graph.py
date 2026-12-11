"""An in-memory OneDrive (an httpx MockTransport handler) for the Graph calls the app uses.

It keeps a change log so delta tokens behave like Graph's: a token returns the
items changed since it was issued (one entry per item, latest state, deleted
items as tombstones), paginated, and an expired token returns 410.
"""

from __future__ import annotations

import itertools
import json
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qs, unquote, urlsplit

import httpx

GRAPH = "https://graph.microsoft.com/v1.0"
DOWNLOAD = "https://download.fake"
UPLOAD = "https://upload.fake"
DRIVE = "drv1"
ROOT = "root-id"


@dataclass
class Item:
    id: str
    name: str
    parent: str | None
    folder: bool
    content: bytes = b""
    version: int = 1
    content_version: int = 1
    deleted: bool = False

    @property
    def etag(self) -> str:
        return f'"{{{self.id}}},{self.version}"'

    @property
    def ctag(self) -> str:
        return f'"c:{{{self.id}}},{self.content_version}"'


@dataclass
class FakeDrive:
    items: dict[str, Item] = field(default_factory=dict)
    log: list[str] = field(default_factory=list)  # item ids, in change order
    page_size: int = 4
    expired_tokens: set[str] = field(default_factory=set)
    fail_next: list[tuple[int, dict]] = field(default_factory=list)  # (status, headers)
    calls: list[tuple[str, str]] = field(default_factory=list)
    download_auth_headers: list[str | None] = field(default_factory=list)
    uploads: dict[str, dict] = field(default_factory=dict)

    def __post_init__(self):
        self._ids = (f"id{n}" for n in itertools.count(1))
        self.items[ROOT] = Item(ROOT, "root", None, True)

    # ---- helpers to set up and change the drive "from outside" -------------

    def _touch(self, item: Item) -> None:
        self.log.append(item.id)

    def add_folder(self, name: str, parent: str = ROOT) -> Item:
        item = Item(next(self._ids), name, parent, True)
        self.items[item.id] = item
        self._touch(item)
        return item

    def child(self, parent: str, name: str) -> Item | None:
        for item in self.items.values():
            if item.parent == parent and not item.deleted and item.name.lower() == name.lower():
                return item
        return None

    def ensure_path(self, base: str, folder_path: str) -> str:
        parent = base
        for name in [p for p in folder_path.split("/") if p]:
            existing = self.child(parent, name)
            parent = existing.id if existing else self.add_folder(name, parent).id
        return parent

    def put_file(self, base: str, path: str, content: bytes) -> Item:
        folder, _, name = path.rpartition("/")
        parent = self.ensure_path(base, folder)
        existing = self.child(parent, name)
        if existing:
            existing.content = content
            existing.version += 1
            existing.content_version += 1
            self._touch(existing)
            return existing
        item = Item(next(self._ids), name, parent, False, content)
        self.items[item.id] = item
        self._touch(item)
        return item

    def find(self, base: str, path: str) -> Item | None:
        node = self.items[base]
        for name in [p for p in path.split("/") if p]:
            found = self.child(node.id, name)
            if found is None:
                return None
            node = found
        return node

    def rename(self, item: Item, name: str | None = None, parent: str | None = None) -> None:
        item.name = name or item.name
        item.parent = parent or item.parent
        item.version += 1
        self._touch(item)

    def delete(self, item: Item) -> None:
        item.deleted = True
        self._touch(item)  # Graph may or may not report children; we don't

    def path_of(self, item: Item) -> str:
        parts = []
        node: Item | None = item
        while node is not None and node.id != ROOT:
            parts.append(node.name)
            node = self.items.get(node.parent) if node.parent else None
        return "/".join(reversed(parts))

    def under(self, item: Item, ancestor: str) -> bool:
        """Live descendant of `ancestor` (False below a deleted folder)."""
        node = self.items.get(item.parent) if item.parent else None
        while node is not None:
            if node.id == ancestor:
                return True
            if node.deleted:
                return False
            node = self.items.get(node.parent) if node.parent else None
        return False

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler), follow_redirects=True)

    # ---- JSON ---------------------------------------------------------------

    def to_json(self, item: Item) -> dict:
        if item.deleted:
            return {"id": item.id, "deleted": {"state": "deleted"}}
        out: dict = {
            "id": item.id,
            "name": item.name,
            "eTag": item.etag,
            "cTag": item.ctag,
            "lastModifiedDateTime": "2026-12-11T12:00:00Z",
            "size": len(item.content),
        }
        if item.id == ROOT:
            out["root"] = {}
        if item.parent:
            parent_path = self.path_of(self.items[item.parent])
            out["parentReference"] = {
                "driveId": DRIVE,
                "id": item.parent,
                "path": "/drive/root:" + ("/" + parent_path if parent_path else ""),
            }
        if item.folder:
            out["folder"] = {"childCount": 0}
        else:
            out["file"] = {"mimeType": "text/plain"}
        return out

    # ---- request handling --------------------------------------------------

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append((request.method, url))
        if url.startswith(DOWNLOAD):
            self.download_auth_headers.append(request.headers.get("authorization"))
            item = self.items[url.rsplit("/", 1)[1]]
            return httpx.Response(200, content=item.content)
        if url.startswith(UPLOAD):
            return self._upload_chunk(request)
        if self.fail_next:
            status, headers = self.fail_next.pop(0)
            return httpx.Response(status, headers=headers, json={"error": {"code": "throttled"}})
        assert request.headers.get("authorization", "").startswith("Bearer ")
        parts = urlsplit(url)
        path = unquote(parts.path.removeprefix("/v1.0"))
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        return self._route(request, path, query)

    def _route(self, request: httpx.Request, path: str, query: dict) -> httpx.Response:
        m = request.method
        if path == "/me/drive":
            return httpx.Response(200, json={"id": DRIVE})
        prefix = f"/drives/{DRIVE}"
        assert path.startswith(prefix), path
        path = path[len(prefix) :]
        if path.startswith("/root:/"):
            target = self.find(ROOT, path[len("/root:/") :].rstrip(":"))
            return self._item_or_404(target)
        if path in ("/root", "/root/children"):
            path = path.replace("/root", f"/items/{ROOT}")
        if mt := re.fullmatch(r"/items/([^/:]+):/(.+?):?(/content|/createUploadSession)?", path):
            base, rel, action = mt.group(1), mt.group(2), mt.group(3)
            if action == "/content" and m == "PUT":
                return self._create_by_path(base, rel, request.content, query)
            if action == "/createUploadSession":
                return self._new_session(base=base, rel=rel)
            return self._item_or_404(self.find(base, rel))
        mt = re.fullmatch(r"/items/([^/]+)(/children|/delta|/content|/createUploadSession)?", path)
        assert mt, path
        item_id, action = mt.group(1), mt.group(2)
        item = self.items.get(item_id)
        if item is None or item.deleted:
            return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
        if action is None and m == "GET":
            return httpx.Response(200, json=self.to_json(item))
        if action is None and m == "PATCH":
            return self._patch(item, json.loads(request.content))
        if action == "/children" and m == "GET":
            kids = [
                self.to_json(i)
                for i in self.items.values()
                if i.parent == item_id and not i.deleted
            ]
            return httpx.Response(200, json={"value": kids})
        if action == "/children" and m == "POST":
            body = json.loads(request.content)
            if self.child(item_id, body["name"]):
                return httpx.Response(409, json={"error": {"code": "nameAlreadyExists"}})
            return httpx.Response(201, json=self.to_json(self.add_folder(body["name"], item_id)))
        if action == "/delta":
            return self._delta(item_id, query)
        if action == "/content" and m == "GET":
            return httpx.Response(302, headers={"Location": f"{DOWNLOAD}/{item_id}"})
        if action == "/content" and m == "PUT":
            if_match = request.headers.get("if-match")
            if if_match and if_match != item.etag:
                return httpx.Response(412, json={"error": {"code": "resourceModified"}})
            item.content = request.content
            item.version += 1
            item.content_version += 1
            self._touch(item)
            return httpx.Response(200, json=self.to_json(item))
        if action == "/createUploadSession":
            if_match = request.headers.get("if-match")
            if if_match and if_match != item.etag:
                return httpx.Response(412, json={"error": {"code": "resourceModified"}})
            return self._new_session(item_id=item_id)
        raise AssertionError(f"unhandled {m} {path}")

    def _item_or_404(self, item: Item | None) -> httpx.Response:
        if item is None:
            return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
        return httpx.Response(200, json=self.to_json(item))

    def _create_by_path(self, base: str, rel: str, content: bytes, query: dict) -> httpx.Response:
        if query.get("@microsoft.graph.conflictBehavior") == "fail" and self.find(base, rel):
            return httpx.Response(409, json={"error": {"code": "nameAlreadyExists"}})
        return httpx.Response(201, json=self.to_json(self.put_file(base, rel, content)))

    def _patch(self, item: Item, body: dict) -> httpx.Response:
        parent = (body.get("parentReference") or {}).get("id") or item.parent
        name = body.get("name") or item.name
        clash = self.child(parent, name)
        if clash and clash.id != item.id:
            return httpx.Response(409, json={"error": {"code": "nameAlreadyExists"}})
        self.rename(item, name, parent)
        return httpx.Response(200, json=self.to_json(item))

    def _delta(self, folder_id: str, query: dict) -> httpx.Response:
        token = query.get("token")
        if token in self.expired_tokens:
            return httpx.Response(410, json={"error": {"code": "resyncRequired"}})
        if token is None:  # initial enumeration: every live item under the folder
            ids = [folder_id] + [
                i.id for i in self.items.values() if not i.deleted and self.under(i, folder_id)
            ]
            end = len(self.log)
        else:
            end = len(self.log)
            ids = list(dict.fromkeys(self.log[int(token) :]))
            ids = [
                i
                for i in ids
                if i == folder_id or self.items[i].deleted or self.under(self.items[i], folder_id)
            ]
        offset = int(query.get("offset", 0))
        page = ids[offset : offset + self.page_size]
        body: dict = {"value": [self.to_json(self.items[i]) for i in page]}
        base = f"{GRAPH}/drives/{DRIVE}/items/{folder_id}/delta"
        if offset + self.page_size < len(ids):
            tok = f"&token={token}" if token is not None else ""
            body["@odata.nextLink"] = f"{base}?offset={offset + self.page_size}{tok}"
        else:
            body["@odata.deltaLink"] = f"{base}?token={end}"
        return httpx.Response(200, json=body)

    def _new_session(
        self, base: str | None = None, rel: str | None = None, item_id: str | None = None
    ):
        sid = f"s{len(self.uploads) + 1}"
        self.uploads[sid] = {"base": base, "rel": rel, "item_id": item_id, "data": b""}
        return httpx.Response(200, json={"uploadUrl": f"{UPLOAD}/{sid}"})

    def _upload_chunk(self, request: httpx.Request) -> httpx.Response:
        assert "authorization" not in request.headers  # pre-authorized URL
        sid = str(request.url).rsplit("/", 1)[1]
        session = self.uploads[sid]
        start, end_total = request.headers["content-range"].removeprefix("bytes ").split("-")
        end, total = (int(x) for x in end_total.split("/"))
        assert int(start) == len(session["data"])
        session["data"] += request.content
        if end + 1 < total:
            return httpx.Response(202, json={"nextExpectedRanges": [f"{end + 1}-"]})
        if session["item_id"]:
            item = self.items[session["item_id"]]
            item.content = session["data"]
            item.version += 1
            item.content_version += 1
            self._touch(item)
        else:
            item = self.put_file(session["base"], session["rel"], session["data"])
        return httpx.Response(201, json=self.to_json(item))
