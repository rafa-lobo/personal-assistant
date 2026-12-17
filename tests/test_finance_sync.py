"""Pluggy sync against a fake API, never the real one. All data is invented."""

from __future__ import annotations

import datetime as dt
import json
import logging
import shutil

import httpx
import pytest

from assistant.app import Services
from assistant.finance import sync as sync_module
from assistant.finance.ledger import Ledger
from assistant.finance.model import FinanceError
from assistant.finance.pluggy import PluggyClient, PluggyError

from .fake_pluggy import BANK, CARD, ITEM, OWN_DOCUMENT, FakePluggy, txn

USER, AI = "usuario", "ia:Assistente"
ROOT = "2. Areas/Finanças Pessoais"
TODAY = dt.date(2027, 3, 20)
LATER = "2027-03-20T20:00:00Z"


@pytest.fixture
def bank():
    return FakePluggy()


@pytest.fixture
def svc(settings, vault_dir, bank, monkeypatch):
    shutil.rmtree(vault_dir / ROOT, ignore_errors=True)
    configured = settings.model_copy(
        update={
            "pluggy_client_id": "id-ficticio",
            "pluggy_client_secret": "segredo-ficticio",
            "pluggy_item_ids": ITEM,
        }
    )
    env = {
        "ASSISTANT_CONFIG__FINANCAS__ATIVO": "true",
        "ASSISTANT_CONFIG__FINANCAS__INICIO": '"2026-06-01"',
    }
    services = Services(configured, env, pluggy_transport=bank.transport)
    monkeypatch.setattr(services.finance, "today", lambda: TODAY)
    services.sync_once()
    f = services.finance
    f.save_account(who=USER, name="Banco", kind="corrente")
    f.save_account(who=USER, name="Cartao", kind="cartao", closing_day=28, due_day=5)
    f.save_category(who=USER, group="Comida", label="Feira")
    return services


@pytest.fixture
def linked(svc):
    svc.finance_sync.discover()
    svc.finance_sync.map_account(BANK, who=USER, account="banco")
    svc.finance_sync.map_account(CARD, who=USER, account="cartao")
    return svc


def pull(svc, **kw):
    result = svc.finance_sync.run(**kw)
    assert not result["errors"], result["errors"]
    return result


def rows(svc, account="banco"):
    return svc.finance.transactions(account=account, limit=500)["items"]


def only(svc, account="banco"):
    found = rows(svc, account)
    assert len(found) == 1
    return found[0]


def snapshot(vault_dir):
    return {p: p.read_bytes() for p in (vault_dir / ROOT).rglob("*") if p.is_file()}


def many(n, day="2027-03-10"):
    return [txn(f"t{i}", -(i + 1) * 1.01, day, f"Loja {i}") for i in range(n)]


# ---- nothing without the owner -----------------------------------------------


def test_nothing_is_imported_before_the_owner_connects_an_account(svc, bank, vault_dir):
    bank.transactions[BANK] = many(3)
    before = snapshot(vault_dir)
    svc.finance_sync.discover()
    pull(svc)
    svc.finance_sync.run_if_due()
    assert snapshot(vault_dir) == before
    assert len(svc.finance_sync.status()["accounts"]) == 2


def test_an_ai_mapping_is_only_a_proposal(svc, bank):
    bank.transactions[BANK] = many(3)
    svc.finance_sync.discover()
    for who in (AI, "ia:usuario", "regra"):
        assert svc.finance_sync.map_account(BANK, who=who, account="banco")["state"] == "proposta"
    pull(svc)
    assert rows(svc) == []
    svc.finance_sync.map_account(BANK, who=USER, account="banco")
    pull(svc)
    assert len(rows(svc)) == 3
    with pytest.raises(FinanceError, match="só o dono"):
        svc.finance_sync.map_account(BANK, who=AI, account="banco")


def test_a_connection_without_approval_imports_nothing(svc, bank, vault_dir):
    data = vault_dir / ROOT / "Dados"
    data.mkdir(parents=True, exist_ok=True)
    (data / "Conexões.csv").write_text(
        "id,conta,item,desde,ativa,aprovado_por,aprovado_em\n"
        f"{BANK},banco,{ITEM},2026-06-01,sim,ia:X,2027-03-20\n"
    )
    bank.transactions[BANK] = many(3)
    pull(svc)
    assert rows(svc) == []


