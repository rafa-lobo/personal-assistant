"""Every rule of planning, finishing and undoing, on a held clock. Invented data."""

from __future__ import annotations

import datetime as dt

import pytest

from assistant.reminders.engine import ReminderEngine
from assistant.storage.base import VersionConflict
from assistant.tasks.history import last_completion
from assistant.tasks.service import TaskError, history_entries
from assistant.vault.frontmatter import Document, to_jsonable

# January 2027: the 5th is a Tuesday, the 8th a Friday.
MON, TUE, WED, THU, FRI = (f"2027-01-{n:02d}" for n in range(4, 9))
SUN, OLD = "2027-01-03", "2027-01-01"
P, C, X, W = "planejado", "concluido", "cancelado", "trabalhado"


@pytest.fixture
def box(services, clock, vault_dir):
    clock.install(services)
    return Box(services, clock, vault_dir)


class Box:
    def __init__(self, services, clock, vault_dir):
        self.services, self.clock, self.root = services, clock, vault_dir
        self.tasks = services.tasks

    def note(self, plans=(), status="aberta", extra="", body="", mode="unica") -> str:
        lines = [
            "tipo: tarefa",
            "id: curso123",
            "titulo: Estudar a seção 3",
            f"status: {status}",
            f"modo: {mode}",
        ]
        lines += extra.strip("\n").split("\n") if extra else []
        if plans:
            lines.append("planejamentos:")
            for n, (day, state) in enumerate(plans, 1):
                lines += [f"  - id: p{n}", f"    dia: {day}", f"    status: {state}"]
        self.file = self.root / "0. Inbox/Tarefas/Curso.md"
        self.file.write_text("---\n" + "\n".join(lines) + f"\n---\n{body}")
        self.services.sync_once()
        return "curso123"

    @property
    def fm(self) -> dict:
        return to_jsonable(Document.parse(self.file.read_text()).data())

    @property
    def plans(self) -> list[tuple[str, str, str]]:
        return [(p["id"], p["dia"], p["status"]) for p in self.fm.get("planejamentos") or []]

    @property
    def history(self) -> list[str]:
        entries = history_entries(Document.parse(self.file.read_text()).body)
        return [entry.split(": ", 1)[1] for entry in entries]

    def unchanged(self, action) -> None:
        before = self.file.read_bytes()
        action()
        assert self.file.read_bytes() == before

    def refuses(self, action, match: str | None = None) -> None:
        before = self.file.read_bytes()
        with pytest.raises(TaskError, match=match):
            action()
        assert self.file.read_bytes() == before


# ---- quick add and planning -------------------------------------------------------


def test_a_planned_task_has_no_reminder(box, vault_dir):
    made = box.tasks.create("Comprar lâmpadas", actor="app", planned_days=[TUE])
    box.file = vault_dir / made.path
    assert box.fm["categoria"] == "geral" and "quando" not in box.fm and "prazo" not in box.fm
    plan_id, day, status = box.plans[0]
    assert (day, status) == (TUE, P) and plan_id.startswith(f"{made.task_id}-plano-")
    row = box.services.db.query_one("SELECT due_at FROM tasks WHERE id = ?", (made.task_id,))
    assert row["due_at"] is None
    assert box.history == ["criada", f"planejada para {TUE} ({plan_id})"]


def test_create_with_all_three_dates_keeps_them_apart(box, vault_dir):
    made = box.tasks.create(
        "Estudar",
        actor="app",
        due=FRI,
        when=f"{THU} 18:00",
        category="prioritario",
        planned_days=[WED, TUE, TUE],
    )
    box.file = vault_dir / made.path
    assert (box.fm["prazo"], box.fm["quando"]) == (FRI, f"{THU} 18:00")
    assert [day for _, day, _ in box.plans] == [TUE, WED]
    assert list(box.fm)[:8] == [
        "tipo",
        "id",
        "titulo",
        "status",
        "modo",
        "categoria",
        "prazo",
        "planejamentos",
    ]


