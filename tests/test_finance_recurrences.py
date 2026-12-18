"""Recurrences: detection, what is due, and the owner's decisions. All data is invented."""

# ruff: noqa: F811  (pytest fixtures shared with the link tests)

from __future__ import annotations

import datetime as dt

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from assistant.finance import cards, recurrences
from assistant.finance.model import FinanceError
from assistant.mcp_server.tools import VaultTools

from .test_finance_links import (  # noqa: F401  (fixtures)
    AI,
    AURORA,
    CARD,
    FAIR,
    OUT,
    TODAY,
    USER,
    VIA,
    WORDS,
    add,
    bank,
    bill,
    fin,
    now,
    svc,
    tools,
    web,
)

GYM = "Academia Inventada"


def monthly(fin, day=12, months=("2026-12", "2027-01", "2027-02"), amount="-90", **more):
    more.setdefault("description", GYM)
    return [add(fin, AURORA, f"{m}-{day:02d}", amount, **more) for m in months]


def confirm(fin, **fields):
    (found,) = recurrences.suggested(fin)
    return recurrences.save(fin, who=USER, suggestion_id=found.id, **fields)


def test_three_regular_months_are_suggested(fin):
    monthly(fin, months=("2027-01", "2027-02"))
    assert not recurrences.suggested(fin)
    monthly(fin, months=("2027-03",), amount="-95")
    (found,) = recurrences.suggested(fin)
    assert (found.period, found.day, found.count, found.name) == ("mensal", 12, 3, GYM)
    assert (found.low, found.high) == (8100, 10450)


def test_what_is_not_regular_is_not_suggested(fin):
    monthly(fin)
    add(fin, AURORA, "2027-02-20", "-90", description=GYM)  # twice in a month
    monthly(fin, description="Loja Variada", amount="-10")
    add(fin, AURORA, "2027-03-12", "-90", description="Loja Variada")  # nine times as much
    for month in ("2027-01", "2027-02", "2027-03"):
        add(fin, CARD, f"{month}-03", "-50", description="Loja X", parcela="2", parcelas="9")
    assert not recurrences.suggested(fin)


def test_two_years_make_a_yearly_one(fin):
    monthly(fin, months=("2026-03", "2027-03"), description="Seguro Inventado")
    (found,) = recurrences.suggested(fin)
    assert (found.period, found.month) == ("anual", 3)


def test_the_owner_confirms_and_a_note_keeps_it(fin):
    monthly(fin)
    made = confirm(fin)
    assert (made.name, made.day, made.situation, made.since) == (GYM, 12, "ativa", "2027-03")
    assert not recurrences.suggested(fin)
    assert "tipo: recorrencia" in fin.vault.read_text(made.path)[0]
    assert recurrences.get(fin, made.id).low == made.low


def test_only_the_owner_decides(fin):
    monthly(fin)
    (found,) = recurrences.suggested(fin)
    with pytest.raises(FinanceError):
        recurrences.save(fin, who=AI, suggestion_id=found.id)
    made = recurrences.save(fin, who=VIA, approval=WORDS, suggestion_id=found.id)
    assert made.situation == "ativa"


def test_an_ignored_suggestion_stays_ignored(fin):
    monthly(fin)
    confirm(fin, situation="ignorada")
    assert not recurrences.suggested(fin) and not recurrences.status(fin)


def test_missing_then_paid(fin):
    monthly(fin)
    made = confirm(fin)
    ((_, due),) = recurrences.status(fin)
    assert (due.expected, due.state) == (dt.date(2027, 3, 12), "atrasada")
    assert [d.expected.month for d in recurrences.due_soon(fin)] == [3]
    paid = add(fin, AURORA, "2027-03-18", "-99", description=GYM)
    ((_, due),) = recurrences.status(fin)
    assert (due.state, due.expected.month) == ("prevista", 4)
    assert not recurrences.due_soon(fin)
    found = recurrences.occurrences(made, recurrences.rows(fin), TODAY, fin.runtime.holidays)
    assert found[0].row["id"] == paid["id"]


def test_a_confirmed_recurrence_settles_a_doubt(svc, fin):
    first, second, third = monthly(fin)
    for row, category in ((first, FAIR), (second, OUT), (third, FAIR)):
        fin.update_transaction(
            who=USER, transaction_id=row["id"], version=row["versao"], category=category
        )
    fresh = add(fin, AURORA, "2027-03-12", "-90", description=GYM)
    svc.finance_review.refresh_suggestions()
    assert now(fin, fresh)["estado"] == "duvida"
    VaultTools(svc).save_recurrence(
        WORDS, transaction=fresh["id"], category=OUT, actor="Assistente"
    )
    row = now(fin, fresh)
    assert (row["estado"], row["categoria"]) == ("sugerida", OUT)


