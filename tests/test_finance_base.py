"""Card cycles, spaces by date and undoing a split. All data is invented."""

from __future__ import annotations

import datetime as dt
import re
import shutil
import sqlite3

import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError

from assistant import db as db_module
from assistant.app import Services, create_app
from assistant.checkin.workday import Holidays
from assistant.finance.ledger import Ledger
from assistant.finance.model import FinanceError, card_dates
from assistant.mcp_server.tools import VaultTools

from .fake_pluggy import BANK, CARD, ITEM, FakePluggy, txn
from .test_mcp_server import call

USER, AI = "usuario", "ia:Assistente"
VIA = "usuario via ia:Assistente"
ROOT = "2. Areas/Finanças Pessoais"
ACCOUNT, CREDIT = "conta-aurora", "cartao-aurora"
TODAY = dt.date(2027, 3, 20)
day = dt.date.fromisoformat


@pytest.fixture
def bank():
    return FakePluggy()


@pytest.fixture
def svc(settings, vault_dir, bank, monkeypatch):
    shutil.rmtree(vault_dir / ROOT, ignore_errors=True)
    configured = settings.model_copy(
        update={"pluggy_client_id": "i", "pluggy_client_secret": "s", "pluggy_item_ids": ITEM}
    )
    env = {
        "ASSISTANT_CONFIG__FINANCAS__ATIVO": "true",
        "ASSISTANT_CONFIG__FINANCAS__INICIO": '"2026-06-01"',
    }
    services = Services(configured, env, pluggy_transport=bank.transport)
    monkeypatch.setattr(services.finance, "today", lambda: TODAY)
    services.sync_once()
    f = services.finance
    f.save_account(who=USER, name="Conta Aurora", kind="corrente")
    f.save_account(who=USER, name="Cartão Aurora", kind="cartao", closing_day=28, due_day=5)
    f.save_category(who=USER, group="Comida", label="Feira")
    return services


@pytest.fixture
def fin(svc):
    return svc.finance


@pytest.fixture
def tools(svc):
    return VaultTools(svc)


@pytest.fixture
def web(svc):
    app = create_app(svc.settings, background_jobs=False, services=svc)
    with TestClient(app) as client:
        client.post("/login/dev")
        yield client


def add(fin, account=ACCOUNT, date="2027-03-10", amount="-100", who=USER, **kw):
    kw.setdefault("description", "Loja Inventada")
    return fin.create_transaction(who=who, account=account, date=date, amount=amount, **kw)


def note(vault_dir, name="Cartão Aurora"):
    return vault_dir / ROOT / "Contas" / f"{name}.md"


def set_keys(vault_dir, text, name="Cartão Aurora"):
    """Add frontmatter by hand, as in Obsidian."""
    path = note(vault_dir, name)
    head, body = path.read_text()[4:].split("---\n", 1)
    path.write_text(f"---\n{head}{text}---\n{body}", encoding="utf-8")


def ledgers(vault_dir):
    return {p: p.read_bytes() for p in (vault_dir / ROOT / "Dados").rglob("*.csv")}


def dates(fin, row):
    row = fin.transaction(row["id"])
    return row["fechamento"], row["data_caixa"]


def shared(fin, since="2027-03-15", account=ACCOUNT):
    return fin.save_account(who=USER, account_id=account, space="casal", space_from=since)


def split(fin, row, who=USER):
    parts = [{"amount": "-60", "category": "comida.feira"}, {"amount": "-40"}]
    return fin.split_transaction(row["id"], parts, who=who)


def as_seen(fin, parent_id):
    """The parent and its parts, each with the version that was shown."""
    found = [fin.transaction(parent_id), *fin.parts(parent_id)]
    return [{"id": r["id"], "version": r["versao"]} for r in found]


def link(svc, *sources):
    svc.finance_sync.discover()
    for source in sources:
        target = CREDIT if source == CARD else ACCOUNT
        svc.finance_sync.map_account(source, who=USER, account=target)


def pull(svc):
    result = svc.finance_sync.run()
    assert not result["errors"], result["errors"]
    return result


def bill(ident, due, closing=None):
    out = {"id": ident, "dueDate": due, "totalAmount": 50.0, "totalAmountCurrencyCode": "BRL"}
    return {**out, **({"billClosingDate": closing} if closing else {})}


def on_bill(ident, bill_id, date):
    return txn(ident, 50.0, date, creditCardMetadata={"billId": bill_id})


# ---- cycles: the pure rule -------------------------------------------------------


@pytest.mark.parametrize(
    "cycles,bought,closing",
    [
        ([("2027-03", 20, 2)], "2027-03-19", "2027-03-20"),  # earlier, in that month
        ([("2027-03", 20, 2)], "2027-03-20", "2027-04-20"),  # the closing day itself
        ([("2027-03", 20, 2)], "2027-03-21", "2027-04-20"),
        ([("2027-03", 20, 2)], "2027-02-27", "2027-02-28"),
        ([("2027-03", 20, 2)], "2027-02-28", "2027-03-20"),
        ([("2027-03", 20, 2)], "2027-03-01", "2027-03-20"),
        ([("2027-03", 31, 7)], "2027-03-29", "2027-03-31"),  # later, in that month
        ([("2027-03", 31, 7)], "2027-04-30", "2027-05-31"),
        ([("2027-01", 10, 20)], "2026-12-31", "2027-01-10"),  # across the year
        ([("2027-01", 10, 20)], "2026-12-27", "2026-12-28"),
        ([("2027-01", 10, 20)], "2026-12-28", "2027-01-10"),
        ([("2027-01", 10, 20), ("2027-03", 25, 3)], "2027-03-11", "2027-03-25"),
    ],
)
def test_the_cycle_is_chosen_by_the_closing_month(cycles, bought, closing):
    assert card_dates(day(bought), 28, 5, cycles)[0] == day(closing)


CHANGES = [(28, 1), (1, 28), (5, 31), (31, 5), (15, 14), (30, 29)]