@pytest.mark.parametrize(
    "fields",
    [
        {"due": "2027-02-30"},
        {"category": "urgente"},
        {"planned_days": [MON]},
        {"planned_days": ["2027-02-30"]},
        {"planned_days": ["amanhã"]},
        {"repeat": "FREQ=DAILY", "planned_days": [TUE]},
        {"description": "x\n## Histórico\n- falsa"},
    ],
)
def test_create_refuses_what_is_invalid(box, fields):
    before = box.services.db.query_one("SELECT COUNT(*) AS n FROM tasks")["n"]
    with pytest.raises(TaskError):
        box.tasks.create("Ruim", actor="app", **fields)
    assert box.services.db.query_one("SELECT COUNT(*) AS n FROM tasks")["n"] == before


def test_also_plan_adds_a_day_and_never_repeats_one(box):
    ref = box.note([(TUE, P)])
    box.tasks.plan(ref, THU, actor="app")
    assert [(d, s) for _, d, s in box.plans] == [(TUE, P), (THU, P)]
    assert box.history[0].startswith(f"planejada para {THU}")
    box.unchanged(lambda: box.tasks.plan(ref, [THU, TUE], actor="app"))


def test_a_day_with_only_closed_plans_can_be_planned_again(box):
    ref = box.note([(THU, X)])
    box.tasks.plan(ref, THU, actor="app")
    assert [(d, s) for _, d, s in box.plans] == [(THU, X), (THU, P)]


@pytest.mark.parametrize("day", [MON, "2027-02-30", "2027-01-06 10:00", "", None, 20270106])
def test_planning_refuses_past_and_impossible_days(box, day):
    ref = box.note([(WED, P)])
    box.refuses(lambda: box.tasks.plan(ref, [day], actor="app"))
    box.refuses(lambda: box.tasks.move_plan(ref, "p1", day, actor="app"))


@pytest.mark.parametrize("status", ["feita", "cancelada"])
def test_only_active_tasks_are_planned(box, status):
    ref = box.note([(WED, P)], status=status)
    box.refuses(lambda: box.tasks.plan(ref, THU, actor="app"), "reabra")
    box.refuses(lambda: box.tasks.move_plan(ref, "p1", THU, actor="app"))
    box.refuses(lambda: box.tasks.cancel_plan(ref, "p1", actor="app"))


def test_a_waiting_task_is_not_planned(box):
    ref = box.note([(TUE, P)], status="aguardando", extra="aguardando_desde: 2027-01-04")
    box.refuses(lambda: box.tasks.plan(ref, WED, actor="app"), "retome")
    box.refuses(lambda: box.tasks.move_plan(ref, "p1", WED, actor="app"), "retome")


def test_routines_are_not_planned(box):
    with pytest.raises(TaskError, match="rotinas"):
        box.tasks.plan("chkmatin", TUE, actor="app")


# ---- moving -----------------------------------------------------------------------


def test_moving_to_a_free_day_keeps_the_id(box):
    ref = box.note([(TUE, P), (WED, P)])
    box.tasks.move_plan(ref, "p1", THU, actor="app")
    assert box.plans == [("p1", THU, P), ("p2", WED, P)]
    assert box.history == [f"planejamento movido de {TUE} para {THU} (p1)"]


def test_moving_to_a_planned_day_keeps_that_days_plan(box):
    ref = box.note([(TUE, P), (WED, P)])
    box.tasks.move_plan(ref, "p1", WED, "sem tempo hoje", actor="app")
    assert box.plans == [("p2", WED, P)]
    assert box.history == [
        f"planejamento movido de {TUE} para {WED}; unido a p2 (removido p1); motivo: sem tempo hoje"
    ]


def test_moving_the_later_plan_onto_the_earlier(box):
    ref = box.note([(TUE, P), (WED, P), (FRI, C)])
    box.tasks.move_plan(ref, "p2", TUE, actor="app")
    assert box.plans == [("p1", TUE, P), ("p3", FRI, C)]


def test_moving_onto_a_day_with_a_closed_plan_keeps_both(box):
    ref = box.note([(TUE, P), (WED, X)])
    box.tasks.move_plan(ref, "p1", WED, actor="app")
    assert box.plans == [("p1", WED, P), ("p2", WED, X)]