def test_a_vault_inside_the_repository_never_syncs(linked, bank, monkeypatch, vault_dir):
    monkeypatch.setattr(sync_module, "APP_DIR", vault_dir.resolve().parent)
    bank.seen.clear()
    with pytest.raises(FinanceError, match="repositório"):
        linked.finance_sync.run()
    with pytest.raises(FinanceError, match="repositório"):
        linked.finance_sync.discover()
    linked.finance_sync.run_if_due()
    assert bank.seen == []


def test_the_example_vault_counts_as_inside_the_repository(settings):
    example = sync_module.APP_DIR / "example" / "vault"
    inside = settings.model_copy(update={"local_vault_path": example})
    assert sync_module.vault_in_repository(inside)
    assert not sync_module.vault_in_repository(settings)


def test_card_and_bank_account_kinds_must_match(svc):
    svc.finance_sync.discover()
    with pytest.raises(FinanceError, match="cartão"):
        svc.finance_sync.map_account(CARD, who=USER, account="banco")


# ---- what is written ---------------------------------------------------------


def test_signs_dates_and_currency(linked, bank):
    bank.transactions[BANK] = [
        txn("deb", 10.0, "2027-03-02", "Saiu", type_="DEBIT"),  # the type is the direction
        txn("cre", 99.99, "2027-03-02", "Entrou", type_="CREDIT"),
        txn("noite", -1.0, "2027-03-01T01:30:00.000Z", "Noite"),
        txn("so-data", -2.0, "2027-03-01T00:00:00.000Z", "So data"),
    ]
    usd = txn("usd", 10.0, "2027-03-03", "Estrangeira", type_="DEBIT", currencyCode="USD")
    usd["amountInAccountCurrency"] = 57.86
    bank.transactions[CARD] = [usd, txn("est", -20.0, "2027-03-04", "Estorno", type_="CREDIT")]
    pull(linked)
    by = {r["descricao"]: r for r in rows(linked) + rows(linked, "cartao")}
    assert by["Saiu"]["centavos"] == -1000 and by["Entrou"]["centavos"] == 9999
    assert by["Noite"]["data"] == "2027-02-28" and by["Noite"]["competencia"] == "2027-02"
    assert by["So data"]["data"] == "2027-03-01"
    foreign = by["Estrangeira"]
    assert (foreign["centavos"], foreign["moeda"]) == (-5786, "USD")
    assert foreign["valor_original"] == "-10.00"
    assert by["Estorno"]["centavos"] == 2000


def test_installments_and_bill_dates(linked, bank):
    bank.bills[CARD] = [
        {
            "id": "fatura-1",
            "dueDate": "2027-03-07T03:00:00.000Z",
            "billClosingDate": "2027-02-28T03:00:00.000Z",
            "totalAmount": 100.0,
        }
    ]
    meta = {"purchaseDate": "2027-01-30T15:00:00.000Z", "totalInstallments": 3}
    bank.transactions[CARD] = [
        txn(
            "p2",
            50.0,
            "2027-02-28",
            creditCardMetadata={**meta, "installmentNumber": 2, "billId": "fatura-1"},
        ),
        txn("p3", 50.0, "2027-03-15", creditCardMetadata={**meta, "installmentNumber": 3}),
    ]
    pull(linked)
    by = {r["parcela"]: r for r in rows(linked, "cartao")}
    second, third = by["2"], by["3"]
    assert (second["data"], second["competencia"]) == ("2027-01-30", "2027-02")
    assert (second["fechamento"], second["data_caixa"]) == ("2027-02-28", "2027-03-07")
    assert (third["competencia"], third["data_caixa"]) == ("2027-03", "2027-05-05")