@pytest.mark.parametrize("before,after", CHANGES)
@pytest.mark.parametrize("month", ["2027-01", "2027-02", "2027-03", "2028-02"])
def test_no_purchase_falls_between_two_bills_or_in_both(before, after, month):
    cycles = [(month, after, 10)]
    bought, bills = day(f"{month}-01") - dt.timedelta(days=75), []
    end = bought + dt.timedelta(days=170)
    while bought <= end:
        closing = card_dates(bought, before, 10, cycles)[0]
        assert closing > bought
        if not bills or closing != bills[-1]:
            if bills:  # the next bill starts on the day the last one closed
                assert bought == bills[-1] and closing > bills[-1]
            bills.append(closing)
        bought += dt.timedelta(days=1)
    months = [c.year * 12 + c.month for c in bills]
    assert months == list(range(months[0], months[0] + len(bills))), "one bill per month"


def test_without_days_a_date_is_unknown_not_invented():
    assert card_dates(day("2027-01-10"), None, None) == (None, None)
    assert card_dates(day("2027-01-10"), None, None, [("2027-03", 20, 2)]) == (None, None)
    cycles = [("2027-03", 20, 2)]
    assert card_dates(day("2027-03-10"), None, None, cycles)[0] == day("2027-03-20")
    assert card_dates(day("2027-01-10"), 20, None) == (day("2027-01-20"), None)
    assert card_dates(day("9999-12-31"), 20, 5) == (None, None)


@pytest.mark.parametrize(
    "due,expected",
    [
        ("2027-06-05", "2027-06-07"),  # a Saturday
        ("2026-12-25", "2026-12-28"),  # a holiday on a Friday
        ("2027-01-01", "2027-01-04"),  # across the year
        ("2026-11-27", "2026-11-27"),  # a personal day off doesn't close banks
        ("2027-03-05", "2027-03-05"),
    ],
)
def test_a_due_date_moves_to_the_next_business_day(svc, due, expected):
    assert svc.runtime.holidays.next_business_day(day(due)) == day(expected)


def test_a_personal_day_off_is_still_not_a_workday():
    holidays = Holidays.from_frontmatter({"pessoais_2027": ["2027-03-10"]})
    assert not holidays.is_workday(day("2027-03-10"))
    assert holidays.next_business_day(day("2027-03-10")) == day("2027-03-10")


# ---- cycles: rows ----------------------------------------------------------------


def test_weekend_and_vault_holiday_move_a_rows_due_date(svc, fin, vault_dir):
    row = add(fin, CREDIT, "2027-05-20")
    assert dates(fin, row) == ("2027-05-28", "2027-06-07")
    before = ledgers(vault_dir)
    text = "---\nferiados_2027:\n  - 2027-06-07\n---\n"
    (vault_dir / "_sistema/feriados.md").write_text(text, encoding="utf-8")
    svc.sync_once()
    assert dates(fin, row) == ("2027-05-28", "2027-06-08")
    assert ledgers(vault_dir) == before


def test_a_cycle_change_reaches_existing_manual_rows_without_writing_them(fin, vault_dir):
    early = add(fin, CREDIT, "2027-02-10")
    late = add(fin, CREDIT, "2027-03-22")
    assert dates(fin, late) == ("2027-03-28", "2027-04-05")
    before = ledgers(vault_dir)
    fin.save_account(who=USER, account_id=CREDIT, cycle_from="2027-03", closing_day=20, due_day=2)
    assert dates(fin, early) == ("2027-02-28", "2027-03-05")
    assert dates(fin, late) == ("2027-04-20", "2027-05-03")  # the 2nd is a Sunday
    assert fin.transactions(account=CREDIT)["items"][0]["data_caixa"] == "2027-05-03"
    assert ledgers(vault_dir) == before
    fin.save_account(who=USER, account_id=CREDIT, remove_cycle="2027-03")
    assert dates(fin, late) == ("2027-03-28", "2027-04-05")


def test_a_new_row_and_an_edited_date_use_the_cycle(fin, vault_dir):
    fin.save_account(who=USER, account_id=CREDIT, cycle_from="2027-03", closing_day=20, due_day=2)
    row = add(fin, CREDIT, "2027-03-21")
    path = vault_dir / fin.ledger_path(day("2027-03-21"))
    stored = Ledger.parse(path.read_text()).get(row["id"])
    assert (stored["fechamento"], stored["data_caixa"]) == ("2027-04-20", "2027-05-03")
    fin.update_transaction(row["id"], who=USER, date="2027-03-19")
    stored = Ledger.parse(path.read_text()).get(row["id"])
    assert (stored["fechamento"], stored["data_caixa"]) == ("2027-03-20", "2027-04-02")


def test_a_cycle_change_reaches_synced_rows_then_their_cells(svc, fin, bank):
    link(svc, CARD)
    bank.transactions[CARD] = [txn("c1", 50.0, "2027-03-18")]
    pull(svc)
    row = fin.transactions()["items"][0]
    assert row["fechamento"] == "2027-03-28"
    fin.save_account(who=USER, account_id=CREDIT, cycle_from="2027-03", closing_day=15, due_day=25)
    assert dates(fin, row) == ("2027-04-15", "2027-04-26")
    assert pull(svc)["changed"] == 1  # the next sync brings the stored cells along
    assert pull(svc)["changed"] == 0
    path = svc.finance.vault.read_text(fin.ledger_path(day("2027-03-18")))[0]
    assert Ledger.parse(path).get(row["id"])["fechamento"] == "2027-04-15"


def test_installments_follow_their_own_month(svc, fin, bank):
    link(svc, CARD)
    meta = {"totalInstallments": 3, "purchaseDate": "2027-01-18"}
    bank.transactions[CARD] = [
        txn(f"p{k}", 10.0, "2027-01-18", creditCardMetadata={**meta, "installmentNumber": k})
        for k in (1, 2, 3)
    ]
    pull(svc)
    fin.save_account(who=USER, account_id=CREDIT, cycle_from="2027-03", closing_day=15, due_day=25)
    found = {r["parcela"]: r["fechamento"] for r in fin.transactions()["items"]}
    assert found == {"1": "2027-01-28", "2": "2027-02-28", "3": "2027-04-15"}