def test_moving_twice_is_safe(box):
    ref = box.note([(TUE, P), (WED, P), (THU, P)])
    box.tasks.move_plan(ref, "p1", FRI, actor="app")
    box.unchanged(lambda: box.tasks.move_plan(ref, "p1", FRI, actor="app"))
    box.tasks.move_plan(ref, "p2", THU, actor="app")
    box.unchanged(lambda: box.tasks.move_plan(ref, "p2", THU, actor="app"))


def test_a_plan_requires_its_id(box):
    ref = box.note([(TUE, X), (TUE, P)])
    box.refuses(lambda: box.tasks.move_plan(ref, TUE, FRI, actor="app"), "não encontrado")
    box.tasks.move_plan(ref, "p2", FRI, actor="app")
    assert box.plans == [("p1", TUE, X), ("p2", FRI, P)]


@pytest.mark.parametrize("state", [C, X, W])
def test_only_active_plans_move(box, state):
    ref = box.note([(WED, state)])
    box.refuses(lambda: box.tasks.move_plan(ref, "p1", FRI, actor="app"))


def test_moving_a_plan_of_another_task_fails(box):
    ref = box.note([(WED, P)])
    box.refuses(lambda: box.tasks.move_plan(ref, "outra-plano-0001", FRI, actor="app"))


@pytest.mark.parametrize("changes_plan", [False, True])
def test_moving_retries_an_unrelated_edit_and_refuses_a_changed_plan(
    box, monkeypatch, changes_plan
):
    ref = box.note([(TUE, P)], body="Texto original.\n")
    storage = box.services.vault.storage
    write = storage.write
    edited = False

    def write_with_concurrent_edit(path, data, expected_version):
        nonlocal edited
        if not edited:
            edited = True
            external, meta = storage.read(path)
            external = external.replace(b"Texto original.", b"Edited in Obsidian.")
            if changes_plan:
                external = external.replace(f"dia: {TUE}".encode(), f"dia: {WED}".encode())
            write(path, external, meta.version)
        return write(path, data, expected_version)

    monkeypatch.setattr(storage, "write", write_with_concurrent_edit)
    if changes_plan:
        with pytest.raises(TaskError, match="planejamento mudou"):
            box.tasks.move_plan(ref, "p1", THU, actor="app")
        assert box.plans == [("p1", WED, P)] and box.history == []
    else:
        box.tasks.move_plan(ref, "p1", THU, actor="app")
        assert box.plans == [("p1", THU, P)] and len(box.history) == 1
    assert "Edited in Obsidian." in box.file.read_text()


# ---- replanning -------------------------------------------------------------------


def test_replan_moves_the_selected_plan_and_preserves_other_late_plans(box):
    ref = box.note([(MON, P), (OLD, P), (FRI, P), (SUN, P)])
    box.tasks.replan(ref, THU, plan="p2", from_day=OLD, actor="app")
    assert box.plans == [("p1", MON, P), ("p2", THU, P), ("p3", FRI, P), ("p4", SUN, P)]
    assert any(f"movido de {OLD} para {THU} (p2)" in line for line in box.history)
    assert len(box.history) == 1


def test_replan_onto_a_planned_day_merges(box):
    ref = box.note([(OLD, P), (MON, P), (THU, P)])
    box.tasks.replan(ref, THU, plan="p1", from_day=OLD, actor="app")
    assert box.plans == [("p2", MON, P), ("p3", THU, P)]


@pytest.mark.parametrize("deadline", [MON, TUE])
def test_replan_of_a_due_task_without_plans_creates_one_and_keeps_the_deadline(box, deadline):
    ref = box.note(extra=f"prazo: {deadline}")
    box.tasks.replan(ref, WED, actor="app")
    assert [(d, s) for _, d, s in box.plans] == [(WED, P)] and box.fm["prazo"] == deadline
    box.unchanged(lambda: box.tasks.replan(ref, WED, actor="app"))


@pytest.mark.parametrize(
    ("plans", "deadline"), [((), None), ((), FRI), (((WED, P),), MON), (((TUE, P),), TUE)]
)
def test_replan_is_only_for_late_tasks(box, plans, deadline):
    ref = box.note(plans, extra=f"prazo: {deadline}" if deadline else "")
    box.refuses(lambda: box.tasks.replan(ref, THU, actor="app"), "não está atrasada")