def test_documents_and_account_numbers_are_never_stored(linked, bank, vault_dir):
    own = txn(
        "own",
        -700.0,
        "2027-03-05",
        f"Pix {OWN_DOCUMENT}",
        paymentData={
            "receiver": {
                "documentNumber": {"value": OWN_DOCUMENT},
                "routingNumber": "999",
                "accountNumber": "7654321-0",
                "name": "Pessoa Fictícia",
            },
            "reason": "mensagem privada",
        },
    )
    other = txn(
        "other",
        -10.0,
        "2027-03-06",
        "Pix",
        paymentData={
            "receiver": {"documentNumber": {"value": "11.111.111/0001-11"}, "name": "Loja X"}
        },
    )
    bank.transactions[BANK] = [own, other]
    pull(linked)
    parties = {r["contraparte"] for r in rows(linked)}
    assert parties == {"Mesma titularidade (banco 999)", "Loja X"}
    stored = b"".join(snapshot(vault_dir).values()).decode()
    for secret in (OWN_DOCUMENT, "7654321", "12345678", "mensagem privada", "11.111.111"):
        assert secret not in stored
    assert "12345678" not in str(linked.finance_sync.status())


def test_two_syncs_without_changes_write_nothing(linked, bank, vault_dir):
    bank.transactions[BANK] = many(4)
    bank.transactions[CARD] = [txn("c", 12.0, "2027-03-03", creditCardMetadata={"billId": "f"})]
    bank.bills[CARD] = [{"id": "f", "dueDate": "2027-03-07", "totalAmount": 12.0}]
    pull(linked)
    before = snapshot(vault_dir)
    audit = linked.db.query_one("SELECT COUNT(*) AS n FROM audit_log")["n"]
    result = pull(linked)
    assert (result["added"], result["changed"], result["removed"]) == (0, 0, 0)
    assert snapshot(vault_dir) == before
    assert linked.db.query_one("SELECT COUNT(*) AS n FROM audit_log")["n"] == audit


def test_history_and_start_date(linked, bank):
    bank.transactions[BANK] = [
        txn("velho", -1.0, "2026-05-31", "Antes do inicio"),
        txn("hist", -2.0, "2027-03-16", "Historico"),
        txn("novo", -3.0, "2027-03-18", "Recente"),
    ]
    pull(linked)
    by = {r["descricao"]: r for r in rows(linked)}
    assert set(by) == {"Historico", "Recente"}
    assert by["Historico"]["lote"] == "historico" and not by["Recente"].get("lote")


def test_bill_difference_is_shown(linked, bank):
    bank.bills[CARD] = [{"id": "f", "dueDate": "2027-03-07", "totalAmount": 110.0}]
    bank.transactions[CARD] = [
        txn("a", 100.0, "2027-02-10", creditCardMetadata={"billId": "f"}),
        txn(
            "pg",
            -80.0,
            "2027-02-11",
            operationType="PAGAMENTO_FATURA",
            creditCardMetadata={"billId": "f"},
        ),
    ]
    pull(linked)
    bill = linked.finance_sync.status()["bills"][0]
    assert (bill["cents"], bill["items"], bill["difference"]) == (11000, 10000, 1000)


@pytest.mark.parametrize(
    ("payments", "kind", "items"),
    [
        ([{"amount": 100.0, "paymentDate": "2027-02-14"}], "PAGAMENTO_FATURA", 10000),
        ([{"amount": 100.0, "paymentDate": "2027-02-18"}], "PAGAMENTO", 0),  # far from it
        ([{"amount": 99.0, "paymentDate": "2027-02-15"}], "PAGAMENTO", 0),  # another amount
        ([], "PAGAMENTO", 0),
        ([{"amount": None, "paymentDate": "2027-02-15"}, "lixo"], "PAGAMENTO", 0),
        ([{"amount": 100.0, "paymentDate": None}], "PAGAMENTO", 0),
    ],
)
def test_payment_sent_as_a_purchase_type_needs_the_banks_own_record(
    linked, bank, payments, kind, items
):
    bank.bills[CARD] = [
        {"id": "f", "dueDate": "2027-03-07", "totalAmount": 100.0, "payments": payments}
    ]
    bill = {"billId": "f"}
    bank.transactions[CARD] = [
        txn("compra", 100.0, "2027-02-10", operationType="PAGAMENTO", creditCardMetadata=bill),
        txn("credito", -100.0, "2027-02-15", operationType="PAGAMENTO", creditCardMetadata=bill),
    ]
    pull(linked)
    types = {r["centavos"]: r["tipo_banco"] for r in rows(linked, "cartao")}
    assert types == {-10000: "PAGAMENTO", 10000: kind}
    assert linked.finance_sync.status()["bills"][0]["items"] == items


