"""The finance service over the vault. All data is invented."""

from __future__ import annotations

import shutil

import pytest

from assistant.app import Services
from assistant.finance.ledger import Ledger
from assistant.finance.model import FinanceError, bank_text, card_dates, parse_date, plain_text
from assistant.storage.base import VersionConflict
from assistant.vault.config import ConfigError, VaultConfig

AI = "ia:Assistente"
USER = "usuario"
ROOT = "2. Areas/Finanças Pessoais"


@pytest.fixture
def fin(settings, vault_dir):
    shutil.rmtree(vault_dir / ROOT, ignore_errors=True)  # start without the example's data
    svc = Services(settings, {"ASSISTANT_CONFIG__FINANCAS__ATIVO": "true"})
    svc.sync_once()
    f = svc.finance
    f.save_account(who=USER, name="Banco Fictício", kind="corrente")
    f.save_account(who=USER, name="Cartão Fictício", kind="cartao", closing_day=28, due_day=5)
    f.save_category(who=USER, group="Comida", label="Feira", essential=True)
    f.save_category(who=USER, group="Entradas", label="Salário", nature="receita")
    f.services = svc
    return f


def expense(fin, who=USER, **kw):
    values = dict(
        account="banco-ficticio", date="2027-03-10", amount="-12,34", description="Barraca"
    )
    return fin.create_transaction(who=who, **{**values, **kw})


def test_disabled_by_default(settings):
    assert VaultConfig.load(None, {}).finance_enabled is False


@pytest.mark.parametrize(
    "yaml",
    [
        "financas: {ativo: talvez}",
        "financas: sim",
        "financas: {inicio: 01/01/2026}",
        "financas: {revisao: {lembrar: '25:00'}}",
        "financas: {revisao: {dias: muitos}}",
    ],
)
def test_bad_finance_config_is_reported(yaml):
    with pytest.raises(ConfigError):
        VaultConfig.load(yaml, {})


def test_owner_confirms_and_ai_only_suggests(fin):
    assert expense(fin, category="comida.feira")["estado"] == "confirmada"
    assert expense(fin, who=AI, category="comida.feira")["estado"] == "sugerida"
    assert expense(fin, who=AI)["estado"] == "pendente"


def test_a_connection_named_like_the_owner_is_still_an_ai(fin):
    for who in ("ia:usuario", "regra", "app", "usuario via ia:X"):
        assert expense(fin, who=who, category="comida.feira")["estado"] == "sugerida"


def test_owner_picking_the_suggestion_confirms_it(fin):
    row = expense(fin, who=AI, category="comida.feira")
    row = fin.update_transaction(row["id"], who=USER, category="comida.feira")
    assert (row["estado"], row["decidido_por"]) == ("confirmada", USER)


def test_ai_cannot_change_a_confirmed_row(fin):
    row = expense(fin, category="comida.feira")
    for change in (
        {"category": "entradas.salario"},
        {"category": ""},
        {"amount": "-1,00"},
        {"remove": True},
    ):
        with pytest.raises(FinanceError, match="confirmado"):
            fin.update_transaction(row["id"], who=AI, **change)
    with pytest.raises(FinanceError, match="confirmado"):
        fin.split_transaction(row["id"], [{"amount": "-12,00"}, {"amount": "-0,34"}], who=AI)
    assert fin.update_transaction(row["id"], who=AI, note="feira de sábado")["nota"]
    assert fin.transaction(row["id"])["estado"] == "confirmada"


def test_bank_facts_cannot_be_edited(fin):
    path = fin.ledger_path(parse_date("2027-03-01"))
    expense(fin)
    row = {
        "id": "banco1",
        "conta": "banco-ficticio",
        "origem": "pluggy",
        "data": "2027-03-02",
        "valor": "-9.90",
    }
    fin.edit_csv(path, lambda led: led.add(row), who="regra", action="t")
    for change in ({"amount": "-1"}, {"date": "2027-03-03"}, {"remove": True}):
        with pytest.raises(FinanceError, match="banco"):
            fin.update_transaction("banco1", who=USER, **change)
    assert fin.update_transaction("banco1", who=USER, category="comida.feira")["categoria"]