# ---- cancelling a plan ------------------------------------------------------------


def test_cancelling_a_plan_is_recorded_and_safe_to_repeat(box):
    ref = box.note([(TUE, P), (WED, P)])
    box.tasks.cancel_plan(ref, "p1", "cansado", actor="app")
    assert box.plans == [("p1", TUE, X), ("p2", WED, P)]
    assert box.history == [
        f"planejamento de {TUE} cancelado (p1); cancelamento voluntário; motivo: cansado"
    ]
    box.unchanged(lambda: box.tasks.cancel_plan(ref, "p1", actor="app"))


@pytest.mark.parametrize("state", [C, W])
def test_a_closed_plan_is_not_cancelled(box, state):
    ref = box.note([(TUE, state)])
    box.refuses(lambda: box.tasks.cancel_plan(ref, "p1", actor="app"))


# ---- finishing --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ([], []),
        ([(TUE, P)], [C]),
        ([(TUE, P), (WED, P), (FRI, P)], [C, X, X]),
        ([(OLD, P), (MON, P), (TUE, P)], [X, X, C]),
        ([(MON, P), (OLD, P), (SUN, P)], [X, X, X]),
        ([(OLD, P), (MON, P), (FRI, P)], [X, X, X]),
        ([(MON, P)], [X]),
        ([(FRI, P)], [X]),
        ([(OLD, C), (SUN, X), (MON, W), (TUE, P)], [C, X, W, C]),
        ([(TUE, C), (WED, P)], [C, X]),
    ],
)
def test_what_finishing_does_to_each_plan(box, before, after):
    ref = box.note(before)
    box.tasks.complete(ref, actor="app")
    assert box.fm["status"] == "feita"
    assert [status for *_, status in box.plans] == after


def test_finishing_says_why_each_plan_was_cancelled(box):
    ref = box.note([(OLD, P), (MON, P), (FRI, P)])
    box.tasks.complete(ref, "feito em casa", actor="app")
    assert box.history == [
        f"planejamento de {OLD} cancelado (p1); motivo: tarefa concluída",
        f"planejamento de {MON} cancelado (p2); motivo: tarefa concluída",
        f"planejamento de {FRI} cancelado (p3); motivo: tarefa concluída",
        f"concluída; status anterior: aberta; última conclusão: nenhum → {TUE}; "
        "planejamentos cancelados: p1, p2, p3; observação: feito em casa",
    ]


def test_finishing_twice_changes_nothing(box):
    ref = box.note([(TUE, P)])
    box.tasks.complete(ref, actor="app")
    box.refuses(lambda: box.tasks.complete(ref, actor="app"), "já está")


@pytest.mark.parametrize("reason", [None, "", "mudou o plano"])
def test_cancelling_a_task_keeps_what_was_closed(box, reason):
    ref = box.note([(OLD, C), (SUN, X), (MON, W), (TUE, P), (FRI, P)])
    box.tasks.cancel(ref, reason, actor="app")
    assert box.fm["status"] == "cancelada"
    assert [status for *_, status in box.plans] == [C, X, W, X, X]
    assert box.history[-1] == (f"cancelada: {reason}" if reason else "cancelada")


def test_reopening_a_cancelled_task_brings_no_plan_back(box):
    ref = box.note([(FRI, P)])
    box.tasks.cancel(ref, actor="app")
    box.tasks.resume(ref, actor="app")
    assert box.fm["status"] == "aberta" and box.plans == [("p1", FRI, X)]


# ---- undoing --------------------------------------------------------------------


def test_undo_revives_only_the_plans_closed_by_completion(box):
    ref = box.note([(MON, P), (TUE, P), (FRI, P)])
    box.tasks.cancel_plan(ref, "p3", actor="app")
    finished = box.tasks.complete(ref, actor="app")
    box.tasks.undo_completion(ref, version=finished.version, actor="app")
    assert box.fm["status"] == "aberta"
    assert box.plans == [("p1", MON, P), ("p2", TUE, P), ("p3", FRI, X)]


def test_undo_of_a_late_completion_restores_the_original_day(box):
    ref = box.note([(MON, P)])
    box.tasks.complete(ref, actor="app")
    box.tasks.undo_completion(ref, actor="app")
    assert box.plans == [("p1", MON, P)]


