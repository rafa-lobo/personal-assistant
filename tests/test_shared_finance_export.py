from __future__ import annotations

import datetime as dt
import io
import zipfile

import pytest
from openpyxl import Workbook, load_workbook

from assistant.finance.shared_workbook import write_cell
from assistant.storage.base import StorageError

from .fake_graph import FakeDrive
from .fake_pluggy import BANK as PROVIDER_ACCOUNT
from .fake_pluggy import ITEM, FakePluggy, txn
from .test_finance_links import MOVE, add, bill, cells, link
from .test_onedrive import upload_example
from .test_onedrive_app import OWNER, FakeMsal, make_client, sign_in

ROOT = "2. Areas/Finanças Pessoais"
FOLDER = f"{ROOT}/Compartilhado"
MANUAL = f"{FOLDER}/Compartilhado-manual.csv"
DEC = f"{FOLDER}/Compartilhado-2026-12.xlsx"
JAN = f"{FOLDER}/Compartilhado-2027-01.xlsx"
FEB = f"{FOLDER}/Compartilhado-2027-02.xlsx"

BANK, CARD = "banco-exemplo", "cartao-exemplo"
FOOD = "comida.supermercado"
DEPOSIT = "casal.minha-contribuicao"
DAY = "2026-12-19"
CONFIG = """
  exportacao_compartilhada:
    ativa: true
    espaco: casal
    contas: [banco-exemplo, cartao-exemplo]
    inicio: "2026-12-19"
    pasta: Compartilhado
"""


def configure(svc, read, write):
    for file in ("Banco Exemplo.md", "Cartão Exemplo.md"):
        path = f"{ROOT}/Contas/{file}"
        contents = read(path)
        assert "espaco: pessoal" in contents
        write(path, contents.replace("espaco: pessoal", "espaco: casal"))
    config = "_sistema/config.yaml"
    write(config, read(config).replace("financas:\n", "financas:\n" + CONFIG))
    write(MANUAL, "referência,exportacao-manual-exclusiva\n")
    svc.sync_once(export=False)


@pytest.fixture
def configured(services, vault_dir):
    def write(path, text):
        target = vault_dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    configure(services, lambda path: (vault_dir / path).read_text(encoding="utf-8"), write)
    return services


def operation(fin, label, amount="-10", account=BANK, day=DAY, category=FOOD, **kwargs):
    return add(fin, account, day, amount, category, description=label, **kwargs)


def read(svc, path=DEC):
    return load_workbook(io.BytesIO(svc.storage.read(path)[0]))


def values(book, sheet):
    return list(book[sheet].values)[1:]


def labels(book):
    return [r[1] for r in values(book, "Compras e movimentações")]


def summary(book):
    return dict(book["Resumo"].values)


def test_effective_space_splits_and_excluded_rows(configured):
    svc = configured
    fin = svc.finance
    extra = fin.save_account(who="usuario", name="Conta fora", kind="corrente", space="casal")
    invested = fin.save_account(who="usuario", name="Investimento exemplo", kind="investimento")
    assert invested["kind"] == "investimento"
    operation(fin, "Fora da lista", account=extra["id"])
    operation(fin, "Antes do início", day="2026-12-18")
    operation(fin, "Removida", status_banco="removido")
    operation(fin, "Duplicata incerta", alerta="possivel_duplicata")
    for label in ("Duplicata A", "Duplicata B"):
        operation(fin, label, id_externo="duplicate-provider-synthetic")
    personal = operation(fin, "Compra pessoal", espaco_editado="pessoal")
    shared = operation(fin, "Compra compartilhada", amount="-70")
    # Use the ordinary split and space services. Only the second part is shared.
    a, b = fin.split_transaction(
        shared["id"],
        [{"amount": "-30", "category": FOOD}, {"amount": "-40", "category": FOOD}],
        who="usuario",
        version=shared["versao"],
    )
    fin.set_space(a["id"], "pessoal", who="usuario", version=a["versao"])
    svc.sync_once()
    book = read(svc)
    assert labels(book) == ["Compra compartilhada"]
    assert values(book, "Compras e movimentações")[0][3] == -40
    assert summary(book)["Despesas por competência"] == 40
    assert summary(book)["Lançamentos pendentes de classificação"] == 0
    assert svc.shared_finance.status()["error"] is None

    fin.set_space(personal["id"], "casal", who="usuario", version=personal["versao"])
    fin.set_space(b["id"], "pessoal", who="usuario", version=b["versao"])
    svc.sync_once()
    assert labels(read(svc)) == ["Compra pessoal"]

    visible = fin.transaction(personal["id"])
    fin.update_transaction(visible["id"], who="usuario", version=visible["versao"], remove=True)
    svc.sync_once()
    assert labels(read(svc)) == []


