"""The app on OneDrive end to end: Microsoft sign-in (msal replaced by a fake),
choosing the vault folder, syncing and writing back through Graph (fake drive)."""

from __future__ import annotations

import re

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from assistant.app import Services, create_app
from assistant.config import Settings

from .fake_graph import FakeDrive
from .test_onedrive import upload_example

BASE = "https://app.exemplo"
OWNER = "owner@example.com"
OTHER = "other@example.com"


class FakeMsal:
    """Stands in for msal.ConfidentialClientApplication. The auth code is the e-mail."""

    accounts: list[dict] = []
    revoked = False

    def __init__(self, cache):
        self.cache = cache

    def initiate_auth_code_flow(self, scopes, redirect_uri, prompt=None):
        assert redirect_uri == f"{BASE}/auth/callback"
        state = f"st{len(FakeMsal.accounts)}-{id(self)}"
        return {"state": state, "auth_uri": f"https://login.fake/authorize?state={state}"}

    def acquire_token_by_auth_code_flow(self, flow, params):
        if params.get("state") != flow["state"]:
            raise ValueError("state mismatch")
        email = params["code"]
        FakeMsal.accounts.append({"username": email})
        return {
            "access_token": "tok",
            "id_token_claims": {
                "preferred_username": email,
                "name": email.split("@")[0],
                "oid": email,
            },
        }

    def get_accounts(self):
        return list(FakeMsal.accounts)

    def acquire_token_silent(self, scopes, account, force_refresh=False):
        return None if FakeMsal.revoked else {"access_token": "tok"}


@pytest.fixture(autouse=True)
def _reset_fake_msal():
    FakeMsal.accounts, FakeMsal.revoked = [], False


@pytest.fixture
def drive() -> FakeDrive:
    d = FakeDrive(page_size=50)
    docs = d.add_folder("Documentos")
    vault = d.add_folder("Vault", docs.id)
    d.docs_id, d.vault_id = docs.id, vault.id
    upload_example(d, vault.id)
    return d


def make_client(tmp_path, drive, monkeypatch, **overrides):
    for key in list(__import__("os").environ):
        if key.startswith("ASSISTANT_CONFIG__"):
            monkeypatch.delenv(key)
    values = dict(
        _env_file=None,
        base_url=BASE,
        storage="onedrive",
        data_dir=tmp_path / "data",
        session_secret="s",
        ms_client_id="cid",
        ms_client_secret="secret",
        encryption_key=Fernet.generate_key().decode(),
        allowed_users=f"{OWNER}, {OTHER}",
    )
    values.update(overrides)
    settings = Settings(**values)
    services = Services(settings, graph_http=drive.client(), auth_app_factory=FakeMsal)
    app = create_app(settings, background_jobs=False, services=services)
    return TestClient(app, base_url=BASE), services