def test_undo_without_plans_keeps_the_task_unscheduled(box):
    ref = box.note()
    box.tasks.complete(ref, actor="app")
    box.tasks.undo_completion(ref, actor="app")
    assert box.plans == []


def test_undo_on_a_later_day(box):
    ref = box.note([(TUE, P)])
    box.tasks.complete(ref, actor="app")
    box.clock.set(2027, 1, 7, 9, 0)
    box.tasks.undo_completion(ref, actor="app")
    assert box.plans == [("p1", TUE, P)]


def test_undo_keeps_plans_finished_by_earlier_work(box):
    ref = box.note([(SUN, C), (TUE, P)])
    box.tasks.complete(ref, actor="app")
    box.tasks.undo_completion(ref, actor="app")
    assert box.plans == [("p1", SUN, C), ("p2", TUE, P)]


def test_undo_gives_waiting_back(box):
    ref = box.note(status="aguardando", extra="aguardando_desde: 2027-01-04\ncobrar_em: 3 dias")
    box.tasks.complete(ref, actor="app")
    box.tasks.undo_completion(ref, actor="app")
    assert (box.fm["status"], box.fm["aguardando_desde"]) == ("aguardando", MON)


@pytest.mark.parametrize(
    ("extra", "body", "status"),
    [
        ("", "", "aberta"),
        ("", "## Histórico\n- 2026-12-01 10:00: concluída (pronto)\n", "aberta"),
        ("aguardando_desde: 2026-12-01", "", "aguardando"),
        ("", "## Histórico\n- 2026-99-99 10:00: concluída\n", "aberta"),
    ],
)
def test_undo_of_a_task_finished_before_this_format(box, extra, body, status):
    ref = box.note(status="feita", extra=extra, body=body)
    box.tasks.undo_completion(ref, actor="app")
    assert box.fm["status"] == status and box.plans == []


def test_undo_does_not_change_plans_the_completion_did_not_close(box):
    ref = box.note([(MON, P), (FRI, P)], status="feita")
    box.tasks.undo_completion(ref, actor="app")
    assert box.plans == [("p1", MON, P), ("p2", FRI, P)]


def test_undo_twice_is_refused(box):
    ref = box.note([(TUE, P)])
    box.tasks.complete(ref, actor="app")
    box.tasks.undo_completion(ref, actor="app")
    box.refuses(lambda: box.tasks.undo_completion(ref, actor="app"), "não está concluída")


def test_finish_undo_finish_again(box):
    ref = box.note([(TUE, P)])
    for _ in range(3):
        box.tasks.complete(ref, actor="app")
        box.tasks.undo_completion(ref, actor="app")
    assert box.plans == [("p1", TUE, P)] and box.fm["status"] == "aberta"


def test_resume_of_a_finished_task_is_an_undo(box):
    ref = box.note([(TUE, P)])
    box.tasks.complete(ref, actor="app")
    box.tasks.resume(ref, actor="app")
    assert box.plans == [("p1", TUE, P)]


def test_a_note_cannot_pass_for_history_facts(box):
    ref = box.note([(TUE, P)])
    forged = "ok; status anterior: aguardando; prazo: 2027-01-01 → nenhum"
    box.tasks.complete(ref, forged, actor="app")
    last = last_completion(Document.parse(box.file.read_text()).body)
    assert last.previous == "aberta" and "prazo" not in last.changes


# ---- recurrence -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("rule", "when", "following"),
    [
        ("repetir: FREQ=WEEKLY;BYDAY=FR", FRI, FRI),
        ("repetir: FREQ=WEEKLY;BYDAY=TU", TUE, "2027-01-12"),
        ("repetir: FREQ=WEEKLY;BYDAY=FR", f"{FRI} 18:30", f"{FRI} 18:30"),
        ("intervalo_apos_conclusao: 6 meses", TUE, "2027-07-05"),
    ],
)
def test_series_follow_the_legacy_schedule(box, rule, when, following):
    ref = box.note(mode="recorrente", extra=f'{rule}\nquando: "{when}"')
    box.tasks.complete(ref, actor="app")
    assert box.fm["status"] == "aberta"
    assert box.fm["quando"] == following and box.fm["ultima_conclusao"] == TUE
    assert "prazo" not in box.fm and "planejamentos" not in box.fm
    box.services.sync_once()
    assert ref in [task["id"] for task in box.tasks.list("recurring")]


