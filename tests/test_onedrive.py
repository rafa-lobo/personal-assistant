"""OneDrive storage against an in-memory Graph (tests/fake_graph.py)."""

from __future__ import annotations

from pathlib import Path

import pytest

from assistant.db import Database
from assistant.storage.base import AlreadyExists, NotConnected, NotFound, VersionConflict
from assistant.storage.graph import GraphClient
from assistant.storage.onedrive import OneDriveStorage

from .fake_graph import DRIVE, FakeDrive

EXAMPLE_VAULT = Path(__file__).resolve().parent.parent / "example" / "vault"


def upload_example(drive: FakeDrive, base: str) -> int:
    n = 0
    for f in sorted(EXAMPLE_VAULT.rglob("*")):
        if f.is_file():
            drive.put_file(base, f.relative_to(EXAMPLE_VAULT).as_posix(), f.read_bytes())
            n += 1
    return n


@pytest.fixture
def drive() -> FakeDrive:
    d = FakeDrive()
    docs = d.add_folder("Documentos")
    vault = d.add_folder("Vault", docs.id)
    d.vault_id = vault.id
    d.put_file(vault.id, "notas/a.md", b"# A\n")
    d.put_file(vault.id, "notas/sub/b.md", b"# B\n")
    d.put_file(vault.id, "anexo.pdf", b"%PDF-1.4")
    d.put_file(vault.id, ".obsidian/workspace.json", b"{}")
    d.put_file(docs.id, "fora.md", b"outside the vault")
    return d


@pytest.fixture
def sleeps() -> list[float]:
    return []


@pytest.fixture
def storage(tmp_path, drive, sleeps) -> OneDriveStorage:
    db = Database(tmp_path / "db" / "a.db")
    db.migrate()
    graph = GraphClient(lambda force_refresh=False: "tok", http=drive.client(), sleep=sleeps.append)
    st = OneDriveStorage(db, graph, tmp_path / "mirror", prefetch_workers=2)
    st.configure(DRIVE, drive.vault_id, "Documentos/Vault")
    return st


def paths(changes):
    return {(c.path, c.deleted) for c in changes}


def test_not_connected_without_folder(tmp_path, drive):
    db = Database(tmp_path / "x.db")
    db.migrate()
    st = OneDriveStorage(
        db, GraphClient(lambda force_refresh=False: "t", http=drive.client()), tmp_path
    )
    with pytest.raises(NotConnected):
        st.changes()


def test_initial_enumeration_lists_vault_files_only(storage, drive):
    changes = storage.changes()
    assert paths(changes) == {
        ("notas/a.md", False),
        ("notas/sub/b.md", False),
        ("anexo.pdf", False),
    }
    data, meta = storage.read("notas/sub/b.md")
    assert data == b"# B\n" and meta.version.startswith('"{')
    # Text was prefetched into the mirror; reading again does not download.
    downloads = len(drive.download_auth_headers)
    storage.read("notas/a.md")
    assert len(drive.download_auth_headers) == downloads
    # The pre-signed download URL never receives the bearer token.
    assert set(drive.download_auth_headers) == {None}
    # Binary files are downloaded on demand and not mirrored.
    assert storage.read("anexo.pdf")[0] == b"%PDF-1.4"


def test_changes_are_redelivered_until_acknowledged(storage, drive):
    first = storage.changes()
    assert len(storage.changes()) == len(first)  # nothing acked yet
    storage.ack(first)
    assert storage.changes() == []


def test_incremental_edit_rename_and_delete(storage, drive):
    storage.ack(storage.changes())
    vault = drive.vault_id
    a = drive.find(vault, "notas/a.md")
    drive.put_file(vault, "notas/a.md", b"# A2\n")
    assert paths(storage.changes()) == {("notas/a.md", False)}
    assert storage.read("notas/a.md")[0] == b"# A2\n"
    storage.ack(storage.changes())

    # Renaming a folder moves everything below it, even though Graph only
    # reports the folder itself.
    drive.rename(drive.find(vault, "notas"), "Notas novas")
    changed = paths(storage.changes())
    assert changed == {
        ("notas/a.md", True),
        ("notas/sub/b.md", True),
        ("Notas novas/a.md", False),
        ("Notas novas/sub/b.md", False),
    }
    storage.ack(storage.changes())
    downloads = len(drive.download_auth_headers)
    assert storage.read("Notas novas/a.md")[0] == b"# A2\n"
    assert len(drive.download_auth_headers) == downloads  # same content tag: no download

    drive.delete(drive.find(vault, "Notas novas/sub"))
    assert paths(storage.changes()) == {("Notas novas/sub/b.md", True)}
    storage.ack(storage.changes())
    assert storage.stat("Notas novas/sub/b.md") is None
    assert storage.stat("Notas novas/a.md").item_id == a.id