def test_a_payment_the_bank_lists_later_is_reclassified_keeping_the_judgment(linked, bank):
    bill = {"id": "f", "dueDate": "2027-03-07", "totalAmount": 0.0, "payments": []}
    bank.bills[CARD] = [bill]
    bank.transactions[CARD] = [txn("c", -100.0, "2027-02-15", operationType="PAGAMENTO")]
    pull(linked)
    row = only(linked, "cartao")
    linked.finance.update_transaction(row["id"], who=USER, category="comida.feira")
    bill["payments"] = [{"amount": 100.0, "paymentDate": "2027-02-15"}]
    pull(linked)
    row = only(linked, "cartao")
    assert (row["tipo_banco"], row["estado"], row["categoria"]) == (
        "PAGAMENTO_FATURA",
        "confirmada",
        "comida.feira",
    )


def test_balances_one_a_day_and_card_is_owed(linked, bank):
    pull(linked)
    bank.accounts[0]["balance"] = 900.0
    pull(linked)
    balances = {a["id"]: a["balance"] for a in linked.finance.accounts()}
    assert balances == {"banco": 90000, "cartao": -30000}
    assert linked.db.query_one("SELECT COUNT(*) AS n FROM finance_balances")["n"] == 2


# ---- matching ----------------------------------------------------------------


def test_two_identical_purchases_on_one_day_stay_two(linked, bank):
    bank.transactions[BANK] = [txn("a", -5.0, "2027-03-18"), txn("b", -5.0, "2027-03-18")]
    pull(linked)
    pull(linked)
    assert len(rows(linked)) == 2


def test_changed_id_keeps_the_judgment(linked, bank):
    bank.transactions[CARD] = [txn("pend", 42.0, "2027-03-15", status="PENDING")]
    pull(linked)
    row = only(linked, "cartao")
    linked.finance.update_transaction(row["id"], who=USER, category="comida.feira", note="minha")
    bank.transactions[CARD] = [txn("post", 42.0, "2027-03-17")]
    result = pull(linked)
    new = only(linked, "cartao")
    assert result["added"] == 0 and new["id"] == row["id"]
    assert (new["id_externo"], new["ids_anteriores"]) == ("post", "pend")
    assert (new["categoria"], new["estado"], new["nota"]) == ("comida.feira", "confirmada", "minha")
    assert new["status_banco"] == "efetivado"
    bank.transactions[CARD] = [txn("pend", 42.0, "2027-03-17")]  # the old id comes back
    assert pull(linked)["added"] == 0


def test_bank_id_matches_when_the_description_changes(linked, bank):
    bank.transactions[BANK] = [txn("a", -8.0, "2027-03-15", "Compra", providerId="prov-1")]
    pull(linked)
    first = only(linked)["id"]
    bank.transactions[BANK] = [txn("b", -8.0, "2027-03-16", "Loja Final", providerId="prov-1")]
    pull(linked)
    assert only(linked)["id"] == first


def test_a_bank_id_repeated_by_each_month_does_not_merge_them(linked, bank):
    bank.transactions[BANK] = [txn("jan", -30.0, "2027-01-10", providerId="mesmo")]
    pull(linked)
    bank.transactions[BANK] = [txn("fev", -30.0, "2027-02-10", providerId="mesmo")]  # jan is gone
    pull(linked)
    assert len(rows(linked)) == 2


def test_ambiguous_match_is_a_flagged_new_row_never_a_merge(linked, bank):
    bank.transactions[BANK] = [txn("a", -5.0, "2027-03-15"), txn("b", -5.0, "2027-03-15")]
    pull(linked)
    bank.transactions[BANK] = [txn("c", -5.0, "2027-03-16")]
    pull(linked)
    found = rows(linked)
    assert len(found) == 3
    assert [r["alerta"] for r in found if r["id_externo"] == "c"] == ["possivel_duplicata"]


