"""The planning index: upgrade, restart, reindex and grouping. Invented data."""

from __future__ import annotations

import datetime as dt
import shutil

import pytest

from assistant import db as database
from assistant.app import Services
from assistant.db import Database
from assistant.reminders.engine import ReminderEngine
from assistant.tasks import board

from .test_onedrive_app import OWNER, FakeMsal, make_client, sign_in
from .test_onedrive_app import drive as drive  # fixture

TODAY = dt.date(2027, 1, 5)
YESTERDAY, TOMORROW = "2027-01-04", "2027-01-06"
NOTE = """\
---
tipo: tarefa
id: curso123
titulo: Estudar a seção 3
status: aberta
modo: unica
categoria: prioritario
prazo: 2027-01-08
planejamentos:
  - id: curso123-plano001
    dia: 2027-01-05
    status: planejado
  - id: curso123-plano002
    dia: 2027-01-06
    status: concluido
---
"""


def write(vault_dir, text: str, name: str = "Curso") -> str:
    path = f"0. Inbox/Tarefas/{name}.md"
    (vault_dir / path).write_text(text, encoding="utf-8")
    return path


def test_planning_is_indexed_and_is_no_reminder(services, vault_dir):
    write(vault_dir, NOTE)
    services.sync_once()
    row = services.tasks.rows("t.id = ?", ("curso123",))[0]
    assert (row["category"], row["deadline"]) == ("prioritario", "2027-01-08")
    assert [(p["day"], p["status"]) for p in row["plans"]] == [
        ("2027-01-05", "planejado"),
        ("2027-01-06", "concluido"),
    ]
    assert row["due_at"] is None


def test_plans_leave_the_index_with_their_file(services, vault_dir):
    path = write(vault_dir, NOTE)
    services.sync_once()
    services.vault.trash(path, actor="t")
    assert services.db.query("SELECT * FROM task_plans WHERE path = ?", (path,)) == []


def test_reindex_rebuilds_plans_and_keeps_reminder_state(services, vault_dir):
    write(vault_dir, NOTE)
    services.sync_once()
    engine = ReminderEngine(services.db, services.runtime, None, services.checkins)
    engine._occurrence("l1g4r4st", dt.datetime(2026, 12, 11, 14))
    services.db.execute("UPDATE reminder_occurrences SET attempts = 2")
    in_order = "SELECT * FROM task_plans ORDER BY path, day"
    plans = [tuple(r) for r in services.db.query(in_order)]
    services.indexer.reindex_all()
    services.indexer.reindex_all()
    assert [tuple(r) for r in services.db.query(in_order)] == plans
    assert services.db.query_one("SELECT attempts FROM reminder_occurrences")["attempts"] == 2


def test_upgrading_a_populated_database(tmp_path, monkeypatch, settings, vault_dir):
    write(vault_dir, NOTE)
    older = tmp_path / "migrations"
    older.mkdir()
    for script in sorted(database.MIGRATIONS_DIR.glob("*.sql")):
        if script.name < "014":
            shutil.copy(script, older)
    current = database.MIGRATIONS_DIR
    monkeypatch.setattr(database, "MIGRATIONS_DIR", older)
    db = Database(settings.db_path)
    db.migrate()
    db.execute(
        "INSERT INTO files (path, version, is_text, size, type) VALUES ('velha.md', 'v', 1, 1, '')"
    )
    db.execute(
        "INSERT INTO tasks (path, id, title, status, mode) VALUES"
        " ('velha.md', 'velha001', 'Velha', 'aberta', 'unica')"
    )
    db.execute(
        "INSERT INTO reminder_occurrences (task_id, due_at, attempts)"
        " VALUES ('velha001', '2027-01-01 09:00', 2)"
    )
    db.close()
    monkeypatch.setattr(database, "MIGRATIONS_DIR", current)
    svc = Services(settings, environ={})
    kept = svc.db.query_one("SELECT category, deadline FROM tasks WHERE id = 'velha001'")
    assert tuple(kept) == ("geral", None)
    svc.sync_once()
    assert svc.db.query_one("SELECT deadline FROM tasks WHERE id = 'curso123'")[0] == "2027-01-08"
    assert svc.db.query_one("SELECT attempts FROM reminder_occurrences")["attempts"] == 2
    assert svc.db.migrate() == []


