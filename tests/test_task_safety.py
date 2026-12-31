"""Writing a task never loses data, and only touches the reminders it is about. Invented data."""

from __future__ import annotations

import datetime as dt
import re
import threading
from html import unescape
from zoneinfo import ZoneInfo

import pytest

from assistant.reminders.engine import ReminderEngine
from assistant.storage.base import VersionConflict
from assistant.tasks.durations import Duration, DurationError
from assistant.tasks.model import TaskValidator
from assistant.tasks.service import TaskError, history_entries
from assistant.vault.frontmatter import Document, parse_yaml

TZ = ZoneInfo("America/Sao_Paulo")
INBOX = "0. Inbox/Tarefas"


class Sender:
    enabled = True

    def has_devices(self):
        return True

    def send(self, payload):
        return "ok"


@pytest.fixture
def svc(services, clock):
    clock.install(services)
    return services


@pytest.fixture
def engine(svc):
    svc.db.execute("UPDATE finance_transactions SET state = 'confirmada'")
    svc.db.execute("UPDATE tasks SET status = 'feita'")
    return ReminderEngine(svc.db, svc.runtime, Sender(), svc.checkins)


def at(hour: int) -> dt.datetime:
    return dt.datetime(2027, 1, 5, hour, 0, tzinfo=TZ)


def frontmatter(vault_dir, path) -> dict:
    return Document.parse((vault_dir / path).read_text()).data()


def test_yaml_parsing_does_not_mix_files_across_threads():
    wrong: list[object] = []

    def work(n: int) -> None:
        source = "\n".join(f"k{n}_{i}: v{n}" for i in range(25))
        expected = {f"k{n}_{i}": f"v{n}" for i in range(25)}
        for _ in range(80):
            try:
                if parse_yaml(source) != expected:
                    wrong.append("data of another document")
            except Exception as exc:
                wrong.append(type(exc).__name__)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert wrong == []


