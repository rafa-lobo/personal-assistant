import pytest

from assistant.config import Settings
from assistant.reminders.push import generate_vapid_keys
from assistant.vault.frontmatter import Document


def test_task_pages_render(logged_client):
    for url in [
        "/tarefas",
        "/tarefas/prazos",
        "/tarefas/lembretes",
        "/tarefas/outras",
        "/tarefas?f=proximas",
        "/tarefas?f=aguardando",
        "/tarefas?f=recorrentes",
        "/tarefas?f=feitas",
        "/tarefas/nova",
        "/t/rg7pl4nt",
        "/t/rg7pl4nt/editar",
        "/t/rg7pl4nt/painel",
        "/t/m4rc3nar",
    ]:
        r = logged_client.get(url)
        assert r.status_code == 200, url
    page = logged_client.get("/t/rg7pl4nt").text
    assert "toda qua, sáb" in page and "Casa" in page
    assert logged_client.get("/t/naoexiste").status_code == 404
    r = logged_client.get("/t/chkmatin", follow_redirects=False)  # routine -> check-in form
    assert r.status_code == 303 and r.headers["location"] == "/checkin?t=matinal"
    assert "Orçamento da marcenaria" in logged_client.get("/tarefas?f=aguardando").text


def test_create_and_edit_task_section_by_section(logged_client, vault_dir):
    script = {"X-Task-Request": "1"}
    r = logged_client.post("/tarefas/nova", data={"titulo": "Limpar a casa"}, headers=script)
    task_id = r.json()["id"]
    path = vault_dir / "0. Inbox/Tarefas/Limpar a casa.md"

    def save(action: str, **data):
        r = logged_client.post(
            f"/t/{task_id}/acao", data={"action": action, **data}, headers=script
        )
        assert r.status_code == 200, r.text

    save("lembrete", data="2026-12-12", hora="")
    save("repeticao", repeticao="semanal", dias=["FR"])
    save("onde", onde="area:[[2. Areas/Casa/_Casa|Casa]]")
    save("insistencia", insistir="2 horas", insistir_max="2")
    fm = Document.parse(path.read_text()).data()
    assert fm["repetir"] == "FREQ=WEEKLY;BYDAY=FR" and fm["modo"] == "recorrente"
    assert fm["insistir"] == "2 horas" and fm["insistir_max"] == 2 and fm["id"] == task_id
    assert fm["area"] == "[[2. Areas/Casa/_Casa|Casa]]"
    assert 'value="FR" checked' in logged_client.get(f"/t/{task_id}/painel").text
    save("lembrete", data="2026-12-12", hora="18:00")
    save("repeticao", repeticao="mensal_ultimo", ultimo_dia="SU")
    save("onde", onde="")
    save("insistencia", insistir="", insistir_max="")
    save("descricao", descricao="Só a cozinha.")
    doc = Document.parse(path.read_text())
    fm = doc.data()
    assert fm["repetir"] == "FREQ=MONTHLY;BYDAY=-1SU" and fm["quando"] == "2026-12-12 18:00"
    assert "area" not in fm and "insistir" not in fm
    assert doc.body.startswith("Só a cozinha.\n\n## Histórico")


def test_form_validation_errors(logged_client):
    script = {"X-Task-Request": "1"}
    r = logged_client.post("/tarefas/nova", data={"titulo": " "}, headers=script)
    assert r.status_code == 422 and "nforme o título" in r.json()["message"]
    r = logged_client.post(
        "/t/rg7pl4nt/acao", data={"action": "repeticao", "repeticao": "semanal"}, headers=script
    )
    assert r.status_code == 422 and "scolha pelo menos um dia" in r.json()["message"]


def test_script_and_form_actions(logged_client, vault_dir):
    token = logged_client.app.state.tasks.details("l1g4r4st")["token"]
    data = {"action": "complete", "ocorrencia": token}
    script = {"X-Task-Request": "1"}
    r = logged_client.post("/t/l1g4r4st/acao", data=data, headers=script)
    assert r.status_code == 200 and r.json()["message"] == "Concluída"
    r = logged_client.post("/t/l1g4r4st/acao", data=data, headers=script)
    assert "já está" in r.json()["message"]  # said, not an exception
    r = logged_client.post(
        "/t/rg7pl4nt/acao",
        data={"action": "cancel", "motivo": "vendi as plantas"},
        follow_redirects=False,
    )
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    fm = Document.parse(
        (vault_dir / "2. Areas/Casa/Tarefas/Regar as plantas.md").read_text()
    ).data()
    assert fm["status"] == "cancelada"