def test_finishing_a_recurrence_twice_needs_the_occurrence(box):
    ref = box.note(mode="recorrente", extra=f"repetir: FREQ=DAILY\nquando: {TUE}")
    token = transitions_token(box)
    box.tasks.complete(ref, actor="app", token=token)
    box.refuses(lambda: box.tasks.complete(ref, actor="app", token=token), "mudou")
    box.refuses(lambda: box.tasks.complete(ref, actor="app"), "já foi concluída hoje")
    box.refuses(
        lambda: box.tasks.complete(ref, actor="app", token=transitions_token(box)), "já foi"
    )
    box.clock.set(2027, 1, 6, 8, 0)
    box.tasks.complete(ref, actor="app", token=transitions_token(box))
    assert box.fm["quando"] == THU


def transitions_token(box) -> str:
    from assistant.tasks.transitions import row_token, task_token

    row = box.tasks.rows("t.id = ?", ("curso123",))[0]
    task, _ = box.tasks.load("curso123")
    assert row_token(row) == task_token(task)
    return row_token(row)


def test_an_interval_finished_twice_the_same_day_changes_nothing(box):
    ref = box.note(mode="recorrente", extra=f"intervalo_apos_conclusao: 1 semana\nquando: {TUE}")
    box.tasks.complete(ref, actor="app")
    token = transitions_token(box)
    box.refuses(lambda: box.tasks.complete(ref, actor="app", token=token), "já foi")


def test_count_ends_the_legacy_series(box):
    ref = box.note(mode="recorrente", extra=f"repetir: FREQ=DAILY;COUNT=1\nquando: {TUE}")
    box.tasks.complete(ref, actor="app")
    assert box.fm["status"] == "feita"
    assert box.fm["repetir"] == "FREQ=DAILY;COUNT=1"


def test_snoozed_count_uses_the_legacy_rrule_anchor(box):
    extra = f"repetir: FREQ=WEEKLY;BYDAY=MO;COUNT=1\nquando: {TUE}"
    ref = box.note(mode="recorrente", extra=extra)
    box.tasks.complete(ref, actor="app")
    assert box.fm["status"] == "aberta" and box.fm["quando"] == "2027-01-11"


@pytest.mark.parametrize(
    "extra",
    [
        f"repetir: FREQ=WEEKLY;BYDAY=FR\nquando: {FRI}",
        f"repetir: FREQ=MONTHLY;BYMONTHDAY=1\nquando: {OLD}\nprazo: {TUE}",
        f"repetir: FREQ=DAILY;COUNT=3\nquando: {TUE}\nultima_conclusao: {MON}",
        f"repetir: FREQ=DAILY;COUNT=1\nquando: {TUE}",
        f"intervalo_apos_conclusao: 6 meses\nquando: {TUE}",
    ],
)
def test_undo_of_a_recurrence_restores_every_date(box, extra):
    ref = box.note([(TUE, P)], mode="recorrente", extra=extra)
    before = box.fm
    box.tasks.complete(ref, actor="app")
    assert box.tasks.can_undo(ref)
    box.tasks.undo_completion(ref, actor="app")
    assert box.fm == before


def test_undo_of_a_waiting_recurrence(box):
    extra = f"repetir: FREQ=DAILY\nquando: {TUE}\naguardando_desde: {MON}"
    ref = box.note([(TUE, P)], status="aguardando", mode="recorrente", extra=extra)
    before = box.fm
    box.tasks.complete(ref, actor="app")
    assert box.fm["status"] == "aberta" and "aguardando_desde" not in box.fm
    box.tasks.undo_completion(ref, actor="app")
    assert box.fm == before


def test_a_recurrence_is_undone_only_the_same_day(box):
    ref = box.note(mode="recorrente", extra=f"repetir: FREQ=DAILY\nquando: {TUE}")
    box.tasks.complete(ref, actor="app")
    box.clock.set(2027, 1, 6, 0, 0)
    assert not box.tasks.can_undo(ref)
    box.refuses(lambda: box.tasks.undo_completion(ref, actor="app"), "mesmo dia")


