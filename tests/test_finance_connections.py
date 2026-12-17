"""Connections: screen, MCP tools and CLI. All data is invented."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from mcp.server.mcpserver.exceptions import ToolError

from assistant.app import Services, create_app
from assistant.mcp_server.tools import VaultTools

from .fake_pluggy import BANK, CARD, ITEM, FakePluggy, txn
from .test_mcp_server import call


@pytest.fixture
def app_with_bank(settings):
    bank = FakePluggy()
    bank.transactions[BANK] = [txn("a", -12.0, "2030-01-10", "Feira Inventada")]
    configured = settings.model_copy(
        update={
            "pluggy_client_id": "i",
            "pluggy_client_secret": "s",
            "pluggy_item_ids": ITEM,
        }
    )
    svc = Services(configured, pluggy_transport=bank.transport)
    with TestClient(create_app(configured, background_jobs=False, services=svc)) as client:
        client.post("/login/dev")
        yield client, svc, bank


def imported(svc):
    return [r for r in svc.finance.transactions()["items"] if r.get("origem") == "pluggy"]


def test_discover_confirm_import_and_disconnect(app_with_bank):
    client, svc, _ = app_with_bank
    page = client.post("/financas/conexoes", data={"acao": "buscar"})
    assert "Confirmar e importar" in page.text and page.headers["cache-control"] == "no-store"
    assert imported(svc) == []
    page = client.post(
        "/financas/conexoes",
        data={"acao": "ligar", "origem": BANK, "conta": "banco-exemplo", "desde": "2029-01-01"},
    )
    assert "1 novos" in page.text
    assert len(imported(svc)) == 1
    titles = {r["title"] for r in svc.db.query("SELECT title FROM tasks")}
    assert {"Renovar a autorização do Meu Pluggy", "Trocar o segredo do Pluggy"} <= titles
    page = client.post("/financas/conexoes", data={"acao": "desligar", "origem": BANK})
    assert "Conta desligada" in page.text
    assert svc.db.query_one("SELECT 1 FROM finance_sources WHERE active = 1") is None
    assert len(imported(svc)) == 1


def test_connecting_twice_creates_the_renewal_tasks_once(app_with_bank):
    client, svc, _ = app_with_bank
    client.post("/financas/conexoes", data={"acao": "buscar"})
    data = {"acao": "ligar", "origem": BANK, "conta": "banco-exemplo", "desde": "2029-01-01"}
    for _ in range(2):
        client.post("/financas/conexoes", data=data)
    sql = "SELECT COUNT(*) AS n FROM tasks WHERE title = 'Trocar o segredo do Pluggy'"
    assert svc.db.query_one(sql)["n"] == 1


def test_connecting_can_create_the_account(app_with_bank):
    client, svc, _ = app_with_bank
    client.post("/financas/conexoes", data={"acao": "buscar"})
    data = {
        "acao": "ligar",
        "origem": CARD,
        "nome": "Cartão Novo",
        "fechamento": "25",
        "vencimento": "3",
        "desde": "2029-01-01",
    }
    assert client.post("/financas/conexoes", data=data).status_code == 200
    assert svc.finance.account("cartao-novo")["kind"] == "cartao"


def test_bank_errors_show_in_attention(app_with_bank):
    client, _, bank = app_with_bank
    bank.item.update(status="LOGIN_ERROR", executionStatus="USER_AUTHORIZATION_EXPIRED")
    assert client.post("/financas/conexoes", data={"acao": "buscar"}).status_code == 422
    assert "renove a autorização" in client.get("/atencao").text


def test_connections_need_the_owner(app_with_bank):
    client, svc, bank = app_with_bank
    client.cookies.clear()
    bank.seen.clear()
    r = client.post("/financas/conexoes", data={"acao": "buscar"}, follow_redirects=False)
    assert r.headers["location"] == "/login" and bank.seen == []


def test_an_ai_can_propose_but_not_import(app_with_bank):
    client, svc, _ = app_with_bank
    svc.finance_sync.discover()
    token = client.app.state.mcp.oauth.create_manual("usuario", svc.owner())
    made = call(client, token, "map_account", source=BANK, account="banco-exemplo")
    assert made["structuredContent"]["state"] == "proposta"
    assert not call(client, token, "sync_finance_now").get("isError")
    assert imported(svc) == []
    status = call(client, token, "finance_sync_status")["structuredContent"]
    assert any(a["proposed"] for a in status["accounts"])
    assert "Uma IA sugeriu" in client.get("/financas/conexoes").text


def test_without_keys_it_explains(logged_client, services):
    assert "PLUGGY_CLIENT_ID" in logged_client.get("/financas/conexoes").text
    tools = VaultTools(services)
    assert tools.finance_sync_status()["blocked"]
    with pytest.raises(ToolError, match="PLUGGY"):
        tools.sync_finance_now()