def test_api_action_from_notification(logged_client, vault_dir, clock):
    svc = logged_client.app.state.services
    clock.set(2026, 12, 20, 10, 0)
    clock.install(svc)

    def act(action: str):
        due = svc.db.query_one("SELECT due_at FROM tasks WHERE id = 'm4rc3nar'")["due_at"]
        body = {"action": action, "occurrence": due}
        return logged_client.post("/api/tasks/m4rc3nar/action", json=body)

    r = act("still_waiting")
    assert r.status_code == 200 and r.json()["ok"]
    r = act("resolved")
    assert r.json()["ok"]
    fm = Document.parse(
        (
            vault_dir / "1. Projects/Reforma da cozinha/Tarefas/Orçamento da marcenaria.md"
        ).read_text()
    ).data()
    assert fm["status"] == "feita"
    assert act("x").status_code == 400


def test_api_requires_session(client):
    assert client.post("/api/tasks/m4rc3nar/action", json={"action": "done"}).status_code == 401
    assert client.post("/api/push/test").status_code == 401


def test_pwa_files(client):
    sw = client.get("/sw.js")
    assert sw.status_code == 200 and "notificationclick" in sw.text
    assert sw.headers["service-worker-allowed"] == "/"
    assert "__VERSION__" not in sw.text and 'const CACHE = "assistente-' in sw.text
    manifest = client.get("/manifest.webmanifest").json()
    assert manifest["display"] == "standalone" and manifest["lang"] == "pt-BR"
    for icon in manifest["icons"]:
        assert client.get(icon["src"]).status_code == 200


@pytest.fixture
def push_client(tmp_path, vault_dir, monkeypatch):
    from fastapi.testclient import TestClient

    from assistant.app import create_app

    public, private = generate_vapid_keys()
    settings = Settings(
        _env_file=None,
        storage="local",
        local_vault_path=vault_dir,
        data_dir=tmp_path / "d",
        dev_mode=True,
        vapid_public_key=public,
        vapid_private_key=private,
        vapid_subject="mailto:owner@example.com",
    )
    calls = []
    monkeypatch.setattr("assistant.reminders.push.webpush", lambda **kw: calls.append(kw))
    with TestClient(create_app(settings, background_jobs=False)) as c:
        c.post("/login/dev")
        yield c, calls, public


def test_push_subscribe_and_test(push_client):
    client, calls, public = push_client
    assert client.get("/api/push/key").json()["key"] == public
    r = client.post("/api/push/test")
    assert r.status_code == 400 and "Nenhum aparelho" in r.json()["message"]
    sub = {
        "endpoint": "https://push.example/abc",
        "keys": {"p256dh": "k", "auth": "a"},
        "device": "Pixel",
    }
    assert client.post("/api/push/subscribe", json=sub).json()["ok"]
    r = client.post("/api/push/test")
    assert r.status_code == 200 and len(calls) == 1
    assert calls[0]["vapid_claims"] == {"sub": "mailto:owner@example.com"}
    assert "Pixel" in client.get("/configuracoes").text
    client.post("/api/push/unsubscribe", json={"endpoint": sub["endpoint"]})
    assert client.post("/api/push/test").status_code == 400


def test_expired_subscription_is_removed(push_client, monkeypatch):
    from pywebpush import WebPushException

    client, calls, _ = push_client

    class Gone:
        status_code = 410

    def boom(**kw):
        raise WebPushException("gone", response=Gone())

    monkeypatch.setattr("assistant.reminders.push.webpush", boom)
    client.post(
        "/api/push/subscribe",
        json={"endpoint": "https://e/1", "keys": {"p256dh": "k", "auth": "a"}},
    )
    assert client.post("/api/push/test").status_code == 400
    assert "Pixel" not in client.get("/configuracoes").text
    assert "Aparelhos com notificações" not in client.get("/configuracoes").text


def test_dev_login_code(tmp_path, vault_dir):
    from fastapi.testclient import TestClient

    from assistant.app import create_app

    settings = Settings(
        _env_file=None,
        storage="local",
        local_vault_path=vault_dir,
        data_dir=tmp_path / "d",
        dev_mode=True,
        dev_login_code="s3gredo",
    )
    with TestClient(create_app(settings, background_jobs=False)) as c:
        assert 'name="code"' in c.get("/login").text
        assert c.post("/login/dev", data={"code": "errado"}).status_code == 403
        assert c.get("/", follow_redirects=False).status_code == 303
        c.post("/login/dev", data={"code": "s3gredo"})
        assert c.get("/", follow_redirects=False).status_code == 200