def test_parallel_edits_are_all_saved(svc, vault_dir):
    task = svc.tasks.create("Paralela", actor="t")
    failed: list[str] = []

    def edit(n: int) -> None:
        try:
            svc.tasks.update(task.task_id, {f"campo{n}": n}, actor="t")
        except Exception as exc:
            failed.append(type(exc).__name__)

    threads = [threading.Thread(target=edit, args=(n,)) for n in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    saved = frontmatter(vault_dir, task.path)
    assert failed == [] and all(saved[f"campo{n}"] == n for n in range(12))


def test_parallel_creation_with_one_title_makes_separate_files(svc):
    made, failed = [], []

    def create() -> None:
        try:
            made.append(svc.tasks.create("Mesmo nome", actor="t").path)
        except Exception as exc:
            failed.append(type(exc).__name__)

    threads = [threading.Thread(target=create) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert failed == [] and len(set(made)) == 6


@pytest.mark.parametrize(
    "fields",
    [{"titulo": "Outro nome"}, {"categoria": "importante"}, {"area": "[[Casa]]"}],
)
def test_an_edit_unrelated_to_the_reminder_keeps_it_nagging(svc, engine, fields):
    task = svc.tasks.create("Insiste", actor="t", when="2027-01-05 10:00", nag_every="1 hora")
    assert len(engine.run(at(10))) == 1
    svc.tasks.update(task.task_id, fields, actor="t")
    assert len(engine.run(at(11))) == 1
    assert len(engine.run(at(12))) == 1


def test_changing_how_often_it_nags_does_not_end_the_occurrence(svc, engine):
    task = svc.tasks.create("Insiste", actor="t", when="2027-01-05 10:00", nag_every="3 horas")
    assert len(engine.run(at(10))) == 1
    svc.tasks.update(task.task_id, {"insistir": "1 hora"}, actor="t")
    assert len(engine.run(at(11))) == 1


def test_moving_the_reminder_ends_the_old_occurrence(svc, engine):
    task = svc.tasks.create("Muda", actor="t", when="2027-01-05 10:00")
    engine.run(at(10))
    svc.tasks.update(task.task_id, {"quando": "2027-01-05 15:00"}, actor="t")
    row = svc.db.query_one("SELECT resolution FROM reminder_occurrences")
    assert row["resolution"] == "alterada"
    assert len(engine.run(at(15))) == 1


def test_an_edit_that_changes_nothing_writes_nothing(svc, vault_dir):
    task = svc.tasks.create("Igual", actor="t", when="2027-01-09")
    before = (vault_dir / task.path).read_bytes()
    svc.tasks.update(task.task_id, {"titulo": "Igual", "quando": "2027-01-09"}, actor="t")
    assert (vault_dir / task.path).read_bytes() == before


def test_notification_names_its_occurrence_and_a_stale_one_changes_nothing(svc, engine, clock):
    task = svc.tasks.create("Diária", actor="t", repeat="FREQ=DAILY", when="2027-01-05 09:00")
    payload = engine.run(at(9))[0]
    assert payload["occurrence"] == "2027-01-05 09:00"
    svc.tasks.apply_action(task.task_id, "done", occurrence=payload["occurrence"], actor="app")
    clock.set(2027, 1, 6, 9, 30)
    for action in ("done", "snooze1h"):
        with pytest.raises(TaskError, match="outra ocorrência"):
            svc.tasks.apply_action(
                task.task_id, action, occurrence=payload["occurrence"], actor="app"
            )
    row = svc.db.query_one("SELECT when_value FROM tasks WHERE id = ?", (task.task_id,))
    assert row["when_value"] == "2027-01-06 09:00"


def test_the_api_refuses_an_action_without_an_occurrence(logged_client, vault_dir):
    path = vault_dir / INBOX / "Ligar para a assistência técnica.md"
    before = path.read_bytes()
    r = logged_client.post("/api/tasks/l1g4r4st/action", json={"action": "done"})
    assert r.status_code == 400 and path.read_bytes() == before


def test_a_note_cannot_add_lines_to_the_history(svc, vault_dir):
    task = svc.tasks.create("Histórico", actor="t", planned_days=[])
    svc.tasks.complete(task.task_id, "ok\n## Outra\n- 2026-01-01 00:00: falsa", actor="t")
    body = Document.parse((vault_dir / task.path).read_text()).body
    assert "\n## Outra" not in body and len(history_entries(body)) == 2


@pytest.mark.parametrize("key", ["status: feita\nx", "'status'", "status ", " status", "a:b"])
def test_a_field_name_cannot_smuggle_frontmatter(svc, vault_dir, key):
    task = svc.tasks.create("Campos", actor="t")
    before = (vault_dir / task.path).read_bytes()
    with pytest.raises(TaskError):
        svc.tasks.update(task.task_id, {key: "feita"}, actor="t")
    assert (vault_dir / task.path).read_bytes() == before


def test_a_list_where_text_is_expected_is_an_error_not_a_crash(svc):
    with pytest.raises(TaskError):
        svc.tasks.update("l1g4r4st", {"titulo": ["a", "b"]}, actor="t")


def test_a_long_title_gets_a_file_name_that_fits(svc, vault_dir):
    title = "Estudar a seção çãõ " * 22
    first = svc.tasks.create(title, actor="t")
    second = svc.tasks.create(title, actor="t")
    assert first.path != second.path
    for task in (first, second):
        assert len(task.path.rsplit("/", 1)[1].encode()) <= 200
        assert frontmatter(vault_dir, task.path)["titulo"] == title.strip()


def test_a_repetition_that_never_advances_is_invalid():
    for rule in ("FREQ=DAILY;INTERVAL=0", "FREQ=DAILY;interval=-1", "FREQ=WEEKLY; INTERVAL=00"):
        fm = {"tipo": "tarefa", "titulo": "T", "status": "aberta", "modo": "recorrente"}
        task, errors = TaskValidator().validate("x.md", {**fm, "repetir": rule})
        assert task is None and "repetição inválida" in " ".join(errors), rule


def test_a_huge_duration_is_refused_before_writing(svc, vault_dir):
    with pytest.raises(DurationError):
        Duration.parse("99999 anos")
    assert Duration.parse("100 anos").amount == 100
    path = vault_dir / INBOX / "Ligar para a assistência técnica.md"
    before = path.read_bytes()
    with pytest.raises(TaskError):
        svc.tasks.mark_waiting("l1g4r4st", "99999 anos", actor="t")
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "lines",
    [
        "aguardando_desde: 2026-12-01\ncobrar_em: 99999 anos\n",
        "aguardando_desde: 9999-12-20\ncobrar_em: 1 mês\n",
    ],
)
def test_one_bad_task_does_not_break_the_sync(svc, vault_dir, lines):
    inbox = vault_dir / INBOX
    (inbox / "aaa.md").write_text(
        f"---\ntipo: tarefa\nid: overf001\ntitulo: O\nstatus: aguardando\nmodo: unica\n{lines}---\n"
    )
    (inbox / "zzz.md").write_text(
        "---\ntipo: tarefa\nid: vizin001\ntitulo: Z\nstatus: aberta\nmodo: unica\n---\n"
    )
    svc.sync_once()
    assert svc.db.query_one("SELECT last_error FROM sync_state")["last_error"] is None
    assert svc.db.query_one("SELECT 1 FROM tasks WHERE id = 'vizin001'")
    assert svc.db.query_one("SELECT 1 FROM problems WHERE path LIKE '%aaa.md'")


SECTIONS = ("titulo", "lembrete", "repeticao", "insistencia", "descricao")


def as_the_browser_sends(html: str, section: str) -> dict:
    """One section's values, as a browser submits them when nothing is touched."""
    data: dict = {}
    marker = f'data-key="{section}"'
    start = re.search(rf"<form [^>]*{marker}", html)
    if not start:
        return {}
    form = html[start.start() :]
    form = form[: form.index("</form>")]
    for tag in re.findall(r"<input [^>]*>", form):
        name = re.search(r'name="([^"]+)"', tag)
        unchecked = ('type="checkbox"' in tag or 'type="radio"' in tag) and " checked" not in tag
        if not name or unchecked:
            continue
        value = re.search(r'value="([^"]*)"', tag)
        value = unescape(value.group(1)) if value else ""
        if 'type="time"' in tag and not re.fullmatch(r"\d\d:\d\d", value):
            value = ""
        if 'type="checkbox"' in tag:
            data.setdefault(name.group(1), []).append(value)
        else:
            data[name.group(1)] = value
    for name, inner in re.findall(r'<textarea name="([^"]+)"[^>]*>(.*?)</textarea>', form, re.S):
        data[name] = unescape(inner).replace("\n", "\r\n")
    return data


@pytest.mark.parametrize(
    "lines",
    [
        'modo: unica\nquando: "2027-01-09 9:05"\ninsistir: 45 minutos\n',
        "modo: unica\nquando: 2027-01-09\nlembrar: '18:30' # fim do dia\n",
        "modo: recorrente\nquando: 2027-01-09\nintervalo_apos_conclusao: 3 horas\n",
        "modo: recorrente\nquando: 2027-01-09\nrepetir: FREQ=WEEKLY;BYDAY=SA,WE\n",
        "modo: recorrente\nquando: 2027-01-09\nrepetir: 'RRULE:FREQ=DAILY'\n",
        'modo: unica\narea: "[[Casa]]"\nprojeto: "[[Reforma]]"\n',
    ],
)
def test_saving_an_untouched_form_changes_no_byte(logged_client, vault_dir, lines):
    path = vault_dir / INBOX / "Feita à mão.md"
    original = (
        f"---\ntipo: tarefa\nid: amao0001\ntitulo: Feita à mão # minha\nstatus: aberta\n{lines}"
        "---\n\n  Texto livre\ncom duas linhas.\n"
    )
    path.write_text(original)
    logged_client.app.state.services.sync_once()
    html = logged_client.get("/t/amao0001").text
    for section in SECTIONS:
        data = as_the_browser_sends(html, section)
        if not data:
            continue
        r = logged_client.post("/t/amao0001/acao", data=data, follow_redirects=False)
        assert r.status_code == 303 and "erro=" not in r.headers["location"], section
        assert path.read_text() == original, section


def test_editing_one_field_leaves_the_others_alone(logged_client, vault_dir):
    path = vault_dir / INBOX / "Feita à mão.md"
    path.write_text(
        "---\ntipo: tarefa\nid: amao0001\ntitulo: Antes\nstatus: aberta\nmodo: unica\n"
        'quando: "2027-01-09 9:05"\ninsistir: 45 minutos\n---\nTexto.\n'
    )
    logged_client.app.state.services.sync_once()
    data = as_the_browser_sends(logged_client.get("/t/amao0001").text, "titulo")
    r = logged_client.post("/t/amao0001/acao", data={**data, "titulo": "Depois"})
    assert r.status_code == 200
    text = path.read_text()
    assert "titulo: Depois" in text
    assert 'quando: "2027-01-09 9:05"\ninsistir: 45 minutos\n' in text


def test_a_new_task_does_not_schedule_a_notification(logged_client):
    svc = logged_client.app.state.services
    logged_client.post("/tarefas/nova", data={"titulo": "Sem aviso"})
    row = svc.db.query_one("SELECT when_value, due_at FROM tasks WHERE title = 'Sem aviso'")
    assert tuple(row) == (None, None)


def test_a_write_conflict_is_shown_instead_of_a_server_error(logged_client, monkeypatch):
    storage = logged_client.app.state.services.storage

    def conflict(*args, **kwargs):
        raise VersionConflict("mudou")

    monkeypatch.setattr(storage, "write", conflict)
    token = logged_client.app.state.tasks.details("l1g4r4st")["token"]
    data = {"action": "complete", "ocorrencia": token}
    r = logged_client.post("/t/l1g4r4st/acao", data=data, headers={"X-Task-Request": "1"})
    assert r.status_code < 500 and "tente de novo" in r.text


@pytest.mark.parametrize("line", ["insistir_max: 99999999999999999999", "anexo: !!binary aGk="])
def test_odd_values_typed_by_hand_do_not_break_the_sync(svc, vault_dir, line):
    (vault_dir / INBOX / "Estranha.md").write_text(
        f"---\ntipo: tarefa\ntitulo: E\nstatus: aberta\nmodo: unica\n{line}\n---\n"
    )
    svc.sync_once()
    assert svc.db.query_one("SELECT last_error FROM sync_state")["last_error"] is None