def test_the_banks_bill_dates_always_win(svc, fin, bank):
    link(svc, CARD)
    bank.bills[CARD] = [bill("b1", "2027-03-07", "2027-02-26")]  # due on a Sunday
    bank.transactions[CARD] = [on_bill("c1", "b1", "2027-02-27")]
    pull(svc)
    row = fin.transactions()["items"][0]
    assert (row["fechamento"], row["data_caixa"]) == ("2027-02-26", "2027-03-07")
    fin.save_account(who=USER, account_id=CREDIT, cycle_from="2027-01", closing_day=15, due_day=25)
    assert dates(fin, row) == ("2027-02-26", "2027-03-07")
    assert pull(svc)["changed"] == 0


def test_the_banks_closing_day_places_the_rows_not_billed_yet(svc, fin, bank):
    link(svc, CARD)
    bank.bills[CARD] = [bill("b1", "2027-03-05", "2027-02-26")]
    pull(svc)
    on_time = add(fin, CREDIT, "2027-02-25")
    after = add(fin, CREDIT, "2027-02-26")  # the closing day
    assert dates(fin, on_time) == ("2027-02-26", "2027-03-05")
    assert dates(fin, after) == ("2027-03-28", "2027-04-05")


def test_a_bill_the_bank_stopped_listing_keeps_its_dates(svc, fin, bank):
    link(svc, CARD)
    bank.bills[CARD] = [bill("b1", "2027-03-09", "2027-02-25")]
    bank.transactions[CARD] = [on_bill("c1", "b1", "2027-02-20")]
    pull(svc)
    bank.bills[CARD] = []
    assert pull(svc)["changed"] == 0
    row = fin.transactions()["items"][0]
    assert (row["fechamento"], row["data_caixa"]) == ("2027-02-25", "2027-03-09")
    fin.save_account(who=USER, account_id=CREDIT, closing_day=10, due_day=15)
    assert dates(fin, row) == ("2027-02-25", "2027-03-09")


def test_a_bill_id_the_bank_never_described_follows_the_cycle(svc, fin, bank):
    link(svc, CARD)
    bank.transactions[CARD] = [on_bill("c1", "aberta", "2027-03-18")]
    pull(svc)
    row = fin.transactions()["items"][0]
    fin.save_account(who=USER, account_id=CREDIT, closing_day=15, due_day=25)
    assert dates(fin, row) == ("2027-04-15", "2027-04-26")


def test_a_part_keeps_its_rows_bill(svc, fin, bank):
    link(svc, CARD)
    bank.bills[CARD] = [bill("b1", "2027-03-09", "2027-02-25")]
    bank.transactions[CARD] = [txn("c1", 100.0, "2027-02-20", creditCardMetadata={"billId": "b1"})]
    pull(svc)
    parts = split(fin, fin.transactions()["items"][0])
    fin.save_account(who=USER, account_id=CREDIT, closing_day=10, due_day=15)
    for part in parts:
        assert dates(fin, part) == ("2027-02-25", "2027-03-09")


@pytest.mark.parametrize(
    "bad",
    [
        "ciclos: 12\n",
        "ciclos:\n  - {desde: 2027-03}\n",
        "ciclos:\n  - {desde: 2027-13, fechamento: 5, vencimento: 9}\n",
        "ciclos:\n  - {desde: 2027-03, fechamento: 32, vencimento: 9}\n",
        "ciclos:\n  - {desde: 2027-03, fechamento: '5', vencimento: 9}\n",
        "ciclos:\n  - {desde: 2027-03, fechamento: true, vencimento: 9}\n",
        "ciclos:\n  - {desde: 2027-03, fechamento: 5, vencimento: 9}\n"
        "  - {desde: 2027-03-15, fechamento: 6, vencimento: 9}\n",
    ],
)
def test_invalid_cycles_are_reported_and_never_used(svc, fin, vault_dir, bad):
    row = add(fin, CREDIT, "2027-03-10")
    set_keys(vault_dir, bad)
    svc.sync_once()
    assert "ciclos" in fin.account(CREDIT)["history_error"]
    assert svc.db.query("SELECT 1 FROM problems WHERE message LIKE '%ciclos%'")
    assert dates(fin, row) == ("2027-03-28", "2027-04-05")  # what was known
    fresh = add(fin, CREDIT, "2027-03-11")
    assert dates(fin, fresh) == ("", "")


def test_hand_written_cycles_work_in_either_style(svc, fin, vault_dir):
    row = add(fin, CREDIT, "2027-04-18")
    set_keys(
        vault_dir,
        "ciclos: # histórico\n"
        "  - desde: 2027-03-10\n    fechamento: 20\n    vencimento: 28\n"
        "  - {desde: 2027-05, fechamento: 8, vencimento: 15, obs: banco mudou}\n",
    )
    svc.sync_once()
    assert fin.account(CREDIT)["history_error"] is None
    assert dates(fin, row) == ("2027-04-20", "2027-04-28")


def test_saving_a_cycle_keeps_unknown_keys_and_comments(svc, fin, vault_dir):
    set_keys(
        vault_dir,
        "meu_campo: fica\n"
        "ciclos:\n"
        "  # o banco avisou\n"
        "  - {desde: 2027-03, fechamento: 20, vencimento: 28, obs: fica}\n"
        "ultimo: fica\n",
    )
    svc.sync_once()
    fin.save_account(who=USER, account_id=CREDIT, cycle_from="2027-07", closing_day=8, due_day=15)
    fin.save_account(who=USER, account_id=CREDIT, cycle_from="2027-03", closing_day=21, due_day=28)
    text = note(vault_dir).read_text()
    for kept in ("meu_campo: fica", "  # o banco avisou", '"fica"', "ultimo: fica"):
        assert kept in text
    assert fin.account(CREDIT)["cycles"] == [("2027-03", 21, 28), ("2027-07", 8, 15)]
    assert fin.account(CREDIT)["closing_day"] == 28  # the days before the first cycle