def test_installments_competence_rounding_and_ambiguity(configured):
    svc = configured
    fin = svc.finance
    for k in range(1, 11):
        day = dt.date(2026 + (k > 1), k - 1 if k > 1 else 12, 1)
        operation(
            fin,
            "Compra em dez vezes",
            "-120",
            account=CARD,
            hora="15:10",
            parcela=str(k),
            parcelas="10",
            compra_grupo="trusted-ten",
            competencia=f"{day:%Y-%m}",
            status_banco="efetivado" if k == 1 else "pendente",
        )
    for k, month, amount in ((1, "2026-12", "-15.01"), (2, "2027-01", "-15.00")):
        operation(
            fin,
            "Compra com arredondamento",
            amount,
            account=CARD,
            day="2026-12-20",
            parcela=str(k),
            parcelas="2",
            compra_grupo="trusted-rounding",
            competencia=month,
            status_banco="efetivado",
        )
        operation(
            fin,
            "Loja parecida",
            "-20",
            account=CARD,
            day="2026-12-21",
            parcela=str(k),
            parcelas="2",
            competencia=month,
        )
    svc.sync_once()
    dec = read(svc)
    rows = values(dec, "Compras e movimentações")
    assert rows[0][:7] == (
        dt.datetime(2026, 12, 19, 15, 10),
        "Compra em dez vezes",
        "Supermercado",
        -1200,
        "Cartão de crédito",
        "10 parcelas",
        -120,
    )
    assert rows[1][3] == -30.01
    assert rows[1][6] == "R$ 15,01 / R$ 15,00"
    assert [row[3] for row in rows[2:]] == [-20, -20]
    assert dec.worksheets[1]["A2"].number_format == "dd/mm/yyyy hh:mm"
    assert dec.worksheets[1]["A3"].number_format == "dd/mm/yyyy"
    assert values(read(svc, JAN), "Despesas por competência")[0][3] == -120
    assert values(read(svc, FEB), "Despesas por competência")[0][3] == -120
    future = values(dec, "Parcelas futuras")
    assert ("2027-01", 120, 35, None, None, None, None) in future
    assert {r[6] for r in future if r[0] == "2027-01"} >= {"Prevista", "Efetivada"}
    assert summary(dec)["Compras realizadas no mês · valor conhecido"] == 1270.01

    purchase = next(r for r in fin.transactions(space="casal", month="2027-02")["items"])
    fin.set_space(purchase["id"], "pessoal", who="usuario", version=purchase["versao"])
    svc.sync_once()
    assert values(read(svc, FEB), "Despesas por competência") == []
    assert values(read(svc), "Compras e movimentações")[0][3] == -1080