def test_overlap_with_a_manual_row_is_flagged(linked, bank):
    linked.finance.create_transaction(
        who=USER, account="banco", date="2027-03-15", amount="-25", description="Pizza"
    )
    bank.transactions[BANK] = [txn("a", -25.0, "2027-03-16", "Pizzaria")]
    pull(linked)
    assert sorted(r.get("alerta", "") for r in rows(linked)) == ["", "possivel_duplicata"]


def test_changed_amount_on_confirmed_row_keeps_category_and_flags(linked, bank):
    bank.transactions[BANK] = [txn("a", -10.0, "2027-03-15")]
    pull(linked)
    linked.finance.update_transaction(only(linked)["id"], who=USER, category="comida.feira")
    bank.transactions[BANK] = [txn("a", -11.5, "2027-03-15")]
    pull(linked)
    row = only(linked)
    assert (row["centavos"], row["categoria"], row["alerta"]) == (
        -1150,
        "comida.feira",
        "valor_alterado",
    )


def test_changed_amount_on_a_split_row_is_flagged(linked, bank):
    bank.transactions[BANK] = [txn("a", -10.0, "2027-03-15")]
    pull(linked)
    parent = only(linked)["id"]
    linked.finance.split_transaction(parent, [{"amount": "-4"}, {"amount": "-6"}], who=USER)
    bank.transactions[BANK] = [txn("a", -12.0, "2027-03-15")]
    pull(linked)
    assert linked.finance.transaction(parent)["alerta"] == "valor_alterado_dividido"
    assert len(rows(linked)) == 2


# ---- vanishing ---------------------------------------------------------------


def test_removed_only_after_a_second_refresh_and_restored_if_it_returns(linked, bank):
    everything = many(8)
    bank.transactions[BANK] = everything
    pull(linked)
    bank.transactions[BANK] = everything[1:]
    pull(linked)
    pull(linked)  # same bank refresh: proves nothing new
    assert len(rows(linked)) == 8
    bank.refresh(LATER)
    assert pull(linked)["removed"] == 1
    assert len(rows(linked)) == 7
    bank.transactions[BANK] = everything
    pull(linked)
    assert len(rows(linked)) == 8


@pytest.mark.parametrize("keep", [0, 7, 48])
def test_empty_or_mass_vanishing_is_held(linked, bank, keep):
    total = 60 if keep == 48 else 10
    bank.transactions[BANK] = many(total)
    pull(linked)
    bank.transactions[BANK] = many(total)[:keep]
    assert pull(linked)["held"] == total - keep
    bank.refresh(LATER)
    assert pull(linked)["removed"] == 0
    assert len(rows(linked)) == total
    assert linked.finance_sync.problems()
    assert pull(linked, accept_removals=BANK)["removed"] == total - keep
    assert len(rows(linked)) == keep
    assert not linked.finance_sync.problems()


@pytest.mark.parametrize("keep", [0, 3])
def test_accepting_never_removes_more_than_was_waiting(linked, bank, keep):
    bank.transactions[BANK] = many(40)
    pull(linked)
    bank.transactions[BANK] = many(40)[:28]
    assert pull(linked)["held"] == 12
    bank.transactions[BANK] = many(40)[:keep]  # worse than what the owner saw
    result = pull(linked, accept_removals=BANK)
    assert (result["removed"], result["held"]) == (0, 40 - keep)
    assert len(rows(linked)) == 40


def test_rows_leaving_the_365_day_window_are_kept(linked, bank, monkeypatch):
    bank.transactions[BANK] = [txn("velho", -9.0, "2026-06-03"), *many(6)]
    pull(linked)
    monkeypatch.setattr(linked.finance, "today", lambda: dt.date(2027, 6, 6))
    bank.transactions[BANK] = many(6)
    pull(linked)
    bank.refresh(LATER)
    assert pull(linked)["removed"] == 0
    assert len(rows(linked)) == 7


def installments(count, purchase, posted):
    meta = {"purchaseDate": f"{purchase}T15:00:00.000Z", "totalInstallments": count}
    return [
        txn(f"p{k}", 100.0, posted, "Sofa", creditCardMetadata={**meta, "installmentNumber": k})
        for k in range(1, count + 1)
    ]