def test_saving_a_block_style_cycle_is_refused_not_rewritten(svc, fin, vault_dir):
    set_keys(vault_dir, "ciclos:\n  - desde: 2027-03\n    fechamento: 20\n    vencimento: 28\n")
    svc.sync_once()
    before = note(vault_dir).read_bytes()
    with pytest.raises(FinanceError, match="Obsidian"):
        fin.save_account(who=USER, account_id=CREDIT, remove_cycle="2027-03")
    assert note(vault_dir).read_bytes() == before


@pytest.mark.parametrize(
    "fields",
    [
        {"account_id": ACCOUNT, "cycle_from": "2027-03", "closing_day": 2, "due_day": 9},
        {"account_id": CREDIT, "cycle_from": "2027-03", "closing_day": 2},
        {"account_id": CREDIT, "cycle_from": "março", "closing_day": 2, "due_day": 9},
        {"account_id": CREDIT, "space_from": "2027-03-01"},
        {"account_id": CREDIT, "space": "casal", "space_from": "01/03/2027"},
        {"account_id": CREDIT, "space": "Casal!", "space_from": "2027-03-01"},
        {"account_id": CREDIT, "remove_cycle": "2027-03"},
        {"account_id": CREDIT, "remove_space": "2027-03-01"},
        {"name": "Nova", "kind": "cartao", "space": "casal", "space_from": "2027-03-01"},
    ],
)
def test_bad_history_changes_are_refused(fin, fields):
    with pytest.raises(FinanceError):
        fin.save_account(who=USER, **fields)


def test_a_stale_account_form_cannot_undo_a_newer_change(fin):
    seen = fin.account(CREDIT)["version"]
    fin.save_account(who=USER, account_id=CREDIT, closing_day=20, version=seen)
    with pytest.raises(FinanceError, match="mudou"):
        fin.save_account(who=USER, account_id=CREDIT, due_day=9, version=seen)
    assert fin.save_account(who=USER, account_id=CREDIT, name="Aurora", version=seen)


# ---- spaces --------------------------------------------------------------------


def test_one_space_changes_nothing(fin):
    add(fin)
    add(fin, CREDIT)
    assert fin.spaces() == ["pessoal"]
    assert fin.transactions()["total"] == 2
    assert fin.totals("2027-03")["cents"]["sem_categoria_saidas"] == -20000


def test_space_starts_on_its_date_and_is_derived(fin, vault_dir):
    before = add(fin, date="2027-03-14", amount="-1")
    start = add(fin, date="2027-03-15", amount="-20")
    later = add(fin, date="2027-03-31", amount="-300")
    stored = ledgers(vault_dir)
    shared(fin)
    assert ledgers(vault_dir) == stored
    assert [fin.transaction(r["id"])["espaco"] for r in (before, start, later)] == [
        "pessoal",
        "casal",
        "casal",
    ]
    fin.save_account(who=USER, account_id=ACCOUNT, remove_space="2027-03-15")
    assert fin.transaction(later["id"])["espaco"] == "pessoal"


def test_no_total_list_or_search_adds_two_spaces(fin, tools):
    add(fin, date="2027-03-14", amount="-1", description="Mercado antes")
    add(fin, date="2027-03-15", amount="-20", description="Mercado depois")
    add(fin, CREDIT, date="2027-03-16", amount="-300", description="Mercado cartão")
    shared(fin)
    assert fin.spaces() == ["pessoal", "casal"]
    for space, cents, n in ((None, -30100, 2), ("pessoal", -30100, 2), ("casal", -2000, 1)):
        totals = fin.totals("2027-03", space=space)
        assert (totals["cents"]["sem_categoria_saidas"], totals["count"]) == (cents, n)
        assert totals["space"] == (space or "pessoal")
        for text in (None, "mercado"):
            page = fin.transactions(month="2027-03", space=space, text=text)
            assert (page["soma"], page["total"], len(page["items"])) == (cents, n, n)
        listed = tools.list_transactions(month="2027-03", space=space)
        assert (listed["sum"], listed["total"]) == (f"{cents / 100:.2f}", n)
        assert listed["month_totals"]["count"] == n
        assert {r["space"] for r in listed["items"]} == {space or "pessoal"}
    assert fin.totals("2027-03", account=ACCOUNT)["count"] == 1
    assert fin.totals("2027-03", account_kind="credito", space="casal")["count"] == 0
    with pytest.raises(FinanceError, match="espaço"):
        fin.totals("2027-03", space="familia")
    with pytest.raises(FinanceError, match="espaço"):
        fin.transactions(space="familia")


def test_paging_counts_only_the_space(fin):
    for n in range(7):
        add(fin, date=f"2027-03-{12 + n}")
    shared(fin)
    seen = []
    for offset in (0, 2):
        page = fin.transactions(space="casal", limit=2, offset=offset)
        assert page["total"] == 4
        seen += [r["id"] for r in page["items"]]
    assert len(set(seen)) == 4


def test_without_a_personal_space_the_first_one_is_the_default(fin):
    fin.save_account(who=USER, account_id=ACCOUNT, space="casa")
    fin.save_account(who=USER, account_id=CREDIT, space="viagem")
    add(fin)
    add(fin, CREDIT)
    assert fin.spaces() == ["casa", "viagem"]
    assert fin.totals("2027-03")["count"] == 1


def test_a_row_override_wins_and_can_be_undone(fin):
    shared(fin, "2027-01-01")
    row = add(fin, CREDIT)
    changed = fin.set_space(row["id"], "casal", who=USER, version=row["versao"])
    assert (changed["espaco"], changed["espaco_editado_por"]) == ("casal", USER)
    assert fin.totals("2027-03", space="casal")["count"] == 1
    assert fin.totals("2027-03")["count"] == 0
    with pytest.raises(FinanceError, match="mudou"):
        fin.set_space(row["id"], "", who=USER, version=row["versao"])
    back = fin.set_space(row["id"], "", who=USER, version=changed["versao"])
    assert (back["espaco"], back["espaco_editado"]) == ("pessoal", "")


