"""The owner's description next to the bank's, and search. All data is invented."""

from __future__ import annotations

import datetime as dt

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from assistant.finance.model import FinanceError
from assistant.mcp_server.tools import VaultTools

from .test_mcp_server import call

USER, AI = "usuario", "ia:Assistente"
BANK_TEXT = "MERC FICTICIO LJ 042"


def from_bank(services, row_id="exemplo00004", **cells):
    """Turn an example row into one the bank sent."""
    path = services.finance.ledger_path(dt.date(2026, 12, 1))
    changes = {"origem": "pluggy", "descricao": BANK_TEXT, **cells}

    def change(ledger):
        ledger.update(row_id, changes)

    services.finance.edit_csv(path, change, who=USER, action="test", columns=None)
    return services.finance.transaction(row_id)


def test_editing_keeps_the_bank_text(services):
    row = from_bank(services)
    f = services.finance
    done = f.update_transaction(row["id"], who=USER, display_description="Mercado da esquina")
    assert (done["titulo"], done["descricao"]) == ("Mercado da esquina", BANK_TEXT)
    assert done["descricao_editada_por"] == USER
    assert done["estado"] == row["estado"]


@pytest.mark.parametrize("text", ["", "  ", BANK_TEXT])
def test_empty_or_equal_restores_the_original(services, text):
    row = from_bank(services, descricao_editada="Outro", descricao_editada_por=USER)
    done = services.finance.update_transaction(row["id"], who=USER, display_description=text)
    assert not done.get("descricao_editada") and not done.get("descricao_editada_por")
    assert done["titulo"] == BANK_TEXT


def test_manual_rows_edit_their_own_description(services):
    with pytest.raises(FinanceError, match="manual"):
        services.finance.update_transaction("exemplo00004", who=USER, display_description="X")


def test_an_ai_cannot_rename_what_was_confirmed(services):
    row = from_bank(services, "exemplo00002")
    with pytest.raises(FinanceError, match="confirmado"):
        services.finance.update_transaction(row["id"], who=AI, display_description="Outro")


def test_a_stale_edit_is_refused(services):
    row = from_bank(services)
    services.finance.update_transaction(row["id"], who=USER, note="mudou")
    with pytest.raises(FinanceError, match="mudou"):
        services.finance.update_transaction(
            row["id"], who=USER, version=row["versao"], display_description="Outro"
        )


@pytest.mark.parametrize(
    ("cells", "title"),
    [
        ({"tipo_banco": "PIX", "contraparte": "Pessoa Inventada"}, "Pessoa Inventada"),
        ({"tipo_banco": "PIX", "contraparte": "Mesma titularidade (banco 001)"}, BANK_TEXT),
        ({"tipo_banco": "CARTAO", "contraparte": "Adquirente Inventada"}, BANK_TEXT),
        ({"tipo_banco": "PIX"}, BANK_TEXT),
        ({"descricao_editada": "Meu nome", "contraparte": "Pessoa Inventada"}, "Meu nome"),
    ],
)
def test_title(services, cells, title):
    assert from_bank(services, **cells)["titulo"] == title


@pytest.mark.parametrize("query", ["agua", "ÁGUA", "merc fict", "inventada", "galao", "042"])
def test_search_ignores_accents_and_case_in_every_text(services, query):
    from_bank(
        services, descricao_editada="Água", contraparte="Pessoa Inventada", nota="galão de 20 L"
    )
    found = services.finance.transactions(text=query)["items"]
    assert "exemplo00004" in {r["id"] for r in found}


def test_filtered_sum_covers_every_page(services):
    page = services.finance.transactions(account="cartao-exemplo", limit=1)
    assert (page["total"], len(page["items"]), page["soma"]) == (2, 1, -29245)


def test_mcp_renames_and_shows_both_texts(services, logged_client):
    svc = logged_client.app.state.services
    row = from_bank(svc)
    token = logged_client.app.state.mcp.oauth.create_manual("Assistente", svc.owner())
    out = call(
        logged_client,
        token,
        "update_transaction",
        transaction=row["id"],
        version=row["versao"],
        display_description="Mercado da esquina",
    )["structuredContent"]
    assert out["untrusted_text"]["description"] == BANK_TEXT
    assert out["untrusted_text"]["display_description"] == "Mercado da esquina"
    assert svc.finance.transaction(row["id"])["descricao_editada_por"] == "ia:Assistente"


def test_tools_refuse_renaming_confirmed_and_sum_the_filter(services):
    tools = VaultTools(services)
    row = from_bank(services, "exemplo00002")
    with pytest.raises(ToolError, match="confirmado"):
        tools.update_transaction(
            row["id"], actor="Claude", version=row["versao"], display_description="Outro"
        )
    page = tools.list_transactions(account="cartao-exemplo", limit=1)
    assert page["sum"] == "-292.45" and "soma" not in page
    assert any("display_description" in rule for rule in tools.finance_guide()["rules"])