def sign_in(client: TestClient, email: str):
    r = client.get("/auth/login", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("https://login.fake/")
    state = re.search(r"state=([^&]+)", r.headers["location"]).group(1)
    return client.get(f"/auth/callback?code={email}&state={state}", follow_redirects=False)


def test_sign_in_choose_folder_sync_and_write(tmp_path, drive, monkeypatch):
    client, services = make_client(tmp_path, drive, monkeypatch)
    with client:
        assert client.get("/", follow_redirects=False).headers["location"] == "/login"
        assert "Entrar com Microsoft" in client.get("/login").text

        r = sign_in(client, "stranger@example.com")
        assert r.status_code == 403 and "não tem acesso" in r.text
        assert services.auth.owner_email() is None

        assert sign_in(client, OWNER).status_code == 303
        assert services.auth.owner_email() == OWNER
        # Signed in, but no vault folder yet: every page leads to the picker.
        assert client.get("/", follow_redirects=False).headers["location"] == "/configurar"
        body = {"date": "2026-12-10", "kind": "matinal", "answers": {}}
        assert client.post("/api/checkin", json=body).status_code == 503
        page = client.get("/configurar").text
        assert "Documentos" in page and "Usar esta pasta" not in page  # root is not selectable
        page = client.get(f"/configurar?pasta={drive.docs_id}").text
        assert "📁 Vault" in page
        page = client.get(f"/configurar?pasta={drive.vault_id}").text
        assert "Usar esta pasta" in page and "Documentos/Vault" in page

        r = client.post(
            "/configurar/vault", data={"item_id": drive.vault_id}, follow_redirects=False
        )
        assert r.status_code == 303
        services.sync_once()  # waits for the background first sync, then finds nothing new
        assert services.storage.location().path == "Documentos/Vault"
        counts = services.indexer.counts()
        assert counts["checkins"] > 50 and counts["tasks"] >= 5

        home = client.get("/")
        assert home.status_code == 200 and "Check-in matinal" in home.text
        assert "Documentos/Vault" in client.get("/configuracoes").text

        day = "2026-12-10"
        r = client.post(
            "/api/checkin",
            json={
                "date": day,
                "kind": "matinal",
                "answers": {"modo": "trabalho", "sono": 5, "agua": "sim"},
            },
        )
        assert r.status_code == 200, r.text
        written = drive.find(drive.vault_id, f"2. Areas/Hábitos/Check-ins/2026/{day}.md").content
        assert b"sono: 5" in written and b"checkin_matinal_status: completo" in written

        # A task without id gets one, written back to OneDrive.
        task = drive.find(drive.vault_id, "0. Inbox/Tarefas/Renovar documento do carro.md")
        assert b"\nid: " in task.content

        # An edit made in Obsidian on another device arrives on the next sync.
        drive.put_file(drive.vault_id, "0. Inbox/Nova nota.md", b"# Nota nova\n")
        services.sync_once()
        assert services.db.query_one("SELECT 1 FROM files WHERE path = '0. Inbox/Nova nota.md'")


def test_other_allowed_account_cannot_take_over_onedrive(tmp_path, drive, monkeypatch):
    client, services = make_client(tmp_path, drive, monkeypatch)
    with client:
        sign_in(client, OWNER)
        client.cookies.clear()
        assert sign_in(client, OTHER).status_code == 403
        assert services.auth.owner_email() == OWNER
        assert client.get("/configurar", follow_redirects=False).headers["location"] == "/login"
        r = client.post(
            "/configurar/vault", data={"item_id": drive.vault_id}, follow_redirects=False
        )
        assert r.headers["location"] == "/login"
        assert services.storage.location() is None


def test_vault_path_from_env_and_expired_connection(tmp_path, drive, monkeypatch):
    client, services = make_client(
        tmp_path, drive, monkeypatch, onedrive_vault_path="Documentos/Vault"
    )
    with client:
        sign_in(client, OWNER)
        services.sync_once()
        assert services.storage.location().path == "Documentos/Vault"
        assert client.get("/").status_code == 200
        assert "ONEDRIVE_VAULT_PATH" in client.get("/configuracoes").text

        FakeMsal.revoked = True
        services.sync_once()
        home = client.get("/").text
        assert "expirou" in home and "Entrar de novo" in home
        FakeMsal.revoked = False
        sign_in(client, OWNER)
        assert services.connection_problem is None


def test_tokens_are_stored_encrypted(tmp_path, drive, monkeypatch):
    client, services = make_client(tmp_path, drive, monkeypatch)
    with client:
        sign_in(client, OWNER)
        blob = services.db.query_one("SELECT cache_encrypted FROM oauth_tokens")["cache_encrypted"]
        assert blob.startswith(b"gAAAA")  # Fernet token, not readable JSON


def test_settings_require_microsoft_outside_dev(tmp_path):
    with pytest.raises(ValueError, match="MS_CLIENT_ID"):
        Settings(_env_file=None, storage="onedrive", session_secret="s", data_dir=tmp_path)
    with pytest.raises(ValueError, match="ENCRYPTION_KEY"):
        Settings(
            _env_file=None,
            storage="onedrive",
            session_secret="s",
            ms_client_id="c",
            ms_client_secret="s",
            allowed_users="owner@example.com",
            encryption_key="not-a-key",
        )


def test_data_dir_must_be_on_the_railway_volume(tmp_path, monkeypatch):
    monkeypatch.setenv("RAILWAY_VOLUME_MOUNT_PATH", str(tmp_path / "vol"))
    common = dict(_env_file=None, storage="local", local_vault_path=tmp_path, dev_mode=True)
    with pytest.raises(ValueError, match="outside the Railway volume"):
        Settings(data_dir=tmp_path / "app" / "data", **common)
    Settings(data_dir=tmp_path / "vol", **common)