def test_stale_version_is_refused(fin):
    row = expense(fin)
    fin.update_transaction(row["id"], who=USER, note="mudou")
    with pytest.raises(FinanceError, match="mudou"):
        fin.update_transaction(row["id"], who=USER, note="velho", version=row["versao"])


def test_same_key_never_creates_twice(fin):
    first = expense(fin, key="toqueduplo1")
    assert expense(fin, key="toqueduplo1")["id"] == first["id"]
    assert fin.transactions()["total"] == 1


def test_split_replaces_the_row_in_lists_and_totals(fin):
    row = expense(fin, amount="-100,00")
    with pytest.raises(FinanceError, match="somar"):
        fin.split_transaction(row["id"], [{"amount": "-60"}, {"amount": "-30"}], who=USER)
    with pytest.raises(FinanceError, match="sinal"):
        fin.split_transaction(row["id"], [{"amount": "-120"}, {"amount": "20"}], who=USER)
    parts = fin.split_transaction(
        row["id"],
        [{"amount": "-70,01", "category": "comida.feira"}, {"amount": "-29,99"}],
        who=USER,
    )
    assert fin.transactions()["total"] == 2
    totals = fin.totals("2027-03")
    assert totals["cents"]["despesa"] == -7001
    assert totals["cents"]["sem_categoria_saidas"] == -2999
    assert totals["reviewed_percent"] == 50
    assert {p["parte_de"] for p in parts} == {row["id"]}
    with pytest.raises(FinanceError, match="dividido"):
        fin.update_transaction(row["id"], who=USER, amount="-90")


def test_removed_manual_row_stays_in_the_file_but_not_in_totals(fin, vault_dir):
    row = expense(fin)
    fin.update_transaction(row["id"], who=USER, remove=True)
    assert fin.transactions()["total"] == 0
    text = (vault_dir / fin.ledger_path(parse_date("2027-03-10"))).read_text()
    assert row["id"] in text and "removido" in text


def test_row_stays_in_its_file_when_the_date_changes(fin, vault_dir):
    row = expense(fin)
    row = fin.update_transaction(row["id"], who=USER, date="2027-04-02")
    assert row["competencia"] == "2027-04"
    assert row["id"] in (vault_dir / fin.ledger_path(parse_date("2027-03-01"))).read_text()


@pytest.mark.parametrize(
    "day,closing,due",
    [
        ("2027-01-27", "2027-01-28", "2027-02-05"),
        ("2027-01-28", "2027-02-28", "2027-03-05"),
        ("2027-01-30", "2027-02-28", "2027-03-05"),
        ("2027-12-29", "2028-01-28", "2028-02-05"),
    ],
)
def test_card_dates(day, closing, due):
    got = card_dates(parse_date(day), 28, 5)
    assert [d.isoformat() for d in got] == [closing, due]


def test_manual_card_purchase_has_three_dates(fin):
    row = expense(fin, account="cartao-ficticio", date="2027-01-30")
    assert (row["competencia"], row["fechamento"], row["data_caixa"]) == (
        "2027-01",
        "2027-02-28",
        "2027-03-05",
    )


def test_text_is_safe_to_open_in_a_spreadsheet():
    assert plain_text('=HYPERLINK("x")').startswith("HYPERLINK")
    assert plain_text(" +-@=cmd\nlinha\u202e2") == "cmd linha 2"
    assert bank_text("Pix 000.000.000-00 Fulano") == "Pix ••• Fulano"
    assert bank_text("Pix •••.000.000-•• Fulano") == "Pix ••• Fulano"
    assert bank_text("TED 00.000.000/0001-00 ag 12") == "TED ••• ag 12"
    assert bank_text("Conta 12345678-9") == "Conta •••"
    assert bank_text("Parcela 2/10 em 12/2026") == "Parcela 2/10 em 12/2026"