def test_parts_inherit_the_space_and_may_differ(fin):
    shared(fin, "2027-03-01")
    parts = split(fin, add(fin))
    assert {fin.transaction(p["id"])["espaco"] for p in parts} == {"casal"}
    fin.set_space(parts[1]["id"], "pessoal", who=USER, version=parts[1]["versao"])
    assert fin.totals("2027-03")["cents"]["sem_categoria_saidas"] == -4000
    assert fin.totals("2027-03", space="casal")["cents"]["despesa"] == -6000


def test_a_space_that_does_not_exist_is_refused(fin):
    row = add(fin)
    for space in ("familia", "<b>", "pessoal casal"):
        with pytest.raises(FinanceError, match="espaço"):
            fin.set_space(row["id"], space, who=USER, version=row["versao"])


def test_a_rows_old_space_cell_is_not_an_override(svc, fin, vault_dir):
    row = add(fin)
    path = fin.ledger_path(day("2027-03-10"))
    fin.edit_csv(
        path, lambda led: led.update(row["id"], {"espaco": "pessoal"}), who=USER, action="t"
    )
    shared(fin, "2027-01-01")
    assert fin.transaction(row["id"])["espaco"] == "casal"


def test_a_row_of_a_missing_account_is_still_in_one_space(svc, fin, vault_dir):
    row = add(fin)
    path = fin.ledger_path(day("2027-03-10"))
    fin.edit_csv(
        path, lambda led: led.update(row["id"], {"espaco": "antigo"}), who=USER, action="t"
    )
    note(vault_dir, "Conta Aurora").rename(vault_dir / "fora.md")
    svc.sync_once()
    assert fin.spaces() == ["pessoal", "antigo"]
    assert fin.transactions(space="antigo")["total"] == 1


@pytest.mark.parametrize(
    "bad",
    [
        "espacos: casal\n",
        "espacos:\n  - {espaco: casal}\n",
        "espacos:\n  - {espaco: Casal Nosso, desde: 2027-01-01}\n",
        'espacos:\n  - {espaco: casal, desde: "2027-02-30"}\n',
        "espacos:\n  - {espaco: casal, desde: 2027-01-01}\n"
        "  - {espaco: familia, desde: 2027-01-01}\n",
    ],
)
def test_invalid_spaces_are_reported_on_screen(svc, fin, web, vault_dir, bad):
    row = add(fin)
    set_keys(vault_dir, bad, "Conta Aurora")
    svc.sync_once()
    assert fin.transaction(row["id"])["espaco"] == "pessoal"
    assert "espacos" in fin.account(ACCOUNT)["history_error"]
    for url in ("/financas?mes=2027-03", "/financas/contas", "/atencao"):
        assert "espacos" in web.get(url).text


def test_an_invalid_override_is_reported_and_ignored(svc, fin):
    row = add(fin)
    path = fin.ledger_path(day("2027-03-10"))
    fin.edit_csv(
        path,
        lambda led: led.update(row["id"], {"espaco_editado": "<script>"}),
        who=USER,
        action="t",
    )
    assert fin.transaction(row["id"])["espaco"] == "pessoal"
    assert svc.db.query("SELECT 1 FROM problems WHERE message LIKE '%espaco_editado%'")


def test_sync_never_writes_a_space(svc, fin, bank):
    link(svc, BANK)
    bank.transactions[BANK] = [txn("a", -10.0, "2027-03-18")]
    pull(svc)
    shared(fin, "2027-01-01")
    row = fin.transactions(space="casal")["items"][0]
    fin.set_space(row["id"], "pessoal", who=USER, version=row["versao"])
    bank.transactions[BANK] = [txn("a", -11.0, "2027-03-18")]
    pull(svc)
    row = fin.transaction(row["id"])
    assert (row["valor"], row["espaco"], row["espaco_editado"]) == ("-11.00", "pessoal", "pessoal")


def test_the_preview_total_is_one_space(svc, fin):
    add(fin, category="comida.feira", date="2027-03-10", amount="-1")
    add(fin, category="comida.feira", date="2027-03-18", amount="-20")
    shared(fin)
    assert svc.finance_review.preview()["totals"]["cents"]["despesa"] == -100


def test_two_reindexes_derive_the_same(svc, fin):
    fin.save_account(who=USER, account_id=CREDIT, cycle_from="2027-03", closing_day=9, due_day=16)
    shared(fin)
    row = add(fin, CREDIT)
    fin.set_space(row["id"], "casal", who=USER, version=row["versao"])
    part = split(fin, add(fin, date="2027-03-18"))[0]
    expected = [fin.transaction(i) for i in (row["id"], part["id"])], fin.account(CREDIT)
    for _ in range(2):
        svc.indexer.reindex_all()
        assert (
            [fin.transaction(i) for i in (row["id"], part["id"])],
            fin.account(CREDIT),
        ) == expected


# ---- undo a split --------------------------------------------------------------


def test_undo_split_brings_the_row_back_and_keeps_the_parts_in_the_file(fin, vault_dir):
    row = add(fin, category="comida.feira")
    parts = split(fin, row)
    back = fin.undo_split(row["id"], as_seen(fin, row["id"]), who=USER)
    assert (back["id"], back["estado"], back["categoria"]) == (
        row["id"],
        "confirmada",
        "comida.feira",
    )
    page = fin.transactions()
    assert (page["total"], page["soma"]) == (1, -10000)
    assert fin.totals("2027-03")["cents"]["despesa"] == -10000
    assert not fin.has_parts(row["id"]) and fin.parts(row["id"]) == []
    ledger = Ledger.parse((vault_dir / fin.ledger_path(day("2027-03-10"))).read_text())
    for part in parts:
        kept = ledger.get(part["id"])
        assert (kept["status_banco"], kept["desfeita_por"]) == ("removido", USER)


def test_after_undo_the_row_edits_and_splits_again(svc, fin):
    row = add(fin)
    split(fin, row)
    stale = as_seen(fin, row["id"])
    fin.undo_split(row["id"], stale, who=USER)
    svc.indexer.reindex_all()
    with pytest.raises(FinanceError, match="dividido"):
        fin.undo_split(row["id"], stale, who=USER)
    split(fin, row)
    with pytest.raises(FinanceError):
        fin.undo_split(row["id"], stale, who=USER)  # the parts of the first split
    fin.undo_split(row["id"], as_seen(fin, row["id"]), who=USER)
    assert fin.update_transaction(row["id"], who=USER, amount="-90")["centavos"] == -9000


