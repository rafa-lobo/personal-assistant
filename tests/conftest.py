import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from assistant.app import Services, create_app
from assistant.config import Settings

EXAMPLE_VAULT = Path(__file__).resolve().parent.parent / "example" / "vault"
CHECKINS = "2. Areas/Hábitos/Check-ins"


@pytest.fixture
def vault_dir(tmp_path: Path) -> Path:
    dest = tmp_path / "vault"
    shutil.copytree(EXAMPLE_VAULT, dest)
    return dest


@pytest.fixture
def settings(tmp_path: Path, vault_dir: Path) -> Settings:
    return Settings(
        _env_file=None,
        storage="local",
        local_vault_path=vault_dir,
        data_dir=tmp_path / "data",
        dev_mode=True,
    )


@pytest.fixture
def services(settings: Settings, monkeypatch) -> Services:
    for key in list(__import__("os").environ):
        if key.startswith("ASSISTANT_CONFIG__"):
            monkeypatch.delenv(key)
    svc = Services(settings)
    svc.sync_once()
    return svc


@pytest.fixture
def client(settings: Settings) -> TestClient:
    app = create_app(settings, background_jobs=False)
    with TestClient(app) as c:
        yield c


@pytest.fixture
def logged_client(client: TestClient) -> TestClient:
    r = client.post("/login/dev", follow_redirects=False)
    assert r.status_code == 303
    return client
