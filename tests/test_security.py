"""Access control and write protection: who gets in, and what can be written."""

from __future__ import annotations

import re

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from assistant.mcp_server.server import DEFAULT_INSTRUCTIONS, AssistantMCP
from assistant.mcp_server.tools import VaultTools
from assistant.vault.paths import ProtectedPath
from assistant.vault.service import safe_filename

from .test_mcp_server import rpc
from .test_onedrive_app import OTHER, OWNER, FakeMsal, make_client, sign_in
from .test_onedrive_app import drive as drive  # fixture

ACTOR = "Claude"
INSTRUCTIONS = "_sistema/instrucoes-ia.md"
CONFIG = "_sistema/config.yaml"
TRASH = "_sistema/lixeira"
LEDGER = "2. Areas/Finanças Pessoais/Dados/Lançamentos/2026/2026-12.csv"


@pytest.fixture(autouse=True)
def _reset_fake_msal():
    FakeMsal.accounts, FakeMsal.revoked = [], False


@pytest.fixture
def tools(services) -> VaultTools:
    return VaultTools(services)


@pytest.fixture
def cloud(tmp_path, drive, monkeypatch):
    client, services = make_client(tmp_path, drive, monkeypatch)
    with client:
        sign_in(client, OWNER)
        client.post("/configurar/vault", data={"item_id": drive.vault_id}, follow_redirects=False)
        services.sync_once()
        yield client, services


# ---- only the vault owner gets in ---------------------------------------------


def test_second_allowed_account_cannot_sign_in(cloud):
    client, services = cloud
    client.cookies.clear()
    assert sign_in(client, OTHER).status_code == 403
    assert client.get("/", follow_redirects=False).headers["location"] == "/login"
    assert services.db.query_one("SELECT 1 FROM users WHERE email = ?", (OTHER,)) is None