@pytest.mark.parametrize("count", [3, 6, 12])
@pytest.mark.parametrize("posted", ["2026-06-05", "2026-06-08"])
def test_installments_leaving_the_window_together_are_kept(
    linked, bank, monkeypatch, count, posted
):
    """The bank may date every installment in the month of the purchase."""
    others = [txn(f"o{i}", 10.0 + i, "2027-03-10", f"Outra {i}") for i in range(90)]
    bank.transactions[CARD] = others + installments(count, "2026-06-05", posted)
    pull(linked)
    before = len(rows(linked, "cartao"))
    monkeypatch.setattr(linked.finance, "today", lambda: dt.date(2027, 6, 10))
    bank.transactions[CARD] = others
    assert pull(linked)["held"] == 0
    bank.refresh(LATER)
    assert pull(linked)["removed"] == 0
    assert len(rows(linked, "cartao")) == before


def test_an_installment_still_in_the_window_is_removed_when_it_vanishes(linked, bank):
    others = [txn(f"o{i}", 10.0 + i, "2027-03-10", f"Outra {i}") for i in range(20)]
    meta = {
        "purchaseDate": "2026-01-10T15:00:00.000Z",
        "installmentNumber": 14,
        "totalInstallments": 18,
    }
    old = txn("p14", 100.0, "2027-02-10", "Sofa", creditCardMetadata=meta)
    bank.transactions[CARD] = [*others, old]
    pull(linked)
    bank.transactions[CARD] = others
    pull(linked)
    bank.refresh(LATER)
    assert pull(linked)["removed"] == 1


def test_a_bill_keeps_the_items_that_left_the_window(linked, bank, monkeypatch):
    bank.bills[CARD] = [{"id": "f", "dueDate": "2026-12-05", "totalAmount": 130.0}]
    meta = {
        "purchaseDate": "2026-06-05T15:00:00.000Z",
        "installmentNumber": 6,
        "totalInstallments": 6,
        "billId": "f",
    }
    recent = txn("b", 30.0, "2026-11-20", creditCardMetadata={"billId": "f"})
    old = txn("a", 100.0, "2026-06-05", "Sofa", creditCardMetadata=meta)
    bank.transactions[CARD] = [old, recent]
    pull(linked)
    monkeypatch.setattr(linked.finance, "today", lambda: dt.date(2027, 6, 10))
    bank.transactions[CARD] = [recent]
    pull(linked)
    assert linked.finance_sync.status()["bills"][0]["items"] == 13000


# ---- bank facts kept before the window drops them ----------------------------


def stored_bill(linked, year=2027):
    path = linked.finance.data_path("Faturas", f"{year}.csv")
    [row] = Ledger.parse(linked.vault.read_text(path)[0]).rows
    return row


def test_bank_wording_and_balance_after_are_kept_only_when_they_add_something(linked, bank):
    bank.transactions[BANK] = [
        txn("a", -10.0, "2027-03-10", "Mercado", descriptionRaw="MERC LTDA 12345678", balance=90.5),
        txn("b", -11.0, "2027-03-11", "Padaria", descriptionRaw="Padaria"),
        txn("c", -12.0, "2027-03-12", "Feira", balance="lixo"),
    ]
    pull(linked)
    by = {r["descricao"]: r for r in rows(linked)}
    assert (by["Mercado"]["descricao_banco"], by["Mercado"]["saldo_apos"]) == (
        "MERC LTDA •••",
        "90.50",
    )
    for plain in (by["Padaria"], by["Feira"]):
        assert not plain.get("descricao_banco") and not plain.get("saldo_apos")
        assert not plain.get("data_banco")  # the same day as `data`
    parts = [{"amount": "-4"}, {"amount": "-6"}]
    made = linked.finance.split_transaction(by["Mercado"]["id"], parts, who=USER)
    assert not any(part.get("saldo_apos") for part in made)


