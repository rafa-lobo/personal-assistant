"""Money and the CSV ledger. All data is invented."""

from __future__ import annotations

from decimal import Decimal

import httpx
import pytest

from assistant.finance import money
from assistant.finance.ledger import COLUMNS, Ledger, LedgerError, row_version
from assistant.vault.paths import ProtectedPath

DATA = "2. Areas/Finanças Pessoais/Dados"


@pytest.mark.parametrize(
    "text,cents",
    [
        ("1.234,56", 123456),
        ("1234,5", 123450),
        ("1234.56", 123456),
        ("-0,01", -1),
        ("R$ 12", 1200),
        ("-R$ 3,00", -300),
        ("1.234.567,89", 123456789),
    ],
)
def test_typed_amounts(text, cents):
    assert money.parse_input(text) == cents


@pytest.mark.parametrize("text", ["1.234", "1,234.56", "", "abc", "1e5", "NaN", "12,345", "١٢x"])
def test_ambiguous_or_invalid_amounts_are_refused(text):
    with pytest.raises(money.MoneyError):
        money.parse_input(text)


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 10**14, True, "10", None])
def test_bad_numbers_from_a_bank_are_refused(value):
    with pytest.raises(money.MoneyError):
        money.from_number(value)


def test_cents_are_exact():
    assert sum(money.from_number(v) for v in (0.1, 0.2)) == money.from_number(0.3) == 30
    assert money.from_number(1.005) == 100  # half to even
    assert money.from_number(Decimal("1.015")) == 102
    for cents in (-1, 0, 5, -100, 123456789):
        assert money.parse_stored(money.to_stored(cents)) == cents
    assert money.brl(-123456) == "-R$ 1.234,56"


ODD = (
    "id,valor,descricao,coluna_minha\n"
    'a,-1.00,"Padaria, ""do bairro""",x\n'
    "\n"
    "torta,so-duas\n"
    'b,2.00,"duas\nlinhas",\n'
    "a,9.00,repetido,\n"
    'c,-3.00,"aspas desnecessarias",fim'
)


def test_untouched_file_round_trips_byte_for_byte():
    ledger = Ledger.parse(ODD)
    assert ledger.text() == ODD
    assert [r["id"] for r in ledger.rows] == ["a", "b", "c"]
    assert len(ledger.problems) == 2  # wrong column count, repeated id


def test_update_changes_only_that_record():
    ledger = Ledger.parse(ODD)
    assert ledger.update("b", {"valor": "2.50"})
    assert ledger.text() == ODD.replace("b,2.00", "b,2.50")
    assert not ledger.update("b", {"valor": "2.50"})


def test_updating_the_last_record_keeps_the_missing_final_newline():
    ledger = Ledger.parse(ODD)
    ledger.update("c", {"valor": "-4.00"})
    assert ledger.text().endswith("c,-4.00,aspas desnecessarias,fim")


def test_adding_keeps_everything_before_it():
    ledger = Ledger.parse(ODD)
    ledger.add({"id": "d", "valor": "1.00"})
    assert ledger.text() == ODD + "\nd,1.00,,\n"
    only_header = Ledger.parse("id,valor")
    only_header.add({"id": "z", "valor": "1.00"})
    assert only_header.text() == "id,valor\nz,1.00\n"


def test_new_column_keeps_old_cells_and_bad_lines():
    ledger = Ledger.parse(ODD)
    ledger.update("a", {"nota": "oi"})
    again = Ledger.parse(ledger.text())
    assert again.get("a")["nota"] == "oi" and again.get("b")["nota"] == ""
    assert again.get("c")["coluna_minha"] == "fim"
    assert "\ntorta,so-duas\n" in ledger.text()


def test_unsplittable_files_are_refused_not_repaired():
    for text in ('id,valor\na,"sem fim\nb,1\n', "valor,descricao\n1,x\n", "id,id\na,b\n"):
        with pytest.raises(LedgerError):
            Ledger.parse(text)


def test_ids_are_permanent_and_unique():
    ledger = Ledger.parse(ODD)
    with pytest.raises(LedgerError):
        ledger.update("a", {"id": "z"})
    with pytest.raises(LedgerError):
        ledger.add({"id": "a"})


def test_empty_ledger_and_row_version():
    assert Ledger.parse("").header == list(COLUMNS)
    row = {"id": "a", "valor": "1.00"}
    assert row_version(row) == row_version({**row, "nota": ""})
    assert row_version(row) != row_version({**row, "valor": "1.01"})


def test_finance_permission_opens_only_the_data_folder(services):
    vault = services.vault
    path = f"{DATA}/Lançamentos/2026/2026-12.csv"
    vault.write_text(path, "id\n", None, actor="teste", action="t", finance=True)
    vault.update_text(path, lambda t: t + "a\n", actor="teste", action="t", finance=True)
    assert vault.read_text(path)[0] == "id\na\n"
    with pytest.raises(ProtectedPath):
        vault.update_text(path, lambda t: t + "b\n", actor="teste", action="t")
    for other in (
        "_sistema/config.yaml",
        "_sistema/instrucoes-ia.md",
        "_sistema/lixeira/x.csv",
        f"{DATA}/../../../_sistema/config.yaml",
        f"{DATA}/.oculto/x.csv",
    ):
        with pytest.raises(ProtectedPath):
            vault.write_text(other, "x", None, actor="teste", action="t", finance=True)


def test_tests_cannot_reach_the_real_bank_api():
    with pytest.raises(AssertionError, match="fake Pluggy"):
        httpx.get("https://api.pluggy.ai/items/x")
