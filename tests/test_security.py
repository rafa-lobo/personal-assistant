"""Access control and write protection: who gets in, and what can be written."""

from __future__ import annotations

import pytest

from .test_mcp_server import rpc
from .test_onedrive_app import OTHER, OWNER, FakeMsal, make_client, sign_in
from .test_onedrive_app import drive as drive  # fixture


@pytest.fixture(autouse=True)
def _reset_fake_msal():
    FakeMsal.accounts, FakeMsal.revoked = [], False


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