def test_write_with_version_check_and_conflict_refresh(storage, drive):
    storage.ack(storage.changes())
    _, meta = storage.read("notas/a.md")
    new = storage.write("notas/a.md", b"# A editada\n", meta.version)
    assert drive.find(drive.vault_id, "notas/a.md").content == b"# A editada\n"
    assert new.version != meta.version
    assert storage.changes() == []  # our own write is not reported back as a change

    drive.put_file(drive.vault_id, "notas/a.md", b"# outro aparelho\n")
    with pytest.raises(VersionConflict):
        storage.write("notas/a.md", b"# perdida\n", new.version)
    # The conflict refreshed the item: a re-read gets the other device's text.
    data, fresh = storage.read("notas/a.md")
    assert data == b"# outro aparelho\n"
    storage.write("notas/a.md", b"# mesclada\n", fresh.version)


def test_create_in_new_folders_and_refuse_existing(storage, drive):
    storage.ack(storage.changes())
    meta = storage.write("Projetos/Novo/Tarefas/x.md", b"---\ntipo: tarefa\n---\n", None)
    assert meta.path == "Projetos/Novo/Tarefas/x.md"
    assert drive.find(drive.vault_id, "Projetos/Novo/Tarefas/x.md") is not None
    with pytest.raises(AlreadyExists):
        storage.write("notas/a.md", b"x", None)
    with pytest.raises(AlreadyExists):
        storage.write("NOTAS/A.md", b"x", None)  # OneDrive names are case-insensitive
    assert storage.changes() == []


def test_move_creates_destination_and_keeps_mirror(storage, drive):
    storage.ack(storage.changes())
    storage.read("notas/a.md")
    meta = storage.move("notas/a.md", "_sistema/lixeira/2026-12-11/notas/a.md")
    assert meta.path == "_sistema/lixeira/2026-12-11/notas/a.md"
    assert drive.find(drive.vault_id, "notas/a.md") is None
    assert storage.stat("notas/a.md") is None
    assert storage.read(meta.path)[0] == b"# A\n"
    assert storage.changes() == []
    with pytest.raises(AlreadyExists):
        storage.move("notas/sub/b.md", meta.path)
    with pytest.raises(NotFound):
        storage.move("nao/existe.md", "x.md")


def test_throttling_is_retried_with_retry_after(storage, drive, sleeps):
    drive.fail_next = [(429, {"Retry-After": "7"}), (503, {})]
    assert len(storage.changes()) == 3
    assert sleeps == [7.0, 2.0]


def test_expired_delta_token_enumerates_again(storage, drive):
    storage.ack(storage.changes())
    link = storage.db.query_one("SELECT delta_link FROM sync_state")["delta_link"]
    drive.expired_tokens.add(link.rsplit("=", 1)[1])
    drive.items[drive.find(drive.vault_id, "notas/sub/b.md").id].deleted = True  # unseen
    drive.put_file(drive.vault_id, "nova.md", b"nova")
    assert paths(storage.changes()) == {("notas/sub/b.md", True), ("nova.md", False)}


def test_large_files_use_an_upload_session(tmp_path, drive):
    db = Database(tmp_path / "big.db")
    db.migrate()
    graph = GraphClient(
        lambda force_refresh=False: "tok", http=drive.client(), sleep=lambda s: None
    )
    st = OneDriveStorage(db, graph, tmp_path / "m", simple_upload_max=10, upload_chunk=8)
    st.configure(DRIVE, drive.vault_id, "Documentos/Vault")
    st.ack(st.changes())
    payload = b"0123456789abcdefghij-big"
    meta = st.write("grande.md", payload, None)
    assert drive.find(drive.vault_id, "grande.md").content == payload
    st.write("grande.md", payload + b"!", meta.version)
    assert drive.find(drive.vault_id, "grande.md").content == payload + b"!"
    assert len(drive.uploads) == 2


def test_folder_browsing(storage, drive):
    drive_id = storage.my_drive_id()
    root = storage.folder(drive_id, None)
    assert root.path == "" and [f.name for f in storage.subfolders(drive_id, None)] == [
        "Documentos"
    ]
    docs = storage.folder_by_path(drive_id, "Documentos")
    vault = storage.subfolders(drive_id, docs.id)[0]
    assert (vault.name, vault.path) == ("Vault", "Documentos/Vault")
    assert storage.folder(drive_id, vault.id).parent_id == docs.id
    with pytest.raises(NotFound):
        storage.folder_by_path(drive_id, "Documentos/fora.md")


def test_unauthorized_refreshes_the_token_once(tmp_path, drive):
    calls = []

    def token(force_refresh=False):
        calls.append(force_refresh)
        return "tok"

    db = Database(tmp_path / "t.db")
    db.migrate()
    st = OneDriveStorage(db, GraphClient(token, http=drive.client()), tmp_path / "m")
    drive.fail_next = [(401, {})]
    assert st.my_drive_id() == DRIVE
    assert calls == [False, True]