def test_a_restart_on_onedrive_fills_what_an_older_app_left(tmp_path, drive, monkeypatch):
    FakeMsal.accounts, FakeMsal.revoked = [], False
    client, svc = make_client(tmp_path, drive, monkeypatch)
    with client:
        sign_in(client, OWNER)
        client.post("/configurar/vault", data={"item_id": drive.vault_id}, follow_redirects=False)
        svc.sync_once()
        svc.vault.write_text("0. Inbox/Tarefas/Curso.md", NOTE, None, actor="t", action="test")
        # What an index written before migration 014 looks like.
        svc.db.execute("UPDATE tasks SET category = 'geral', deadline = NULL")
        svc.db.execute("DELETE FROM task_plans")
        svc.db.execute(
            "INSERT INTO task_plans (path, id, day, status)"
            " VALUES ('sumiu.md', 'x', '2027-01-05', 'planejado')"
        )
        again = Services(svc.settings, graph_http=drive.client(), auth_app_factory=FakeMsal)
        again.sync_once()
        row = again.tasks.rows("t.id = ?", ("curso123",))[0]
        assert (row["category"], row["deadline"], len(row["plans"])) == (
            "prioritario",
            "2027-01-08",
            2,
        )
        assert not again.db.query_one("SELECT 1 FROM task_plans WHERE path = 'sumiu.md'")


@pytest.mark.parametrize("item", ["dia: 2027-01-05", "id: null\n    dia: 2027-01-05"])
def test_reindex_reports_a_missing_plan_id_without_rewriting(services, vault_dir, item):
    text = NOTE.replace("id: curso123-plano001\n    dia: 2027-01-05", item)
    path = write(vault_dir, text)
    services.sync_once()
    assert (vault_dir / path).read_text() == text
    row = services.tasks.resolve("curso123")
    assert "planejamentos" in row["invalid_fields"]


def test_a_copy_gets_its_own_task_id_and_keeps_its_plans(services, vault_dir):
    write(vault_dir, NOTE)
    services.sync_once()
    write(vault_dir, NOTE, "Curso (cópia)")
    services.sync_once()
    copies = services.tasks.rows("t.title = ?", ("Estudar a seção 3",))
    assert len({t["id"] for t in copies}) == 2 and [len(t["plans"]) for t in copies] == [2, 2]


def test_changing_the_vault_schema_revalidates_tasks(services, vault_dir):
    write(vault_dir, NOTE)
    services.sync_once()
    schema = vault_dir / "_sistema/tipos/tarefa.json"
    schema.write_text(schema.read_text().replace('"prioritario", ', ""))
    services.sync_once()
    row = services.db.query_one("SELECT invalid_fields FROM tasks WHERE id = 'curso123'")
    assert row["invalid_fields"] == "categoria"


# ---- grouping -------------------------------------------------------------------


def task(title="T", *plans, **fields) -> dict:
    base = {
        "path": f"{title}.md",
        "title": title,
        "status": "aberta",
        "mode": "unica",
        "form": None,
        "category": "geral",
        "deadline": None,
        "invalid_fields": None,
        "created_at": None,
        "last_done": None,
        "due_at": None,
        "plans": [{"id": f"p{n}", "day": d, "status": s} for n, (d, s) in enumerate(plans)],
    }
    return {**base, **fields}


GROUPS = ("late", "planned", "worked", "waiting", "broken", "done")


def group_of(row: dict) -> str | None:
    found = board.today_board([row], TODAY)
    names = [n for n in GROUPS if getattr(found, n)]
    assert len(names) <= 1, "shown twice"
    return names[0] if names else None


P, C, X, W = "planejado", "concluido", "cancelado", "trabalhado"
NOW = TODAY.isoformat()


@pytest.mark.parametrize(
    ("plans", "deadline", "group"),
    [
        ([], None, None),
        ([(NOW, P)], None, "planned"),
        ([(NOW, P)], "2027-01-08", "planned"),
        ([(NOW, P)], "2027-01-01", "planned"),
        ([(YESTERDAY, P), (NOW, P)], None, "planned"),
        ([(YESTERDAY, P)], None, "late"),
        ([("2027-01-02", P), (YESTERDAY, P)], None, "late"),
        ([(YESTERDAY, P), (TOMORROW, P)], None, "late"),
        ([], NOW, "late"),
        ([], YESTERDAY, "late"),
        ([], TOMORROW, None),
        ([(TOMORROW, P)], YESTERDAY, "late"),
        ([(TOMORROW, P)], NOW, "late"),
        ([(TOMORROW, P)], None, None),
        ([(NOW, X)], None, None),
        ([(NOW, X)], NOW, "late"),
        ([(YESTERDAY, C)], None, None),
        ([(YESTERDAY, W)], None, None),
        ([(NOW, C)], None, None),
    ],
)
def test_where_a_task_shows_in_hoje(plans, deadline, group):
    assert group_of(task("T", *plans, deadline=deadline)) == group


@pytest.mark.parametrize("plans", [(), ((NOW, P),), ((YESTERDAY, P), (TOMORROW, P))])
@pytest.mark.parametrize(
    ("due_at", "deadline", "group"),
    [
        (None, None, None),
        (f"{TOMORROW} 09:00", TOMORROW, None),
        (f"{NOW} 09:00", None, "waiting"),
        (f"{YESTERDAY} 09:00", None, "waiting"),
        (None, NOW, "waiting"),
        (f"{TOMORROW} 09:00", YESTERDAY, "waiting"),
    ],
)
def test_a_waiting_task_shows_only_to_be_asked_about(plans, due_at, deadline, group):
    waiting = task("T", *plans, status="aguardando", due_at=due_at, deadline=deadline)
    assert group_of(waiting) == group
    assert board.planned(waiting) == [] and not board.can_replan(waiting, TODAY)


