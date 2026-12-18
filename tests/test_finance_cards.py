"""Card bills and contributions between spaces. All data is invented."""

# ruff: noqa: F811  (pytest fixtures shared with the link tests)

from __future__ import annotations

import datetime as dt

import pytest

from assistant.finance import cards
from assistant.finance.model import FinanceError

from .test_finance_links import (  # noqa: F401  (fixtures)
    AI,
    AURORA,
    CARD,
    LUME,
    OUT,
    PAYMENT,
    TODAY,
    USER,
    VIA,
    WORDS,
    add,
    bank,
    bill,
    cells,
    fin,
    link,
    now,
    svc,
    tools,
    web,
)

CONTRIBUTION = "casal.minha-contribuicao"


def two_bills(fin, total="330.00"):
    """February's bill, then March's: 300 bought, 40 refunded, 1000 of February paid."""
    bill(fin, "fatura00001", "1000.00", "2027-02-05", "2027-01-25")
    bill(fin, "fatura00002", total, "2027-03-05", "2027-02-25")
    bought = add(fin, CARD, "2027-02-10", "-300", fatura="externo-fatura00002")
    add(fin, CARD, "2027-02-12", "40", fatura="externo-fatura00002")
    add(fin, CARD, "2027-02-04", "930", tipo_banco="PAGAMENTO_FATURA")
    return bought


def of(fin, ref):
    return cards.find(fin, ref)


def test_a_bill_is_previous_plus_items_minus_payments(fin):
    two_bills(fin)
    found = of(fin, "fatura00002")
    assert (found.previous, found.items, found.calculated) == (100000, 26000, 33000)
    assert (found.check, found.difference, found.stage) == ("confere", 0, "fechada")
    assert [p["cents"] for p in found.payments] == [93000]


def test_one_cent_is_rounding_and_more_is_a_difference(fin):
    two_bills(fin, total="330.01")
    assert of(fin, "fatura00002").check == "confere"
    bill(fin, "fatura00003", "500.00", "2027-04-05", "2027-03-15")
    add(fin, CARD, "2027-03-01", "-100", fatura="externo-fatura00003")
    found = of(fin, "fatura00003")
    assert (found.check, found.difference) == ("diferenca", 6999)


def test_the_first_bill_has_nothing_to_compare_with(fin):
    two_bills(fin)
    add(fin, CARD, "2027-01-10", "-10", fatura="externo-fatura00001")
    assert of(fin, "fatura00001").check == "sem_anterior"


def test_charges_count_once(fin):
    two_bills(fin, total="342.00")
    path = fin.data_path("Faturas", "2027.csv")
    charges = '[{"tipo":"MULTA","valor":"12.00"},{"tipo":"IOF","valor":"300.00"}]'
    fin.edit_csv(
        path, lambda led: led.update("fatura00002", {"encargos": charges}), who="regra", action="t"
    )
    found = of(fin, "fatura00002")
    assert (found.charged, found.check) == (1200, "confere")  # the 300 is already an item


def test_an_accepted_difference_holds_until_the_numbers_change(fin):
    bought = two_bills(fin, total="400.00")
    with pytest.raises(FinanceError, match="mudou"):
        cards.accept(fin, "fatura00002", "1.00", "parcela antiga", who=USER)
    with pytest.raises(FinanceError, match="motivo"):
        cards.accept(fin, "fatura00002", "70.00", " ", who=USER)
    with pytest.raises(FinanceError):
        cards.accept(fin, "fatura00002", "70.00", "parcela antiga", who=AI)
    done = cards.accept(fin, "fatura00002", "70.00", "parcela antiga", who=USER)
    assert done.check == "aceita" and done.accepted["note"] == "parcela antiga"
    cells(fin, now(fin, bought), valor="-310.00")
    assert of(fin, "fatura00002").check == "diferenca"
    cells(fin, now(fin, bought), valor="-300.00")
    assert not cards.accept(fin, "fatura00002", "70.00", who=USER, undo=True).accepted


def test_an_ai_accepts_only_with_the_owners_words(fin, tools):
    two_bills(fin, total="400.00")
    shown = tools.list_statements(bill="fatura00002")
    assert shown["calculation"]["difference"] == "70.00" and len(shown["transactions"]) == 2
    out = tools.accept_difference(
        "fatura00002", "70.00", WORDS, "parcela antiga", False, actor="Assistente"
    )
    assert out["check"] == "aceita"
    path = fin.vault.read_text(fin.data_path("Faturas", "2027.csv"))[0]
    assert VIA in path and WORDS in path


def test_payment_status(svc, fin):
    two_bills(fin)
    assert of(fin, "fatura00002").status == "vencida"  # due 5 March, today is the 20th
    paid = add(fin, AURORA, "2027-03-05", "-330")
    link(svc, PAYMENT, paid, {"id": "fatura00002", "vencimento": "x"})
    found = of(fin, "fatura00002")
    assert (found.status, found.linked) == ("paga", [paid["id"]])
    assert of(fin, "fatura00001").status == "vencida"  # 930 of its 1000 arrived in time
    add(fin, CARD, "2027-02-06", "70", tipo_banco="PAGAMENTO_FATURA")
    assert of(fin, "fatura00001").status == "paga"