def test_undo_is_all_or_nothing(fin, vault_dir):
    row = add(fin)
    parts = split(fin, row)
    seen = as_seen(fin, row["id"])
    before = ledgers(vault_dir)
    for items in (seen[:2], seen[1:], [*seen, seen[1]], [*seen, {"id": "x", "version": "y"}], []):
        with pytest.raises(FinanceError):
            fin.undo_split(row["id"], items, who=USER)
    with pytest.raises(FinanceError):
        fin.undo_split(row["id"], [{"id": i["id"], "version": ""} for i in seen], who=USER)
    assert ledgers(vault_dir) == before
    fin.update_transaction(parts[1]["id"], who=USER, note="mudou")
    with pytest.raises(FinanceError, match="mudou"):
        fin.undo_split(row["id"], seen, who=USER)
    assert fin.transactions()["total"] == 2


def test_only_the_owner_or_his_words_undo_a_split(fin):
    row = add(fin)
    split(fin, row)
    seen = as_seen(fin, row["id"])
    for who, words in ((AI, "pode"), ("regra", "pode"), (VIA, None), (VIA, " ")):
        with pytest.raises(FinanceError, match="dono"):
            fin.undo_split(row["id"], seen, who=who, approval=words)
    fin.undo_split(row["id"], seen, who=VIA, approval="pode desfazer")


def test_undo_settles_the_split_warning(svc, fin, bank):
    link(svc, BANK)
    bank.transactions[BANK] = [txn("a", -100.0, "2027-03-18")]
    pull(svc)
    parent = fin.transactions()["items"][0]
    fin.update_transaction(parent["id"], who=USER, category="comida.feira")
    split(fin, parent)
    bank.transactions[BANK] = [txn("a", -90.0, "2027-03-18")]
    pull(svc)
    assert fin.transaction(parent["id"])["alerta"] == "valor_alterado_dividido"
    back = fin.undo_split(parent["id"], as_seen(fin, parent["id"]), who=USER)
    assert (back["centavos"], back["alerta"]) == (-9000, "valor_alterado")


def test_a_change_after_undo_is_not_a_split_warning(svc, fin, bank):
    link(svc, BANK)
    bank.transactions[BANK] = [txn("a", -100.0, "2027-03-18")]
    pull(svc)
    parent = fin.transactions()["items"][0]
    split(fin, parent)
    fin.undo_split(parent["id"], as_seen(fin, parent["id"]), who=USER)
    bank.transactions[BANK] = [txn("a", -90.0, "2027-03-18")]
    pull(svc)
    assert not fin.transaction(parent["id"])["alerta"]
    assert svc.finance_review.flags() == []


# ---- MCP -----------------------------------------------------------------------


def test_an_ai_changes_account_history_only_with_approval_and_version(fin, tools, vault_dir):
    account = next(a for a in tools.list_accounts()["accounts"] if a["id"] == CREDIT)
    before = note(vault_dir).read_bytes()
    changes = (
        {"cycle_from": "2027-03", "closing_day": 20, "due_day": 2},
        {"space": "casal", "space_from": "2027-03-01"},
        {"space": "casal"},
        {"closing_day": 10},
        {"kind": "corrente"},
    )
    for change in changes:
        for extra in ({}, {"version": account["version"]}, {"approval": "pode mudar"}):
            with pytest.raises(ToolError):
                tools.save_account(actor="Assistente", account_id=CREDIT, **change, **extra)
        with pytest.raises(ToolError, match="mudou"):
            tools.save_account(
                actor="Assistente", account_id=CREDIT, **change, version="x", approval="pode mudar"
            )
    assert note(vault_dir).read_bytes() == before
    saved = tools.save_account(
        actor="Assistente",
        account_id=CREDIT,
        cycle_from="2027-03",
        closing_day=20,
        due_day=2,
        version=account["version"],
        approval="pode mudar o ciclo",
    )
    assert saved["cycles"] == [{"from": "2027-03", "closing_day": 20, "due_day": 2}]
    text = note(vault_dir).read_text()
    assert VIA in text and "pode mudar o ciclo" in text
    audit = fin.db.query("SELECT actor FROM audit_log WHERE action = 'finance_account'")
    assert audit[-1]["actor"] == VIA
    fin.save_account(who=USER, account_id=CREDIT, remove_cycle="2027-03")
    assert "pode mudar o ciclo" not in note(vault_dir).read_text()  # no longer who decided


def test_an_ai_still_renames_without_approval(tools):
    saved = tools.save_account(actor="Assistente", account_id=CREDIT, initials="CA", closing_day=28)
    assert saved["initials"] == "CA"


def test_an_ai_sets_a_rows_space_only_with_approval(fin, tools):
    shared(fin, "2027-01-01")
    row = add(fin, CREDIT)
    version = row["versao"]
    with pytest.raises(ToolError):
        tools.set_transaction_space(row["id"], version, "casal", "", actor="Assistente")
    with pytest.raises(ToolError):
        tools.set_transaction_space(row["id"], "", "casal", "é do casal", actor="Assistente")
    out = tools.set_transaction_space(row["id"], version, "casal", "é do casal", actor="Assistente")
    stored = fin.transaction(row["id"])
    assert out["space"] == "casal" and out["space_set_for_row"]
    assert (stored["espaco_editado_por"], stored["espaco_aprovacao"]) == (VIA, "é do casal")


def test_an_ai_undoes_a_split_with_what_it_listed(fin, tools, vault_dir):
    row = add(fin)
    split(fin, row)
    listed = tools.list_transactions(month="2027-03")["items"]
    items = [{"id": r["id"], "version": r["version"]} for r in listed]
    items.append({"id": listed[0]["part_of"], "version": listed[0]["part_of_version"]})
    with pytest.raises(ToolError):
        tools.undo_split(row["id"], items, "", actor="Assistente")
    back = tools.undo_split(row["id"], items, "pode desfazer", actor="Assistente")
    assert (back["id"], back["amount"]) == (row["id"], "-100.00")
    text = (vault_dir / fin.ledger_path(day("2027-03-10"))).read_text()
    assert VIA in text and "pode desfazer" in text