def test_roles_refunds_and_reclassification(configured):
    svc = configured
    fin = svc.finance
    fin.save_category(who="usuario", group="Casal", label="Minha contribuição", nature="receita")
    expense = operation(fin, "Compra reembolsada", "-100")
    other = operation(fin, "Outra compra", "-75")
    partial = operation(fin, "Parcial", "40", category=None)
    full = operation(fin, "Integral", "75", category=None)
    link(svc, "reembolso", partial, expense)
    link(svc, "estorno", full, other)
    operation(fin, "Contribuição de teste", "200", category=DEPOSIT)
    operation(fin, "Receita à parte", "5", category="entradas.salario")
    operation(fin, "Transferência sem consumo", "-50", category=MOVE)
    operation(fin, "Crédito de fatura", "60", account=CARD, tipo_banco="PAGAMENTO_FATURA")
    invoice = bill(fin, due="2026-12-23", closing="2026-12-15", total="60.00", account=CARD)
    debit = operation(fin, "Débito da fatura", "-60", day="2026-12-23", category=None)
    link(svc, "pagamento_fatura", debit, invoice, category=MOVE)
    pending = operation(fin, "Precisa classificar", "-20", category=None)
    svc.sync_once()
    metrics = summary(read(svc))
    assert metrics["Despesas por competência"] == 195
    assert metrics["Receitas e reembolsos"] == 120
    assert metrics["Contribuições para a conta"] == 200
    assert metrics["Despesas líquidas de reembolsos"] == 80
    assert metrics["Lançamentos pendentes de classificação"] == 1

    fin.update_transaction(
        pending["id"],
        category=FOOD,
        who="usuario",
        version=pending["versao"],
        description="Descrição revisada",
    )
    before = next(c for c in fin.categories() if c["id"] == FOOD)
    fin.save_category(
        who="usuario",
        category_id=FOOD,
        group=before["grp"],
        label="Mercado revisado",
    )
    svc.sync_once()
    book = read(svc)
    assert "Descrição revisada" in labels(book)
    assert summary(book)["Lançamentos pendentes de classificação"] == 0
    assert {r[2] for r in values(book, "Despesas por competência")} == {"Mercado revisado"}


def test_privacy_idempotency_dry_run_and_failure(configured, monkeypatch):
    svc = configured
    row = operation(
        svc.finance,
        '=HYPERLINK("https://example.invalid")',
        origem="pluggy",
        descricao_editada="@Mercado teste 000.000.000-00 e fake@example.invalid",
        contraparte="Contraparte Fictícia",
        nota="NOTA-PRIVADA",
        descricao_banco="BANCO-RAW",
        pergunta="SEGREDO-IA",
        aprovacao="SEGREDO-APROVACAO",
        id_externo="provider-id-not-for-export",
    )
    dry = svc.export_shared_finances("2026-12", dry_run=True)
    assert dry["months"] == {"2026-12": "would_update"}
    assert svc.shared_finance.status()["attempted_at"] is None
    assert svc.storage.stat(DEC) is None
    svc.sync_once()
    content, meta = svc.storage.read(DEC)
    book = read(svc)
    assert book.sheetnames == [
        "Resumo",
        "Compras e movimentações",
        "Despesas por competência",
        "Parcelas futuras",
    ]
    assert all(sheet.sheet_state == "visible" for sheet in book)
    assert all(c.data_type != "f" and c.comment is None for s in book for c in s._cells.values())
    assert book.worksheets[1].auto_filter.ref == "A1:J2"
    assert book.worksheets[1].freeze_panes == "A2"
    assert book.worksheets[1]["D2"].data_type == "n"
    with zipfile.ZipFile(io.BytesIO(content)) as zipped:
        assert not any("externalLinks" in name for name in zipped.namelist())
        text = b"".join(zipped.read(n) for n in zipped.namelist())
    for private in (
        row["id"],
        "provider-id-not-for-export",
        "000.000.000-00",
        "fake@example.invalid",
        "Contraparte",
        "NOTA-PRIVADA",
        "BANCO-RAW",
        "SEGREDO-IA",
        "SEGREDO-APROVACAO",
        "HYPERLINK",
        "banco-exemplo",
    ):
        assert private.encode() not in text
    assert svc.storage.read(MANUAL)[0] == b"refer\xc3\xaancia,exportacao-manual-exclusiva\n"
    assert not svc.db.query("SELECT path FROM files WHERE path LIKE ?", (f"{FOLDER}/%",))
    assert svc.export_shared_finances("2026-12")["months"] == {"2026-12": "unchanged"}
    assert svc.storage.stat(DEC).modified_at == meta.modified_at

    def fail(*args, **kwargs):
        raise StorageError("sensitive provider detail")

    with monkeypatch.context() as patch:
        patch.setattr(svc.vault, "write_shared_workbook", fail)
        cells(svc.finance, row, descricao_editada="Rótulo revisado")
        svc.sync_once()
        assert svc.storage.read(DEC)[0] == content
        assert svc.shared_finance.status()["error"] == "Falha na gravação (StorageError)."
    svc.sync_once()
    assert labels(read(svc)) == ["Rótulo revisado"]
    assert svc.shared_finance.status()["error"] is None

    with svc.finance_sync.batch_lock:
        assert svc.export_shared_finances("2026-12")["error"]
    assert svc.shared_finance.status()["error"] is None