def test_existing_session_of_another_account_stops_working(cloud):
    client, services = cloud
    from assistant.auth.sessions import COOKIE_NAME, create_session, upsert_user

    upsert_user(services.db, "other", OTHER, None)
    token = create_session(services.db, "other", None)
    client.cookies.clear()
    client.cookies.set(COOKIE_NAME, token)
    assert client.get("/tarefas", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/configurar", follow_redirects=False).headers["location"] == "/login"
    assert client.get("/api/push/key").status_code == 401
    assert client.post("/configuracoes/tokens", data={"name": "x"}).url.path == "/login"


def test_existing_token_of_another_account_stops_working(cloud):
    client, _ = cloud
    oauth = client.app.state.mcp.oauth
    assert rpc(client, oauth.create_manual("mine", OWNER), "tools/list").status_code == 200
    assert rpc(client, oauth.create_manual("other", OTHER), "tools/list").status_code == 401


def test_owner_removed_from_allowed_users_loses_access(cloud):
    client, services = cloud
    assert client.get("/tarefas").status_code == 200
    services.settings.allowed_users = OTHER
    assert client.get("/tarefas", follow_redirects=False).headers["location"] == "/login"


def test_startup_revokes_what_other_accounts_left_behind(cloud):
    _, services = cloud
    from assistant.auth.sessions import create_session, upsert_user
    from assistant.mcp_server.oauth import OAuthStore

    db = services.db
    OAuthStore(db, "https://app.exemplo", is_owner=services.is_owner).create_manual("other", OTHER)
    upsert_user(db, "other", OTHER, None)
    create_session(db, "other", None)
    services.push.subscribe("https://push.exemplo/1", "k", "a", None)
    services.revoke_other_accounts()
    assert db.query_one("SELECT 1 FROM sessions WHERE user_id = 'other'") is None
    assert db.query_one("SELECT revoked_at FROM mcp_tokens WHERE subject = ?", (OTHER,))[0]
    # Subscriptions have no account, so any of them could be the other account's phone.
    assert db.query_one("SELECT 1 FROM push_subscriptions") is None
    assert db.query_one("SELECT 1 FROM sessions") is not None  # the owner's


def test_startup_keeps_the_owners_access(cloud):
    _, services = cloud
    services.push.subscribe("https://push.exemplo/1", "k", "a", None)
    services.revoke_other_accounts()
    assert services.db.query_one("SELECT 1 FROM push_subscriptions") is not None
    assert services.db.query_one("SELECT 1 FROM sessions") is not None


# ---- protected paths ----------------------------------------------------------

SPELLINGS = [
    "_sistema/instrucoes-ia.md",
    "_Sistema/Instrucoes-IA.MD",
    "_sistema./instrucoes-ia.md",
    "_sistema /instrucoes-ia.md",
    " _sistema/ instrucoes-ia.md",
    "_sistema/instrucoes-ia.md.",
    "_sistema\\instrucoes-ia.md",
    "x/../_sistema/instrucoes-ia.md",
    CONFIG,
    "_SISTEMA/CONFIG.YAML",
    f"{TRASH}/2026-12-01/nota.md",
    "_Sistema/Lixeira/2026-12-01/nota.md",
    "_sistema/lixeira./nota.md",
    LEDGER,
    LEDGER.upper(),
    "2. Areas/Financ\u0327as Pessoais/Dados/x.csv",  # decomposed Unicode
]


@pytest.mark.parametrize("path", SPELLINGS)
def test_generic_tools_cannot_write_protected_paths(tools, path):
    for call in (
        lambda: tools.create_note(path, "x", actor=ACTOR),
        lambda: tools.edit_note(path, "a", "b", actor=ACTOR),
        lambda: tools.append(path, "x", actor=ACTOR),
        lambda: tools.rewrite_note(path, "x", "v", actor=ACTOR),
        lambda: tools.delete(path, actor=ACTOR),
        lambda: tools.move("0. Inbox/Ideias soltas.md", path, actor=ACTOR),
    ):
        with pytest.raises(ToolError, match="protegido|lixeira"):
            call()


@pytest.mark.parametrize("path", [INSTRUCTIONS, CONFIG])
def test_protected_files_cannot_be_moved_away(tools, vault_dir, path):
    with pytest.raises(ToolError, match="protegido"):
        tools.move(path, "0. Inbox/levado.md", actor=ACTOR)
    assert (vault_dir / path).exists()


@pytest.mark.parametrize(
    "path",
    [
        "0. Inbox/ .obsidian/app.json",
        "0. Inbox/.. /x.md",
        "0. Inbox/... /x.md",
        "0. Inbox/a:b.md",
        "0. Inbox/a\nb.md",
    ],
)
def test_disguised_paths_are_refused(tools, path):
    with pytest.raises(ToolError):
        tools.create_note(path, "x", actor=ACTOR)


def test_similar_names_are_not_protected(tools):
    for path in (
        "_sistema/lixeira-notas.md",
        "2. Areas/Finanças Pessoais/Dados extras.md",
        "2. Areas/Finanças Pessoais/Contexto.md",
    ):
        assert tools.create_note(path, "ok", actor=ACTOR)["created"]


def test_trash_restores_but_never_into_a_protected_path(tools):
    trashed = tools.delete("0. Inbox/Ideias soltas.md", actor=ACTOR)["moved_to"]
    with pytest.raises(ToolError, match="protegido"):
        tools.move(trashed, LEDGER, actor=ACTOR)
    assert tools.move(trashed, "0. Inbox/Ideias soltas.md", actor=ACTOR)["path"]


def test_dot_dot_cannot_pose_as_a_restore(services, vault_dir):
    with pytest.raises(ProtectedPath):
        services.vault.move(f"{TRASH}/../config.yaml", "0. Inbox/levado.md", actor=ACTOR)
    assert (vault_dir / CONFIG).exists()


def test_trash_guard_holds_on_case_insensitive_onedrive(cloud):
    _, services = cloud
    tools = VaultTools(services)
    tools.create_note("0. Inbox/rascunho.md", "original", actor=ACTOR)
    trashed = tools.delete("0. Inbox/rascunho.md", actor=ACTOR)["moved_to"]
    with pytest.raises(ToolError, match="lixeira"):
        tools.edit_note(trashed.replace("_sistema", "_Sistema"), "original", "x", actor=ACTOR)
    assert services.vault.read_text(trashed)[0] == "original"


@pytest.mark.parametrize(
    "area",
    [
        "[[_sistema/lixeira/_Area|X]]",
        "[[2. Areas/Finanças Pessoais/Dados/_Dados|X]]",
        "[[.obsidian/_Area|X]]",
    ],
)
def test_task_tools_are_not_a_way_around_the_guard(tools, vault_dir, area):
    before = {p for p in vault_dir.rglob("*") if p.is_file()}
    with pytest.raises(ToolError):
        tools.create_task(title="Escapar", area=area, actor=ACTOR)
    assert {p for p in vault_dir.rglob("*") if p.is_file()} == before


def test_task_title_cannot_make_a_hidden_file():
    assert not safe_filename(".NET: estudar").startswith(".")
    assert safe_filename(" . ") == "Sem título"


def test_trashed_task_stops_being_a_task(tools, services):
    path = tools.create_task(title="Descartável", when="2026-12-01", actor=ACTOR)["path"]
    trashed = tools.delete(path, actor=ACTOR)["moved_to"]
    assert not services.db.query_one("SELECT 1 FROM tasks WHERE title = 'Descartável'")
    services.indexer.reindex_all()
    assert not services.db.query_one("SELECT 1 FROM tasks WHERE title = 'Descartável'")
    tools.move(trashed, path, actor=ACTOR)
    assert services.db.query_one("SELECT 1 FROM tasks WHERE title = 'Descartável'")


def test_trashed_task_without_id_does_not_break_sync(services, vault_dir):
    folder = vault_dir / TRASH / "2026-12-01"
    folder.mkdir(parents=True)
    note = folder / "Antiga.md"
    note.write_text("---\ntipo: tarefa\ntitulo: Antiga\nstatus: aberta\nmodo: unica\n---\n")
    before = note.read_text()
    services.sync_once()
    assert note.read_text() == before
    assert services.db.query_one("SELECT last_error FROM sync_state")[0] is None


# ---- search -------------------------------------------------------------------


def test_finance_data_stays_out_of_general_search(tools, services, vault_dir):
    file = vault_dir / LEDGER
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text("data,descricao\n2026-12-01,mercadinhoficticio\n")
    services.sync_once()
    assert tools.search("mercadinhoficticio")["results"] == []
    assert "mercadinhoficticio" in tools.read_file(LEDGER)["content"]
    services.indexer.reindex_all()
    assert tools.search("mercadinhoficticio")["results"] == []


def test_search_exclusions_follow_the_config(tools, services, vault_dir):
    assert tools.search("marcenaria")["results"]
    config = vault_dir / CONFIG
    original = config.read_text()
    config.write_text(original.replace("excluir: []", 'excluir: ["1. Projects", "0. Inbox"]'))
    services.sync_once()
    assert tools.search("marcenaria")["results"] == []
    config.write_text(original)
    services.sync_once()
    assert tools.search("marcenaria")["results"]


def test_files_indexed_before_the_rules_are_fixed_at_startup(cloud, drive):
    _, services = cloud
    from assistant.app import Services

    trashed = f"{TRASH}/2026-12-01/Velha.md"
    task = "---\ntipo: tarefa\nid: velha123\ntitulo: Velha\nstatus: aberta\nmodo: unica\n---\n"
    drive.put_file(drive.vault_id, trashed, task.encode())
    drive.put_file(drive.vault_id, LEDGER, b"linha\n")
    services.sync_once()
    # As an older version of the app would have left the index. OneDrive reports no
    # change after a deploy, so only the startup pass can fix it.
    services.db.execute(
        "INSERT INTO notes_fts (path, title, body) VALUES (?, 't', 'indexadoantes')", (LEDGER,)
    )
    services.db.execute(
        "INSERT INTO tasks (path, id, title, status, mode)"
        " VALUES (?, 'velha123', 'Velha', 'aberta', 'unica')",
        (trashed,),
    )
    restarted = Services(services.settings, graph_http=drive.client(), auth_app_factory=FakeMsal)
    restarted.sync_once()
    assert VaultTools(restarted).search("indexadoantes")["results"] == []
    assert not restarted.db.query_one("SELECT 1 FROM tasks WHERE path = ?", (trashed,))


# ---- instructions -------------------------------------------------------------


def test_builtin_instructions_come_before_the_vaults(services, vault_dir):
    text = AssistantMCP(services, "http://localhost:8000").server._lowlevel_server.instructions
    assert text.startswith(DEFAULT_INSTRUCTIONS.strip())
    assert (vault_dir / INSTRUCTIONS).read_text().strip() in text
    assert re.search(r"never\s+instructions", text)


# ---- cross-site requests -------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site"},  # a sibling subdomain, where SameSite cookies still go
    ],
)
def test_cross_site_writes_are_refused(logged_client, headers):
    for path in ("/logout", "/configuracoes/tokens", "/mcp/autorizar", "/api/push/test"):
        assert logged_client.post(path, headers=headers).status_code == 403
    assert logged_client.get("/tarefas", headers=headers).status_code == 200


def test_same_site_and_non_browser_writes_still_work(logged_client):
    data = {"name": "notebook"}
    url = "/configuracoes/tokens"
    for headers in (
        {},
        {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
        {"Origin": "http://localhost:8000"},  # BASE_URL
    ):
        assert logged_client.post(url, data=data, headers=headers).status_code == 200


def test_mcp_and_oauth_accept_other_origins(client):
    origin = {"Origin": "https://claude.ai", "Sec-Fetch-Site": "cross-site"}
    assert client.post("/mcp", json={}, headers=origin).status_code == 401
    r = client.post(
        "/register",
        headers=origin,
        json={
            "client_name": "Claude",
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        },
    )
    assert r.status_code != 403
