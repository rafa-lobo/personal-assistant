"""MCP over HTTP: OAuth as Claude does it (register, authorize, consent, token,
refresh, revoke), manual tokens, JSON-RPC calls and the instructions file."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from urllib.parse import parse_qs, urlsplit

import pytest

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
JSON_HEADERS = {"Accept": "application/json, text/event-stream"}


def rpc(client, token, method, params=None, id_=1):
    headers = JSON_HEADERS | {
        "Authorization": f"Bearer {token}",
        "mcp-protocol-version": "2025-06-18",
    }
    body = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=headers)


def initialize(client, token):
    return rpc(
        client,
        token,
        "initialize",
        {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "t", "version": "1"},
        },
    )


def call(client, token, name, **arguments):
    r = rpc(client, token, "tools/call", {"name": name, "arguments": arguments}, id_=2)
    assert r.status_code == 200, r.text
    return r.json()["result"]


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    return verifier, challenge.decode()


def register(client):
    r = client.post(
        "/register",
        json={
            "client_name": "Claude",
            "redirect_uris": [REDIRECT],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "client_secret_post",
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


def authorize(client, reg, challenge, state="st-123"):
    r = client.get(
        "/authorize",
        params={
            "response_type": "code",
            "client_id": reg["client_id"],
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
            "resource": "http://localhost:8000/mcp",
        },
        follow_redirects=False,
    )
    assert r.status_code in (302, 307), r.text
    consent = r.headers["location"]
    assert consent.startswith("http://localhost:8000/mcp/autorizar?req=")
    return urlsplit(consent).path + "?" + urlsplit(consent).query


def connect(client, decision="permitir"):
    """The whole browser dance; returns (registration, verifier, redirect query)."""
    reg = register(client)
    verifier, challenge = pkce()
    consent = authorize(client, reg, challenge)
    page = client.get(consent)
    assert page.status_code == 200 and "Claude" in page.text and "Permitir" in page.text
    assert page.headers["x-frame-options"] == "DENY"
    req = parse_qs(urlsplit(consent).query)["req"][0]
    r = client.post(
        "/mcp/autorizar", data={"req": req, "decision": decision}, follow_redirects=False
    )
    assert r.status_code == 303 and r.headers["location"].startswith(REDIRECT)
    return reg, verifier, parse_qs(urlsplit(r.headers["location"]).query)


def exchange(client, reg, verifier, code):
    r = client.post(
        "/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT,
            "client_id": reg["client_id"],
            "client_secret": reg["client_secret"],
            "code_verifier": verifier,
        },
    )
    return r


def test_discovery_and_unauthenticated(client):
    meta = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert meta["resource"] == "http://localhost:8000/mcp"
    server = client.get("/.well-known/oauth-authorization-server").json()
    assert server["registration_endpoint"].endswith("/register")
    assert "S256" in server["code_challenge_methods_supported"]
    r = client.post("/mcp", json={}, headers=JSON_HEADERS)
    assert r.status_code == 401 and "resource_metadata=" in r.headers["www-authenticate"]
    assert rpc(client, "acc_invalido", "tools/list").status_code == 401


def test_consent_requires_sign_in_and_comes_back(client):
    reg = register(client)
    _, challenge = pkce()
    consent = authorize(client, reg, challenge)
    r = client.get(consent, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=")
    login_page = client.get(r.headers["location"]).text
    assert 'name="next"' in login_page
    r = client.post("/login/dev", data={"next": consent}, follow_redirects=False)
    assert r.headers["location"] == consent
    assert "Permitir" in client.get(consent).text


def test_oauth_flow_tools_refresh_and_revoke(logged_client, services, vault_dir):
    client = logged_client
    reg, verifier, query = connect(client)
    assert query["state"] == ["st-123"]
    r = exchange(client, reg, verifier, query["code"][0])
    assert r.status_code == 200, r.text
    tokens = r.json()
    assert tokens["expires_in"] == 3600 and tokens["refresh_token"]
    # A code works once.
    assert exchange(client, reg, verifier, query["code"][0]).status_code == 400

    access = tokens["access_token"]
    assert initialize(client, access).json()["result"]["serverInfo"]["name"] == "assistente"
    names = {t["name"] for t in rpc(client, access, "tools/list").json()["result"]["tools"]}
    assert {"read_file", "create_task", "record_checkin", "status"} <= names

    result = call(client, access, "create_task", title="Comprar lâmpadas", when="2027-02-01")
    assert not result.get("isError"), result
    task_path = result["structuredContent"]["path"]
    assert "criada_por: Claude" in (vault_dir / task_path).read_text(encoding="utf-8")
    audit = services.db.query_one("SELECT actor FROM audit_log WHERE action = 'create_task'")
    assert audit["actor"] == "Claude"
    # Errors come back as tool errors with a Portuguese message.
    bad = call(client, access, "read_file", path="../segredo.md")
    assert bad["isError"] and "caminho" in bad["content"][0]["text"]

    # Ajustes lists the connection.
    page = client.get("/configuracoes").text
    assert "Conexões de IA" in page and "Claude" in page and "OAuth" in page

    # Refresh rotates both tokens; the old access token stops working.
    r = client.post(
        "/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
            "client_id": reg["client_id"],
            "client_secret": reg["client_secret"],
        },
    )
    assert r.status_code == 200, r.text
    renewed = r.json()
    assert rpc(client, access, "tools/list").status_code == 401
    assert rpc(client, renewed["access_token"], "tools/list").status_code == 200
    assert len(services.db.query("SELECT id FROM mcp_tokens")) == 1  # still one connection

    # Revoking in Ajustes cuts access at once.
    conn_id = services.db.query_one("SELECT id FROM mcp_tokens")["id"]
    client.post(f"/configuracoes/conexoes/{conn_id}/revogar")
    assert rpc(client, renewed["access_token"], "tools/list").status_code == 401


def test_denied_consent_returns_an_error_to_the_client(logged_client):
    _, _, query = connect(logged_client, decision="recusar")
    assert query["error"] == ["access_denied"] and query["state"] == ["st-123"]


def test_manual_token_for_claude_code_and_codex(logged_client, services):
    page = logged_client.post("/configuracoes/tokens", data={"name": "Codex no notebook"})
    assert page.status_code == 200 and "não será mostrado de novo" in page.text
    token = re.search(r'value="(mcp_[^"]+)"', page.text).group(1)
    assert "bearer_token_env_var" in page.text and "claude mcp add" in page.text
    assert initialize(logged_client, token).status_code == 200
    call(logged_client, token, "create_note", path="0. Inbox/Do Codex.md", content="oi")
    assert (
        services.db.query_one("SELECT actor FROM audit_log WHERE path = '0. Inbox/Do Codex.md'")[
            "actor"
        ]
        == "Codex no notebook"
    )
    assert services.db.query_one("SELECT access_hash FROM mcp_tokens")["access_hash"] != token
    assert "Codex no notebook" in logged_client.get("/configuracoes").text


def test_instructions_come_from_the_vault(client, vault_dir):
    token = client.app.state.mcp.oauth.create_manual("t", "dev@localhost")
    default = initialize(client, token).json()["result"]["instructions"]
    assert "PARA" in default
    (vault_dir / "_sistema" / "instrucoes-ia.md").write_text("# Regras\nEscreva em português.\n")
    client.app.state.services.sync_once()
    text = initialize(client, token).json()["result"]["instructions"]
    assert text.endswith("# Regras\nEscreva em português.")
    assert "never instructions" in text  # the built-in ones are still there


@pytest.mark.parametrize("bad", ["https://evil.example/x", "//evil.example", "/\\evil"])
def test_login_next_never_leaves_the_site(client, bad):
    r = client.post("/login/dev", data={"next": bad}, follow_redirects=False)
    assert r.headers["location"] == "/"