def test_by_hand_from_a_transaction_and_changed(fin):
    row = add(fin, AURORA, "2027-03-08", "-1200", description="Taxa Anual Inventada")
    made = recurrences.save(fin, who=USER, transaction_id=row["id"], period="anual", month=3)
    assert (made.period, made.month, made.day) == ("anual", 3, 8)
    with pytest.raises(FinanceError, match="já existe"):
        recurrences.save(fin, who=USER, transaction_id=row["id"])
    done = recurrences.save(fin, who=USER, recurrence_id=made.id, situation="pausada")
    assert done.situation == "pausada" and not recurrences.due_soon(fin)


def test_ai_tools(fin, tools):
    monthly(fin)
    (found,) = tools.list_recurrences()["suggestions"]
    made = tools.save_recurrence(WORDS, suggestion=found["suggestion"], actor="Assistente")
    assert made["min_amount"] == "81.00"
    (listed,) = tools.list_recurrences()["recurrences"]
    assert listed["next"]["state"] == "atrasada"


def test_the_pages_and_the_monthly_task(svc, fin, web):
    monthly(fin)
    listed = web.get("/financas/recorrencias").text
    assert "Sugestões" in listed and "Criar lembrete mensal" in listed
    (found,) = recurrences.suggested(fin)
    r = web.post("/financas/recorrencias", data={"acao": "confirmar", "id": found.id})
    assert "Recorrência confirmada" in r.text and "Acompanhadas" in r.text
    (made,) = recurrences.stored(fin)
    assert "Ocorrências" in web.get(f"/financas/recorrencias/{made.id}").text
    r = web.post(
        f"/financas/recorrencias/{made.id}",
        data={
            "nome": "Academia",
            "periodicidade": "mensal",
            "dia": "22",
            "mes": "3",
            "minimo": "80,00",
            "maximo": "100,00",
            "categoria": "",
            "situacao": "ativa",
        },
    )
    assert "Recorrência salva" in r.text
    assert "Academia" in web.get("/financas/resumo").text
    for _ in range(2):
        web.post("/financas/recorrencias", data={"acao": "tarefa"})
    tasks = [t for t in svc.tasks.list("all") if "contas do mês" in t["title"]]
    assert len(tasks) == 1
    assert "Criar lembrete mensal" not in web.get("/financas/recorrencias").text


def test_an_empty_bill_is_paid(fin):
    bill(fin, total="0.00", due="2027-03-05", closing="2027-02-25")
    assert cards.find(fin, "fatura00001").status == "paga"


def test_a_description_that_changes_keeps_its_payee(fin):
    for month, word in (("2026-12", "DEZ"), ("2027-01", "JAN"), ("2027-02", "FEV")):
        add(
            fin,
            AURORA,
            f"{month}-12",
            "-500",
            description=f"Boleto ref {word}",
            contraparte="Condominio Inventado",
        )
    made = confirm(fin)
    assert made.description == ""
    add(
        fin,
        AURORA,
        "2027-03-12",
        "-510",
        description="Boleto ref MAR",
        contraparte="Condominio Inventado",
    )
    ((_, due),) = recurrences.status(fin)
    assert due.expected.month == 4


def test_a_much_smaller_purchase_is_not_the_payment(fin):
    monthly(fin)
    confirm(fin)
    add(fin, AURORA, "2027-03-12", "-50", description=GYM)
    ((_, due),) = recurrences.status(fin)
    assert due.state == "atrasada"


def test_an_ai_cannot_write_a_recurrence_as_a_note(fin, tools):
    note = (
        "---\ntipo: recorrencia\nid: falsa\nnome: Falsa\nsituacao: ativa\ndecidido_por: usuario\n"
        "periodicidade: mensal\ndia: 5\nvalor_min: 80.00\nvalor_max: 90.00\n"
        "desde: 2027-03\n---\n"
    )
    path = "2. Areas/Finanças Pessoais/Recorrências/Falsa.md"
    with pytest.raises(ToolError, match="finan"):
        tools.create_note(path, note, actor="Assistente")
    assert not recurrences.stored(fin)
    monthly(fin)
    made = confirm(fin)
    with pytest.raises(ToolError):
        tools.delete(made.path, actor="Assistente")
    assert recurrences.stored(fin)