def test_category_edit_keeps_the_rest_of_the_note(fin, vault_dir):
    note = vault_dir / ROOT / "Categorias.md"
    note.write_text(
        "---\ntipo: categorias\ncategorias:\n"
        "  # essenciais\n"
        "  - {id: comida.feira, grupo: Comida, nome: Feira, cor: verde}\n"
        "  - {id: casa.luz, grupo: Casa, nome: Luz}\n"
        "outra: fica\n---\ncorpo\n"
    )
    fin.services.sync_once()
    fin.save_category(who=USER, category_id="comida.feira", group="Comida", label="Feira livre")
    fin.save_category(who=USER, group="Casa", label="Gás")
    text = note.read_text()
    assert "  # essenciais\n" in text and '"verde"' in text
    assert "  - {id: casa.luz, grupo: Casa, nome: Luz}\n" in text
    assert text.endswith("outra: fica\n---\ncorpo\n")
    ids = [c["id"] for c in fin.categories()]
    assert ids == ["comida.feira", "casa.luz", "casa.gas"]


def test_balance_of_a_day_is_replaced_not_repeated(fin):
    fin.record_balance(who=USER, account="banco-ficticio", amount="10", date="2027-03-01")
    fin.record_balance(who=USER, account="banco-ficticio", amount="0", date="2027-03-01")
    accounts = {a["id"]: a for a in fin.accounts()}
    assert accounts["banco-ficticio"]["balance"] == 0
    assert fin.db.query_one("SELECT COUNT(*) AS n FROM finance_balances")["n"] == 1


def test_bad_rows_are_reported_and_kept(fin, vault_dir):
    good = expense(fin)
    file = vault_dir / fin.ledger_path(parse_date("2027-03-01"))
    broken = file.read_text() + "quebrada,so-duas\n"
    file.write_text(broken)
    fin.services.sync_once()
    problems = fin.db.query("SELECT message FROM problems WHERE path LIKE '%2027-03.csv'")
    assert problems and "quebrada" not in " ".join(p["message"] for p in problems)
    fin.update_transaction(good["id"], who=USER, note="ok")
    assert "quebrada,so-duas\n" in file.read_text()


def test_losing_write_keeps_the_other_writers_row(fin, monkeypatch):
    expense(fin)
    storage = fin.vault.storage
    real = storage.write
    once = []

    def racing(path, data, expected):
        if not once and expected is not None and path.endswith(".csv"):
            once.append(1)
            led = Ledger.parse(storage.read(path)[0].decode())
            led.add(
                {"id": "outro", "conta": "banco-ficticio", "data": "2027-03-05", "valor": "-1.00"}
            )
            real(path, led.text().encode(), expected)
            raise VersionConflict("o arquivo mudou")
        return real(path, data, expected)

    monkeypatch.setattr(storage, "write", racing)
    expense(fin, description="Segundo")
    assert fin.transactions()["total"] == 3


def test_deleting_sqlite_loses_nothing(fin, settings, tmp_path):
    expense(fin, category="comida.feira")
    fin.record_balance(who=USER, account="banco-ficticio", amount="99,90")
    tables = ("finance_accounts", "finance_categories", "finance_transactions", "finance_balances")
    dump = lambda db: {t: sorted(map(tuple, db.query(f"SELECT * FROM {t}"))) for t in tables}  # noqa: E731
    before = dump(fin.db)
    fresh = Services(
        settings.model_copy(update={"data_dir": tmp_path / "outro"}),
        {"ASSISTANT_CONFIG__FINANCAS__ATIVO": "true"},
    )
    fresh.indexer.reindex_all()
    assert dump(fresh.db) == before
    fresh.indexer.reindex_all()
    assert dump(fresh.db) == before