def test_the_guide_and_lists_name_the_spaces(fin, tools):
    shared(fin)
    add(fin)
    guide = tools.finance_guide()
    assert guide["spaces"] == ["pessoal", "casal"]
    account = next(a for a in tools.list_accounts()["accounts"] if a["id"] == ACCOUNT)
    assert account["space_changes"] == [{"from": "2027-03-15", "space": "casal"}]
    listed = tools.list_transactions()
    assert (listed["space"], listed["spaces"]) == ("pessoal", ["pessoal", "casal"])


def test_the_new_tools_over_mcp(web, svc, fin):
    shared(fin, "2027-01-01")
    row = add(fin)
    split(fin, row)
    token = web.app.state.mcp.oauth.create_manual("Assistente", svc.owner())
    items = as_seen(fin, row["id"])
    out = call(web, token, "undo_split", transaction=row["id"], items=items, approval="desfaz")
    back = out["structuredContent"]
    out = call(
        web,
        token,
        "set_transaction_space",
        transaction=row["id"],
        version=back["version"],
        space="pessoal",
        approval="é só meu",
    )
    assert out["structuredContent"]["space"] == "pessoal"
    listed = call(web, token, "list_transactions", month="2027-03", space="pessoal")
    assert listed["structuredContent"]["total"] == 1


# ---- screens -------------------------------------------------------------------


def hidden(html, name):
    return re.search(rf'name="{name}" value="([^"]*)"', html).group(1)


def test_contas_adds_and_removes_a_cycle_and_a_space(web, fin):
    base = {"conta": CREDIT, "versao": fin.account(CREDIT)["version"]}
    data = {**base, "acao": "ciclo", "desde": "2027-03", "fechamento": "20", "vencimento": "2"}
    page = web.post("/financas/contas", data=data)
    assert page.status_code == 200 and "Ciclo salvo" in page.text and "mar 2027" in page.text
    assert fin.account(CREDIT)["cycles"] == [("2027-03", 20, 2)]
    stale = web.post("/financas/contas", data={**data, "fechamento": "9"})
    assert stale.status_code == 422 and "mudou" in stale.text
    base["versao"] = fin.account(CREDIT)["version"]
    web.post("/financas/contas", data={**base, "acao": "tirar_ciclo", "desde": "2027-03"})
    assert fin.account(CREDIT)["cycles"] == []
    base["versao"] = fin.account(CREDIT)["version"]
    data = {**base, "acao": "espaco_desde", "espaco": "casal", "desde": "2027-03-15"}
    assert "Espaço salvo" in web.post("/financas/contas", data=data).text
    assert fin.spaces() == ["pessoal", "casal"]
    base["versao"] = fin.account(CREDIT)["version"]
    web.post("/financas/contas", data={**base, "acao": "tirar_espaco", "desde": "2027-03-15"})
    assert fin.spaces() == ["pessoal"]


def test_editing_an_account_keeps_its_history(web, fin):
    fin.save_account(who=USER, account_id=CREDIT, cycle_from="2027-03", closing_day=20, due_day=2)
    shared(fin, account=CREDIT)
    data = {
        "conta": CREDIT,
        "versao": fin.account(CREDIT)["version"],
        "nome": "Aurora",
        "tipo": "cartao",
        "espaco": "pessoal",
        "fechamento": "28",
        "vencimento": "5",
        "ativa": "sim",
    }
    assert web.post("/financas/contas", data=data).status_code == 200
    saved = fin.account(CREDIT)
    assert (saved["name"], saved["cycles"]) == ("Aurora", [("2027-03", 20, 2)])
    assert saved["spaces"] == [("2027-03-15", "casal")]


def test_extrato_shows_one_space_and_links_the_other(web, fin):
    add(fin, date="2027-03-10", description="Antes do começo")
    add(fin, date="2027-03-18", description="Depois do começo")
    assert "espaco=" not in web.get("/financas?mes=2027-03").text
    shared(fin)
    page = web.get("/financas?mes=2027-03").text
    assert "Antes do começo" in page and "Depois do começo" not in page
    assert "espaco=casal" in page
    page = web.get("/financas?mes=2027-03&espaco=casal").text
    assert "Depois do começo" in page and "Antes do começo" not in page
    assert "mes=2027-04&amp;espaco=casal" in page and 'name="espaco" value="casal"' in page
    assert web.get("/financas?mes=2027-03&espaco=%3Cb%3E").status_code == 400
    assert "pessoal" in web.get("/financas/resumo").text.lower()


def test_a_new_row_of_another_space_opens_where_it_is(web, fin):
    shared(fin, "2027-01-01")
    data = {"valor": "10", "descricao": "Feira", "data": "2027-03-10", "conta": ACCOUNT}
    made = web.post("/financas/nova", data=data, follow_redirects=False)
    assert "espaco=casal" in made.headers["location"]


def test_detail_sets_the_space(web, fin):
    shared(fin, "2027-01-01")
    row = add(fin, CREDIT)
    url = f"/financas/l/{row['id']}"
    data = {"acao": "espaco", "versao": row["versao"], "espaco": "casal"}
    assert "Espaço salvo" in web.post(url, data=data).text
    assert fin.transaction(row["id"])["espaco"] == "casal"


def test_detail_undoes_a_split(web, fin):
    row = add(fin)
    part = split(fin, row)[0]
    url = f"/financas/l/{row['id']}"
    assert url in web.get(f"/financas/l/{part['id']}").text
    page = web.get(url).text
    assert "Desfazer divisão" in page
    data = {
        "acao": "juntar",
        "versao": hidden(page, "versao"),
        "item": re.findall(r'name="item" value="([^"]+)"', page),
    }
    assert "Divisão desfeita" in web.post(url, data=data).text
    assert fin.transactions()["total"] == 1
    assert "Dividir</summary>" in web.get(url).text