def test_bill_payments_and_charges_are_kept(linked, bank):
    bill = {
        "id": "f",
        "dueDate": "2027-03-07",
        "totalAmount": 100.0,
        "payments": [
            {
                "id": "id-do-pagamento",
                "amount": 512.5,
                "paymentDate": "2027-02-07",
                "paymentMode": "DEBIT_ACCOUNT",
                "valueType": "FULL_PAYMENT",
            }
        ],
        "financeCharges": [
            {"id": "id-encargo", "type": "IOF", "amount": 12.5},
            {"type": "OTHER", "amount": 0.0, "additionalInfo": "Conta 12345678"},
        ],
    }
    bank.bills[CARD] = [bill]
    pull(linked)
    stored = stored_bill(linked)
    assert json.loads(stored["pagamentos"]) == [
        {"data": "2027-02-07", "valor": "512.50", "modo": "DEBIT_ACCOUNT", "tipo": "FULL_PAYMENT"}
    ]
    assert json.loads(stored["encargos"]) == [
        {"tipo": "IOF", "valor": "12.50"},
        {"tipo": "OTHER", "valor": "0.00", "info": "Conta •••"},
    ]
    assert "id-do-pagamento" not in str(stored) and "12345678" not in str(stored)

    bill["payments"] = []  # knowing less doesn't erase what was known
    bill["financeCharges"] = [{"type": "IOF", "amount": None}]  # nor does a broken list
    pull(linked)
    again = stored_bill(linked)
    assert (again["pagamentos"], again["encargos"]) == (stored["pagamentos"], stored["encargos"])


def test_bill_facts_in_another_order_write_nothing(linked, bank, vault_dir):
    payments = [
        {"amount": 10.0, "paymentDate": "2027-02-07"},
        {"amount": 20.0, "paymentDate": "2027-02-06"},
    ]
    bank.bills[CARD] = [
        {"id": "f", "dueDate": "2027-03-07", "totalAmount": 30.0, "payments": payments}
    ]
    pull(linked)
    before = snapshot(vault_dir)
    payments.reverse()
    pull(linked)
    assert snapshot(vault_dir) == before


# ---- failures ----------------------------------------------------------------


def test_expired_consent_changes_nothing(linked, bank, vault_dir):
    bank.transactions[BANK] = many(5)
    pull(linked)
    before = snapshot(vault_dir)
    bank.item.update(status="LOGIN_ERROR", executionStatus="USER_AUTHORIZATION_EXPIRED")
    bank.transactions = {BANK: [], CARD: []}
    result = linked.finance_sync.run()
    assert "renove" in result["errors"][0]
    assert snapshot(vault_dir) == before
    assert any("renove" in p for p in linked.finance_sync.problems())


@pytest.mark.parametrize("item", [{"status": "UPDATING"}, {"executionStatus": "PARTIAL_SUCCESS"}])
def test_partial_or_running_update_changes_nothing(linked, bank, vault_dir, item):
    bank.item.update(item)
    bank.transactions[BANK] = many(3)
    before = snapshot(vault_dir)
    assert linked.finance_sync.run()["errors"]
    assert snapshot(vault_dir) == before


def test_failed_second_page_changes_nothing_in_that_account(linked, bank):
    bank.transactions[BANK] = many(5)
    bank.page_size, bank.fail_after_first_page = 2, True
    assert linked.finance_sync.run()["errors"]
    assert rows(linked) == []


@pytest.mark.parametrize("following", ["?accountId=x", "?after=", "?after=1"])
def test_broken_or_looping_cursor_is_not_a_complete_read(linked, bank, monkeypatch, following):
    real = bank.handle

    def broken(request):
        if request.url.path == "/v2/transactions":
            return httpx.Response(200, json={"results": many(2), "next": following})
        return real(request)

    monkeypatch.setattr(linked.finance_sync, "transport", httpx.MockTransport(broken))
    assert linked.finance_sync.run()["errors"]
    assert rows(linked) == []


def test_every_page_is_read(linked, bank):
    bank.transactions[BANK] = many(7)
    bank.page_size = 2
    assert pull(linked)["added"] == 7


@pytest.mark.parametrize(
    "bad",
    [
        {"amount": None},
        {"type": "OUTRO"},
        {"date": "ontem"},
        {"currencyCode": "USD"},
        {"id": "com espaço"},
        {"status": "TALVEZ"},
    ],
)
def test_one_bad_record_changes_nothing_in_that_account(linked, bank, bad):
    bank.transactions[BANK] = [*many(2), {**txn("ruim", -1.0, "2027-03-15"), **bad}]
    assert linked.finance_sync.run()["errors"]
    assert rows(linked) == []