@pytest.mark.parametrize(
    ("plans", "deadline", "group"),
    [
        ([(NOW, W)], None, "worked"),
        ([(NOW, W), (TOMORROW, P)], None, "worked"),
        ([(NOW, W)], NOW, "worked"),  # due today, not late: it was worked today
        ([(NOW, W)], YESTERDAY, "worked"),
        ([(NOW, W), (NOW, P)], None, "planned"),
        ([(NOW, W), (YESTERDAY, P)], None, "late"),
        ([(YESTERDAY, W)], NOW, "late"),
    ],
)
def test_a_day_worked_has_its_own_group(plans, deadline, group):
    assert group_of(task("T", *plans, deadline=deadline)) == group


def test_finished_after_ending_the_day_still_shows_as_done():
    assert group_of(task("T", (NOW, W), status="feita")) == "done"
    assert group_of(task("T", (NOW, W), status="aberta", last_done=NOW)) == "worked"
    assert group_of(task("T", (NOW, W), mode="recorrente", last_done=YESTERDAY)) == "worked"


def test_finished_shows_on_the_day_it_was_completed():
    assert group_of(task("T", status="feita", last_done=NOW)) == "done"
    assert group_of(task("T", (NOW, P), status="feita", last_done=YESTERDAY)) is None
    assert group_of(task("T", (NOW, C), status="cancelada")) is None


def test_a_recurrence_still_uses_the_legacy_date():
    recurring = task("R", mode="recorrente", due_at=NOW + " 09:00")
    assert group_of(recurring) == "planned"
    assert board.deadline_board([recurring]) == []
    assert group_of(task("Unscheduled", has_planning=True, due_at=NOW + " 09:00")) is None


def test_wrong_by_hand_is_shown_apart():
    assert group_of(task("T", invalid_fields="planejamentos", deadline=YESTERDAY)) == "broken"
    assert group_of(task("T", invalid_fields="prazo")) == "broken"
    assert group_of(task("T", invalid_fields="categoria")) == "broken"
    assert group_of(task("T", (NOW, P), invalid_fields="categoria")) == "planned"


def test_routines_show_on_neither_screen():
    routine = task("R", (NOW, P), form="matinal", deadline=NOW)
    assert group_of(routine) is None and board.deadline_board([routine]) == []


def test_category_comes_first_then_creation():
    rows = [
        task("g", (NOW, P)),
        task("p2", (NOW, P), category="prioritario", created_at="2027-01-03 10:00"),
        task("d", (NOW, P), category="desejavel"),
        task("p1", (NOW, P), category="prioritario", created_at="2027-01-02 10:00"),
    ]
    assert [t["title"] for t in board.today_board(rows, TODAY).planned] == ["p1", "p2", "d", "g"]


def test_prazos_has_each_active_task_once_by_deadline():
    rows = [
        task("sem", (NOW, P), (TOMORROW, P)),
        task("sex", (NOW, P), (TOMORROW, P), deadline="2027-01-08"),
        task("venceu", deadline=YESTERDAY),
        task("espera", status="aguardando", deadline="2027-01-08"),
        task("feita", status="feita", deadline=NOW),
        task("cancelada", status="cancelada"),
    ]
    found = [(day, [t["title"] for t in ts]) for day, ts in board.deadline_board(rows)]
    assert found == [
        (dt.date(2027, 1, 4), ["venceu"]),
        (dt.date(2027, 1, 8), ["espera", "sex"]),
        (None, ["sem"]),
    ]


def test_lembretes_follow_the_reminder_only():
    rows = [
        task("ontem", due_at=f"{YESTERDAY} 23:59"),
        task("hoje", due_at=f"{NOW} 00:00"),
        task("depois", due_at=f"{TOMORROW} 00:00"),
        task("so prazo", (NOW, P), deadline=NOW),
    ]
    found = board.reminder_board(rows, TODAY)
    assert [[t["title"] for t in g] for g in (found.past, found.today, found.coming)] == [
        ["ontem"],
        ["hoje"],
        ["depois"],
    ]
    assert found.until_today == 2


def test_prazos_has_no_cap(services, vault_dir):
    for n in range(230):
        head = f"tipo: tarefa\nid: lote{n:04}\ntitulo: Lote {n}"
        text = f"---\n{head}\nstatus: aberta\nmodo: unica\n---\n"
        write(vault_dir, text, f"Lote {n}")
    services.sync_once()
    assert sum(len(items) for _, items in services.tasks.deadline_board()) >= 230