def test_a_recurrence_edited_since_is_not_undone(box):
    ref = box.note(mode="recorrente", extra=f"repetir: FREQ=DAILY\nquando: {TUE}")
    box.tasks.complete(ref, actor="app")
    box.tasks.update(ref, {"quando": FRI}, actor="app")
    box.refuses(lambda: box.tasks.undo_completion(ref, actor="app"), "mesmo dia")


def test_becoming_recurrent_leaves_no_active_plans(box):
    ref = box.note([(TUE, P)])
    box.tasks.update(ref, {"modo": "recorrente", "repetir": "FREQ=DAILY"}, actor="app")
    assert box.plans == [("p1", TUE, X)]
    assert "prazo" not in box.fm and "quando" not in box.fm
    box.refuses(lambda: box.tasks.plan(ref, WED, actor="app"), "recorrentes")


def test_undo_rejects_a_concurrent_edit(box):
    ref = box.note([(TUE, P), (WED, P)])
    finished = box.tasks.complete(ref, actor="app")
    box.tasks.update(ref, {"titulo": "Edição concorrente"}, actor="app")
    before = box.file.read_bytes()
    with pytest.raises(VersionConflict):
        box.tasks.undo_completion(ref, version=finished.version, actor="app")
    assert box.file.read_bytes() == before


def test_an_old_recurrence_without_dates_still_gets_its_reminder(box):
    ref = box.note(mode="recorrente", extra="repetir: FREQ=DAILY")
    box.tasks.complete(ref, actor="app")
    assert box.fm["quando"] == WED


# ---- reminders are independent ------------------------------------------------


class Sender:
    enabled = True

    def has_devices(self):
        return True

    def send(self, payload):
        return "ok"


@pytest.fixture
def nagging(box):
    box.services.db.execute("UPDATE finance_transactions SET state = 'confirmada'")
    box.services.db.execute("UPDATE tasks SET status = 'feita'")
    extra = f'quando: "{TUE} 09:00"\ninsistir: 1 hora\nprazo: {MON}'
    ref = box.note([(SUN, P), (THU, P)], extra=extra)
    box.services.db.execute("UPDATE tasks SET status = 'feita' WHERE id != ?", (ref,))
    engine = ReminderEngine(box.services.db, box.services.runtime, Sender(), box.services.checkins)
    at = lambda h: dt.datetime(2027, 1, 5, h, tzinfo=box.services.runtime.tz)  # noqa: E731
    assert len(engine.run(at(9))) == 1
    return lambda hour: len(engine.run(at(hour)))


PLANNING = {
    "plan": lambda t: t.plan("curso123", FRI, actor="app"),
    "move": lambda t: t.move_plan("curso123", "p2", FRI, actor="app"),
    "replan": lambda t: t.replan("curso123", WED, plan="p1", actor="app"),
    "cancel plan": lambda t: t.cancel_plan("curso123", "p1", actor="app"),
    "category": lambda t: t.update("curso123", {"categoria": "importante"}, actor="app"),
    "deadline": lambda t: t.update("curso123", {"prazo": FRI}, actor="app"),
}


@pytest.mark.parametrize("action", PLANNING.values(), ids=PLANNING.keys())
def test_planning_leaves_the_reminder_nagging(box, nagging, action):
    action(box.tasks)
    assert box.fm["quando"] == f"{TUE} 09:00"
    assert nagging(10) == 1


def test_planning_schedules_nothing(box):
    ref = box.note(extra=f"prazo: {TUE}")
    result = box.tasks.plan(ref, [TUE, WED], actor="app")
    box.tasks.move_plan(ref, result.plans[1]["id"], FRI, actor="app")
    box.tasks.update(ref, {"prazo": THU, "categoria": "prioritario"}, actor="app")
    row = box.services.db.query_one("SELECT due_at FROM tasks WHERE id = ?", (ref,))
    assert row["due_at"] is None and "quando" not in box.fm


def test_finishing_ends_the_nag_and_undo_doesnt_resend(box, nagging):
    box.tasks.complete("curso123", actor="app")
    assert nagging(10) == 0
    box.tasks.undo_completion("curso123", actor="app")
    assert nagging(11) == 0