def test_malformed_ledger_line_stops_sync_instead_of_duplicating(linked, bank, vault_dir):
    bank.transactions[BANK] = many(2)
    pull(linked)
    file = vault_dir / linked.finance.ledger_path(dt.date(2027, 3, 1))
    file.write_text(file.read_text() + "quebrada,linha\n")
    before = file.read_text()
    assert linked.finance_sync.run()["errors"]
    assert file.read_text() == before


def test_retry_after_a_half_finished_write_does_not_duplicate(linked, bank, monkeypatch):
    bank.transactions[BANK] = [txn("f", -1.0, "2027-02-10"), txn("m", -2.0, "2027-03-10")]
    real = linked.finance.edit_csv
    calls = []

    def failing(path, change, **kw):
        calls.append(path)
        if len(calls) == 2:
            raise FinanceError("caiu no meio")
        return real(path, change, **kw)

    monkeypatch.setattr(linked.finance, "edit_csv", failing)
    assert linked.finance_sync.run()["errors"]
    monkeypatch.setattr(linked.finance, "edit_csv", real)
    pull(linked)
    assert len(rows(linked)) == 2


def test_new_account_id_after_reauthorization_adopts_the_rows(linked, bank):
    bank.transactions[BANK] = [txn("a", -13.0, "2027-03-15", "Mercado Novo")]
    pull(linked)
    first = only(linked)["id"]
    bank.accounts[0]["id"] = "conta-nova"
    bank.transactions["conta-nova"] = [txn("z", -13.0, "2027-03-15", "Mercado Novo")]
    assert linked.finance_sync.run()["errors"]
    linked.finance_sync.map_account("conta-nova", who=USER, account="banco")
    pull(linked)
    assert only(linked)["id"] == first
    active = linked.db.query("SELECT id FROM finance_sources WHERE active = 1")
    assert {r["id"] for r in active} == {"conta-nova", CARD}


def test_rate_limit_and_expired_key_are_retried(linked, bank):
    bank.fail = {"/v2/transactions": [429], "/accounts": [401]}
    bank.transactions[BANK] = many(2)
    assert pull(linked)["added"] == 2


def test_client_refuses_writes_and_other_paths(bank):
    client = PluggyClient("i", "s", transport=bank.transport)
    for path in ("/items", "/transactions", "/accounts/x/balance", "/items/../webhooks"):
        with pytest.raises(PluggyError):
            client._get(path)
    for method, path in (("PATCH", "/items/x"), ("DELETE", "/items/x"), ("POST", "/items")):
        with pytest.raises(PluggyError):
            client._send(method, path)
    assert bank.seen == []


def test_logs_have_no_ids_amounts_or_descriptions(linked, bank, caplog):
    caplog.set_level(logging.DEBUG, logger="assistant")
    caplog.set_level(logging.INFO)
    bank.transactions[BANK] = [txn("segredo-id", -4321.09, "2027-03-15", "Descricao Secreta")]
    pull(linked)
    for secret in ("segredo-id", "4321", "Descricao Secreta", BANK, ITEM, "segredo-ficticio"):
        assert secret not in caplog.text


def test_scheduler_waits_six_hours(linked, bank):
    linked.finance_sync.run_if_due()
    bank.seen.clear()
    linked.finance_sync.run_if_due()
    assert bank.seen == []


def test_sync_keeps_the_owners_description(linked, bank):
    bank.transactions[BANK] = [txn("a", -10.0, "2027-03-18", "LOJA 1")]
    pull(linked)
    [row] = linked.finance.transactions(account="banco")["items"]
    linked.finance.update_transaction(row["id"], who=USER, display_description="Loja da esquina")
    bank.transactions[BANK] = [txn("a", -10.0, "2027-03-18", "LOJA 1 CENTRO")]
    bank.item["lastUpdatedAt"] = LATER
    pull(linked)
    [row] = linked.finance.transactions(account="banco")["items"]
    assert (row["titulo"], row["descricao"]) == ("Loja da esquina", "LOJA 1 CENTRO")