def test_onedrive_updates_in_place_without_downloading_shared_files(tmp_path, monkeypatch):
    FakeMsal.accounts, FakeMsal.revoked = [], False
    drive = FakeDrive(page_size=50)
    vault = drive.add_folder("Vault", drive.add_folder("Documentos").id)
    drive.vault_id = vault.id
    upload_example(drive, vault.id)
    client, svc = make_client(tmp_path, drive, monkeypatch, onedrive_vault_path="Documentos/Vault")
    with client:
        sign_in(client, OWNER)
        svc.sync_once()
        configure(
            svc,
            lambda path: drive.find(vault.id, path).content.decode(),
            lambda path, text: drive.put_file(vault.id, path, text.encode()),
        )
        manual = drive.find(vault.id, MANUAL)
        assert not (svc.storage.mirror_dir / manual.id.replace("!", "_")).exists()
        row = operation(svc.finance, "Compra fictícia")
        svc.sync_once()
        item = drive.find(vault.id, DEC)
        assert item is not None
        assert labels(load_workbook(io.BytesIO(item.content))) == ["Compra fictícia"]
        item_id, etag = item.id, item.etag
        svc.sync_once()
        assert drive.find(vault.id, DEC).etag == etag
        cells(svc.finance, row, descricao_editada="Compra ajustada")
        svc.sync_once()
        item = drive.find(vault.id, DEC)
        assert item.id == item_id and item.etag != etag
        assert labels(load_workbook(io.BytesIO(item.content))) == ["Compra ajustada"]
        assert drive.find(vault.id, MANUAL).etag == manual.etag
        assert not (svc.storage.mirror_dir / item.id.replace("!", "_")).exists()


@pytest.mark.parametrize("value", ["=1+2", "+1+2", "-cmd", "@SUM(A1)", "#REF!"])
def test_workbook_cell_writer_never_interprets_text(value):
    book = Workbook()
    write_cell(book.active["A1"], value)
    data = io.BytesIO()
    book.save(data)
    data.seek(0)
    cell = load_workbook(data).active["A1"]
    assert cell.value == value
    assert cell.data_type == "s"


def test_bank_batch_is_published_on_next_vault_sync(configured):
    svc = configured
    bank = FakePluggy()
    bank.transactions[PROVIDER_ACCOUNT] = [txn("shared-test-only", -15, DAY, "Compra")]
    svc.finance_sync.settings = svc.settings.model_copy(
        update={"pluggy_client_id": "fake", "pluggy_client_secret": "fake", "pluggy_item_ids": ITEM}
    )
    svc.finance_sync.transport = bank.transport
    svc.finance_sync.discover()
    svc.finance_sync.map_account(PROVIDER_ACCOUNT, who="usuario", account=BANK, since=DAY)
    imported = svc.finance_sync.run()
    assert imported["errors"] == [] and imported["added"] == 1
    assert svc.storage.stat(DEC) is None
    bank.seen.clear()
    svc.sync_once()
    assert bank.seen == []
    assert summary(read(svc))["Despesas por competência"] == 15
    assert summary(read(svc))["Última atualização bancária"] == dt.datetime(2027, 3, 20, 5)
