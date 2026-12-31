import datetime as dt
import shutil
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from assistant.app import Services, create_app
from assistant.config import Settings

EXAMPLE_VAULT = Path(__file__).resolve().parent.parent / "example" / "vault"
CHECKINS = "2. Areas/Hábitos/Check-ins"


class Clock:
    """The vault's local time, held still. `set` moves it."""

    def __init__(self, now: dt.datetime):
        self.value = now

    def set(self, *parts: int) -> None:
        self.value = dt.datetime(*parts)

    def install(self, services: Services) -> None:
        services.tasks.now = lambda: self.value
        services.checkins.today = lambda: self.value.date()


@pytest.fixture
def clock() -> Clock:
    return Clock(dt.datetime(2027, 1, 5, 8, 0))  # a Tuesday


@pytest.fixture(autouse=True)
def no_real_bank_api(monkeypatch):
    """A developer's .env may hold real Pluggy keys: tests must never reach the real API."""
    real = httpx.HTTPTransport.handle_request

    def guarded(self, request):
        if request.url.host.endswith("pluggy.ai"):
            raise AssertionError("tests must use a fake Pluggy")
        return real(self, request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guarded)
    for key in ("PLUGGY_CLIENT_ID", "PLUGGY_CLIENT_SECRET", "PLUGGY_ITEM_IDS"):
        monkeypatch.delenv(key, raising=False)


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
