"""Finance on OneDrive (fake Graph, fake Pluggy): where production really writes."""

from __future__ import annotations

import csv
import datetime as dt
import io
from zoneinfo import ZoneInfo

import httpx
import pytest

from assistant.finance.model import FinanceError
from assistant.storage.base import StorageError

from .fake_graph import FakeDrive
from .fake_pluggy import BANK, ITEM, FakePluggy, txn
from .test_onedrive import upload_example
from .test_onedrive_app import OWNER, FakeMsal, make_client, sign_in

DATA = "2. Areas/Finanças Pessoais/Dados/Lançamentos"
USER = "usuario"


@pytest.fixture
def drive() -> FakeDrive:
    FakeMsal.accounts, FakeMsal.revoked = [], False
    d = FakeDrive(page_size=50)
    vault = d.add_folder("Vault", d.add_folder("Documentos").id)
    d.vault_id = vault.id
    upload_example(d, vault.id)
    return d


@pytest.fixture
def bank() -> FakePluggy:
    b = FakePluggy()
    today = dt.datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    b.transactions[BANK] = [
        txn(f"t{i}", -10.0 - i, (today - dt.timedelta(days=i % 300)).isoformat(), f"Loja {i % 37}")
        for i in range(1500)
    ]
    return b


def start(path, drive, bank, monkeypatch):
    client, svc = make_client(
        path,
        drive,
        monkeypatch,
        onedrive_vault_path="Documentos/Vault",
        pluggy_client_id="i",
        pluggy_client_secret="s",
        pluggy_item_ids=ITEM,
    )
    svc.finance_sync.transport = bank.transport
    return client, svc


def imported(drive) -> list[dict[str, str]]:
    out = []
    for item in drive.items.values():
        if item.deleted or item.folder or not item.name.endswith(".csv"):
            continue
        if DATA in drive.path_of(item):
            rows = csv.DictReader(io.StringIO(item.content.decode()))
            out += [r for r in rows if r.get("origem") == "pluggy"]
    return out


def connect(svc):
    svc.finance_sync.discover()
    since = (svc.finance.today() - dt.timedelta(days=340)).isoformat()
    svc.finance_sync.map_account(BANK, who=USER, account="banco-exemplo", since=since)


def test_import_is_idempotent_and_survives_a_new_database(tmp_path, drive, bank, monkeypatch):
    client, svc = start(tmp_path / "a", drive, bank, monkeypatch)
    with client:
        sign_in(client, OWNER)
        svc.sync_once()
        connect(svc)
        drive.calls.clear()
        result = svc.finance_sync.run()
        assert (result["errors"], result["added"]) == ([], 1500)
        puts = [c for c in drive.calls if c[0] == "PUT"]
        assert len(puts) < 40, "one write per file, not per row"
        assert len(imported(drive)) == 1500
        drive.calls.clear()
        assert svc.finance_sync.run()["added"] == 0
        assert [c for c in drive.calls if c[0] == "PUT"] == []

    FakeMsal.accounts = []
    client, svc = start(tmp_path / "b", drive, bank, monkeypatch)  # a redeploy without the volume
    with client:
        sign_in(client, OWNER)
        svc.sync_once()
        result = svc.finance_sync.run()
        assert (result["errors"], result["added"]) == ([], 0)
        assert len({r["id"] for r in imported(drive)}) == len(imported(drive)) == 1500


def test_a_half_written_import_finishes_without_duplicates(tmp_path, drive, bank, monkeypatch):
    client, svc = start(tmp_path, drive, bank, monkeypatch)
    with client:
        sign_in(client, OWNER)
        svc.sync_once()
        connect(svc)
        create, seen = drive._create_by_path, []

        def flaky(base, rel, content, query):
            if "Lançamentos" in rel:
                seen.append(rel)
                if len(seen) >= 3:
                    return httpx.Response(403, json={"error": {"code": "accessDenied"}})
            return create(base, rel, content, query)

        monkeypatch.setattr(drive, "_create_by_path", flaky)
        assert svc.finance_sync.run()["errors"]
        assert 0 < len(imported(drive)) < 1500
        monkeypatch.setattr(drive, "_create_by_path", create)
        svc.sync_once()
        assert svc.finance_sync.run()["errors"] == []
        assert len({r["id"] for r in imported(drive)}) == len(imported(drive)) == 1500


def test_approval_loses_to_an_edit_made_in_obsidian_meanwhile(tmp_path, drive, bank, monkeypatch):
    bank.transactions[BANK] = bank.transactions[BANK][:1]
    client, svc = start(tmp_path, drive, bank, monkeypatch)
    with client:
        sign_in(client, OWNER)
        svc.sync_once()
        connect(svc)
        svc.finance_sync.run()
        [row] = [r for r in svc.finance.transactions()["items"] if r.get("origem") == "pluggy"]
        category = svc.finance.categories()[0]["id"]
        asked = [{"id": row["id"], "version": row["versao"], "category": category}]
        [row] = svc.finance_review.propose(asked, who="ia:Assistente")["done"]
        path = svc.finance.ledger_path(dt.date.fromisoformat(row["data"]))
        edited = drive.find(drive.vault_id, path).content.replace(b"Loja 0", b"Loja editada")
        drive.put_file(drive.vault_id, path, edited)  # not synced yet
        shown = [{"id": row["id"], "version": row["versao"], "category": category}]
        try:
            assert svc.finance_review.approve(shown, who=USER)["refused"]
        except (FinanceError, StorageError) as exc:
            pytest.fail(f"should be refused per row: {type(exc).__name__}")
        [kept] = imported(drive)
        assert (kept["descricao"], kept["estado"]) == ("Loja editada", "sugerida")