def test_unknown_due_date_is_said(web, fin):
    fin.save_account(who=USER, name="Cartão Lume", kind="cartao")
    row = add(fin, "cartao-lume")
    assert "vencimento desconhecido" in web.get(f"/financas/l/{row['id']}").text


# ---- upgrade -------------------------------------------------------------------

OLD_HEADER = (
    "id,conta,origem,data,competencia,fechamento,data_caixa,valor,moeda,descricao,"
    "status_banco,estado,espaco,parte_de\n"
)


def test_upgrade_from_migration_008_needs_no_edit(settings, vault_dir, tmp_path, monkeypatch):
    """The index and files of main: no `ciclos`, no `espacos`, no new column."""
    root = vault_dir / ROOT
    shutil.rmtree(root, ignore_errors=True)
    (root / "Contas").mkdir(parents=True)
    (root / "Contas/Cartão.md").write_text(
        "---\ntipo: conta\nid: cartao\nnome: Cartão\ntipo_conta: cartao\nespaco: pessoal\n"
        "fechamento: 28\nvencimento: 5\n---\n",
        encoding="utf-8",
    )
    (root / "Dados/Lançamentos/2027").mkdir(parents=True)
    (root / "Dados/Lançamentos/2027/2027-05.csv").write_text(
        OLD_HEADER
        + "antigo000001,cartao,manual,2027-05-20,2027-05,2027-05-28,2027-06-05,-10.00,BRL,Loja,"
        "efetivado,pendente,pessoal,\n",
        encoding="utf-8",
    )
    env = {"ASSISTANT_CONFIG__FINANCAS__ATIVO": "true"}
    built = Services(settings, env)
    built.sync_once()
    built.db.close()

    old = tmp_path / "old-migrations"
    old.mkdir()
    for script in db_module.MIGRATIONS_DIR.glob("00[1-8]_*.sql"):
        shutil.copy(script, old)
    upgraded = settings.model_copy(update={"data_dir": tmp_path / "old-data"})
    with monkeypatch.context() as patched:
        patched.setattr(db_module, "MIGRATIONS_DIR", old)
        main = db_module.Database(upgraded.db_path)
        assert len(main.migrate()) == 8
        main.close()
    copy = sqlite3.connect(upgraded.db_path)
    copy.execute("ATTACH ? AS built", (str(settings.db_path),))
    for table in ("files", "finance_accounts", "finance_transactions"):
        names = ", ".join(r[1] for r in copy.execute(f"PRAGMA table_info({table})"))
        copy.execute(f"INSERT INTO main.{table} ({names}) SELECT {names} FROM built.{table}")
    copy.commit()
    copy.close()

    files = {p: p.read_bytes() for p in root.rglob("*") if p.is_file()}
    svc = Services(upgraded, env)
    applied = sorted(r["name"] for r in svc.db.query("SELECT name FROM schema_migrations"))
    assert applied == sorted(script.name for script in db_module.MIGRATIONS_DIR.glob("*.sql"))
    assert any(name.startswith("009_") for name in applied)
    f = svc.finance
    for step in (lambda: None, svc.sync_once, svc.indexer.reindex_all):
        step()  # right after the migration, after the first sync, after a reindex
        row = f.transaction("antigo000001")
        assert (row["fechamento"], row["data_caixa"]) == ("2027-05-28", "2027-06-07")
        assert (row["espaco"], f.spaces()) == ("pessoal", ["pessoal"])
        assert f.totals("2027-05")["cents"]["sem_categoria_saidas"] == -1000
        assert f.account("cartao")["cycles"] == []
    assert {p: p.read_bytes() for p in root.rglob("*") if p.is_file()} == files
    f.save_account(who=USER, account_id="cartao", cycle_from="2027-05", closing_day=15, due_day=25)
    assert f.transaction("antigo000001")["fechamento"] == "2027-06-15"
    # The old header takes the new columns when a row first needs them.
    f.save_account(who=USER, account_id="cartao", space="casal", space_from="2027-06-01")
    moved = f.set_space("antigo000001", "casal", who=USER)
    assert moved["espaco"] == "casal" and f.totals("2027-05", space="casal")["count"] == 1
    f.split_transaction("antigo000001", [{"amount": "-4"}, {"amount": "-6"}], who=USER)
    f.undo_split("antigo000001", as_seen(f, "antigo000001"), who=USER)
    assert f.transactions(space="casal")["soma"] == -1000


def test_without_its_note_a_row_keeps_the_space_it_was_created_in(svc, fin, bank, vault_dir):
    shared(fin, "2027-01-01")
    link(svc, BANK)
    bank.transactions[BANK] = [txn("a", -10.0, "2027-03-18")]
    pull(svc)
    add(fin)
    note(vault_dir, "Conta Aurora").rename(vault_dir / "fora.md")
    svc.sync_once()
    assert fin.transactions(space="casal")["total"] == 2


def test_a_hand_typed_closing_cell_does_not_break_the_page(web, fin):
    fin.save_account(who=USER, name="Cartão Lume", kind="cartao")
    row = add(fin, "cartao-lume")
    path = fin.ledger_path(day("2027-03-10"))
    cells = {"fechamento": "28/03/2027"}
    fin.edit_csv(path, lambda led: led.update(row["id"], cells), who=USER, action="t")
    assert web.get(f"/financas/l/{row['id']}").status_code == 200
    assert fin.transaction(row["id"])["fechamento"] == ""


def test_words_that_are_no_approval_are_never_logged_as_one(fin, tools):
    for fields in (
        {"name": "Outro nome", "account_id": CREDIT},
        {"name": "Nova", "kind": "dinheiro"},
    ):
        with pytest.raises(ToolError, match="dono"):
            tools.save_account(actor="Assistente", approval="x", **fields)
    assert not fin.db.query("SELECT 1 FROM audit_log WHERE actor = ?", (VIA,))


def test_contas_takes_a_space_typed_with_a_capital(web, fin):
    version = fin.account(ACCOUNT)["version"]
    data = {"conta": ACCOUNT, "versao": version, "acao": "espaco_desde"}
    web.post("/financas/contas", data={**data, "espaco": "Casal", "desde": "2027-03-15"})
    assert fin.spaces() == ["pessoal", "casal"]