def test_snoozing_moves_only_the_reminder(box):
    ref = box.note([(TUE, P)], extra=f'quando: "{TUE} 09:00"\nprazo: {FRI}')
    box.tasks.snooze(ref, f"{THU} 10:00", actor="app")
    assert box.fm["quando"] == f"{THU} 10:00"
    assert box.fm["prazo"] == FRI and box.plans == [("p1", TUE, P)]


# ---- wrong by hand ------------------------------------------------------------


ON_BAD_PLANS = {
    "plan": lambda t: t.plan("curso123", FRI, actor="app"),
    "move": lambda t: t.move_plan("curso123", "p1", FRI, actor="app"),
    "complete": lambda t: t.complete("curso123", actor="app"),
    "cancel": lambda t: t.cancel("curso123", actor="app"),
}


@pytest.mark.parametrize("action", ON_BAD_PLANS.values(), ids=ON_BAD_PLANS.keys())
def test_broken_plans_refuse_changes_until_fixed(box, action):
    box.note([(TUE, P), ("2027-02-30", P)])
    box.refuses(lambda: action(box.tasks), "corrija 'planejamentos'")


@pytest.mark.parametrize("fields", [{"status": "feita"}, {"planejamentos": None}])
def test_update_cannot_get_around_the_rules(box, fields):
    ref = box.note([(TUE, P)])
    box.refuses(lambda: box.tasks.update(ref, fields, actor="app"), "muda só pelas ações")


def test_an_edit_says_the_values_that_changed(box):
    ref = box.note()
    box.tasks.update(ref, {"categoria": "importante", "prazo": FRI}, actor="app")
    assert box.history == [f"editada (categoria: geral → importante, prazo: nenhum → {FRI})"]


def test_hand_typed_text_and_keys_survive_all_of_it(box):
    ref = box.note(
        [(TUE, P), (WED, P)],
        extra="minha_chave: {a: 1} # minha\nprazo: 2027-01-08 # sexta",
        body="Texto [[Link]] livre.\n\n## Outra seção\nFica.\n",
    )
    box.tasks.plan(ref, FRI, actor="app")
    box.tasks.move_plan(ref, "p1", THU, actor="app")
    box.tasks.complete(ref, actor="app")
    box.tasks.undo_completion(ref, actor="app")
    text = box.file.read_text()
    for kept in ("minha_chave: {a: 1} # minha", "prazo: 2027-01-08 # sexta", "Texto [[Link]]"):
        assert kept in text
    assert "## Outra seção\nFica.\n" in text


# ---- boundaries of a day -------------------------------------------------------


def test_today_is_the_vaults_day_at_both_ends_of_midnight(box):
    ref = box.note([(TUE, P), (WED, P)])
    box.clock.set(2027, 1, 5, 23, 59)
    assert [t["id"] for t in box.tasks.today_board().planned] == [ref]
    box.clock.set(2027, 1, 6, 0, 0)
    board = box.tasks.today_board()
    assert [t["id"] for t in board.planned].count(ref) == 1
    assert all(t["id"] != ref for t in board.late)
    box.tasks.complete(ref, actor="app")
    assert [status for *_, status in box.plans] == [X, C]


@pytest.mark.parametrize(
    ("zone", "day"),
    [("America/Sao_Paulo", "2026-12-31"), ("Asia/Tokyo", "2027-01-01"), ("UTC", "2027-01-01")],
)
def test_today_follows_the_configured_time_zone(services, monkeypatch, zone, day):
    instant = dt.datetime(2027, 1, 1, 1, 30, tzinfo=dt.UTC)

    class Now(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    services.runtime.config.tz = __import__("zoneinfo").ZoneInfo(zone)
    monkeypatch.setattr(dt, "datetime", Now)
    assert services.tasks.now().date().isoformat() == day


def test_tomorrow_keeps_the_time_of_the_reminder(box):
    ref = box.note(extra=f'quando: "{TUE} 23:30"')
    box.tasks.apply_action(ref, "tomorrow", actor="app")
    assert box.fm["quando"] == f"{WED} 23:30"