def test_the_open_bill_and_the_installments_still_to_come(fin):
    today = add(fin, CARD, TODAY.isoformat(), "-50")
    closing_day = add(fin, CARD, "2027-02-25", "-25")
    installment = add(fin, CARD, "2027-03-02", "-200", parcela="1", parcelas="3")
    bills = cards.statements(fin)[CARD]
    assert [(b.ref, b.stage) for b in bills] == [
        ("m-2027-03-cartao-aurora", "aberta"),
        ("m-2027-04-cartao-aurora", "futura"),
        ("m-2027-05-cartao-aurora", "futura"),
    ]
    assert {r["id"] for r in bills[0].rows} == {today["id"], installment["id"], closing_day["id"]}
    assert [(p["number"], p["cents"]) for p in bills[1].planned] == [(2, -20000)]
    assert (bills[1].total, bills[2].total) == (20000, 20000)
    cells(
        fin,
        add(fin, CARD, "2027-03-02", "-200"),
        parcela="2",
        parcelas="3",
        competencia="2027-04",
        descricao=now(fin, installment)["descricao"],
    )
    assert not cards.statements(fin)[CARD][1].planned  # the bank's row replaces it


def test_money_into_another_space_is_suggested_as_a_contribution(svc, fin):
    fin.save_category(who=USER, group="Casal", label="Minha contribuição")
    fin.save_account(who=USER, account_id=LUME, space="casal", space_from="2027-03-01")
    own = {"contraparte": "Mesma titularidade", "tipo_banco": "PIX"}
    sent = add(fin, AURORA, "2027-03-10", "-800", **own)
    arrived = add(fin, LUME, "2027-03-10", "800", **own)
    other = add(fin, AURORA, "2027-03-10", "-90", category=None, **own)
    before = add(fin, AURORA, "2027-02-10", "-700", **own)
    add(fin, LUME, "2027-02-10", "700", **own)
    svc.finance_review.refresh_suggestions()
    row = now(fin, sent)
    assert (row["estado"], row["categoria"]) == ("sugerida", CONTRIBUTION)
    for untouched in (arrived, other, before):
        assert now(fin, untouched).get("categoria") != CONTRIBUTION


def test_paying_another_spaces_card_is_a_contribution(svc, fin):
    fin.save_category(who=USER, group="Casal", label="Minha contribuição")
    fin.save_account(who=USER, account_id=CARD, space="casal", space_from="2027-01-01")
    bill(fin, total="900.00", due="2027-03-05", closing="2027-02-25")
    paid = add(fin, AURORA, "2027-03-04", "-900")
    svc.finance_review.refresh_suggestions()
    assert now(fin, paid)["categoria"] == CONTRIBUTION


def test_the_pages(svc, fin, web):
    two_bills(fin, total="400.00")
    add(fin, CARD, TODAY.isoformat(), "-50", category=None, description="Padaria Inventada")
    listed = web.get("/financas/cartoes")
    assert listed.status_code == 200 and "Aberta" in listed.text and "diferença de" in listed.text
    shown = web.get("/financas/cartoes/fatura00002").text
    assert "Conta da fatura" in shown and "Aceitar diferença" in shown
    r = web.post(
        "/financas/cartoes/fatura00002",
        data={"acao": "aceitar", "diferenca": "70.00", "nota": "parcela antiga"},
    )
    assert "Diferença aceita" in r.text and "parcela antiga" in r.text
    stale = web.post("/financas/cartoes/fatura00002", data={"acao": "desfazer", "diferenca": "1"})
    assert stale.status_code == 422
    assert web.get("/financas/cartoes/nao-existe").status_code == 404
    assert "/financas/cartoes/m-2027-03" in web.get("/financas/resumo").text


def test_hoje_shows_the_bill_to_pay_before_the_open_one(fin):
    bill(fin, total="80.00", due="2027-03-25", closing="2027-03-15")
    add(fin, CARD, TODAY.isoformat(), "-50")
    assert cards.next_bill(fin).ref == "fatura00001"
    add(fin, CARD, "2027-03-16", "80", tipo_banco="PAGAMENTO_FATURA")
    assert cards.next_bill(fin).stage == "aberta"


def test_an_unknown_category_group_suggests_nothing(svc, fin):
    fin.save_account(who=USER, account_id=LUME, space="casal", space_from="2027-03-01")
    own = {"contraparte": "Mesma titularidade", "tipo_banco": "PIX"}
    sent = add(fin, AURORA, "2027-03-10", "-800", category=None, **own)
    add(fin, LUME, "2027-03-10", "800", category=OUT, **own)
    svc.finance_review.refresh_suggestions()
    assert not now(fin, sent).get("categoria")


def test_a_due_date_moved_into_the_next_month_keeps_its_name(fin):
    fin.save_account(who=USER, account_id=CARD, closing_day=20, due_day=28)
    add(fin, CARD, "2027-02-22", "-10")  # due 28 March, a Sunday
    add(fin, CARD, "2027-03-22", "-10")  # due 28 April
    assert [(b.due.isoformat(), b.month) for b in cards.statements(fin)[CARD]] == [
        ("2027-03-29", "2027-03"),
        ("2027-04-28", "2027-04"),
    ]
    add(fin, CARD, "2027-04-22", "-10")  # due 28 May
    add(fin, CARD, "2027-10-22", "-10")  # due 28 November, a Sunday, into no new month
    fin.save_account(who=USER, account_id=CARD, cycle_from="2028-01", closing_day=20, due_day=30)
    add(fin, CARD, "2027-12-22", "-10")  # due 30 January 2028, a Sunday: into February
    last = cards.statements(fin)[CARD][-1]
    assert (last.due.isoformat(), last.month) == ("2028-01-31", "2028-01")


def test_two_cards_never_share_an_estimated_bill(fin, web):
    add(fin, CARD, TODAY.isoformat(), "-50")
    fin.save_account(who=USER, account_id=LUME, kind="cartao", closing_day=25, due_day=5)
    add(fin, LUME, TODAY.isoformat(), "-999")
    refs = {b.ref: b.total for bills in cards.statements(fin).values() for b in bills}
    assert sorted(refs.values()) == [5000, 99900]
    for ref, total in refs.items():
        assert cards.find(fin, ref).total == total
        assert web.get(f"/financas/cartoes/{ref}").status_code == 200


def test_a_bill_just_closed_keeps_its_installments_until_the_bank_gives_it(fin, monkeypatch):
    add(fin, CARD, "2027-02-02", "-200", parcela="1", parcelas="3", data_banco="2027-02-03")
    monkeypatch.setattr(fin, "today", lambda: dt.date(2027, 3, 25))
    march = cards.statements(fin)[CARD][1]
    assert (march.stage, march.total) == ("fechada", 20000)


def test_both_payments_count_when_only_one_was_imported(fin):
    two_bills(fin, total="330.00")
    paid = '[{"data":"2027-02-04","valor":"930.00"},{"data":"2027-02-06","valor":"70.00"}]'
    fin.edit_csv(
        fin.data_path("Faturas", "2027.csv"),
        lambda led: led.update("fatura00002", {"pagamentos": paid}),
        who="regra",
        action="t",
    )
    found = of(fin, "fatura00002")
    assert sum(p["cents"] for p in found.payments) == 100000
    assert of(fin, "fatura00001").status == "paga"


def test_installments_without_a_purchase_date_are_one_purchase(fin):
    add(fin, CARD, "2027-02-02", "-200.01", parcela="1", parcelas="3")
    add(fin, CARD, "2027-03-02", "-200", parcela="2", parcelas="3")
    totals = {b.month: b.total for b in cards.statements(fin)[CARD]}
    assert totals["2027-05"] == 20000 and sum(totals.values()) == 60001


def test_twin_purchases_are_each_still_to_come(fin):
    for number, day in (("1", "2027-02-02"), ("1", "2027-02-02"), ("2", "2027-03-02")):
        add(fin, CARD, day, "-200", parcela=number, parcelas="3")
    planned = [p["number"] for b in cards.statements(fin)[CARD] for p in b.planned]
    assert sorted(planned) == [2, 3, 3]


def test_only_an_unambiguous_transfer_is_a_contribution(svc, fin):
    fin.save_category(who=USER, group="Casal", label="Minha contribuição")
    fin.save_account(who=USER, account_id=LUME, space="casal", space_from="2027-03-01")
    own = {"contraparte": "Mesma titularidade", "tipo_banco": "PIX"}
    real = add(fin, AURORA, "2027-03-10", "-500", category=None, **own)
    add(fin, LUME, "2027-03-10", "500", **own)
    boleto = add(fin, AURORA, "2027-03-11", "-500", category=None, contraparte="Loja Inventada")
    twins = [add(fin, AURORA, "2027-03-15", "-60", category=None, **own) for _ in range(2)]
    add(fin, LUME, "2027-03-15", "60", **own)
    svc.finance_review.refresh_suggestions()
    assert now(fin, real)["categoria"] == CONTRIBUTION
    for untouched in (boleto, *twins):
        assert now(fin, untouched).get("categoria") != CONTRIBUTION


def test_installments_all_dated_by_the_purchase_are_one_purchase(fin):
    add(fin, CARD, "2027-02-02", "-200", parcela="1", parcelas="3")
    add(fin, CARD, "2027-02-02", "-200", parcela="2", parcelas="3", competencia="2027-03")
    totals = [b.total for b in cards.statements(fin)[CARD]]
    assert sum(totals) == 60000
