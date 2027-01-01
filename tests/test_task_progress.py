"""Progress inside a task: its checklist, the days worked and waiting. Invented data."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from assistant.reminders.engine import ReminderEngine
from assistant.tasks import checklist
from assistant.tasks.model import TaskError

from .test_task_rules import FRI, MON, OLD, SUN, THU, TUE, WED, Box, C, P, W, X

TZ = ZoneInfo("America/Sao_Paulo")

BODY = """Texto livre.
- [ ] isto é só texto

## Checklist
Uma frase minha.
* [x] Capítulo 1
    * [ ] Exercícios
* [ ] Capítulo  2
  nota do capítulo 2
* [-] Capítulo 3

## Links
- [ ] outro texto

## Histórico
- 2027-01-04 20:00: criada
"""


@pytest.fixture
def box(services, clock, vault_dir):
    clock.install(services)
    return Box(services, clock, vault_dir)


# ---- the checklist in the note --------------------------------------------------


def test_only_the_section_counts():
    items = checklist.checklist_items(BODY)
    assert [(i.text, i.done) for i in items] == [
        ("Capítulo 1", True),
        ("Exercícios", False),
        ("Capítulo 2", False),
        ("Capítulo 3", False),
    ]
    assert checklist.progress(BODY) == (1, 4)
    assert checklist.progress("- [x] solto\n") == (0, 0)
    fenced = "```\n## Checklist\n- [x] exemplo\n```\n"
    assert checklist.progress(fenced) == (0, 0)


def test_an_edit_changes_only_its_line():
    item = checklist.find_item(BODY, "Capítulo 2")
    checked = checklist.change_item(BODY, item, done=True)
    assert checked == BODY.replace("* [ ] Capítulo  2", "* [x] Capítulo  2")
    again = checklist.find_item(checked, "Capítulo 2")
    assert checklist.change_item(checked, again, done=False) == BODY
    named = checklist.change_item(BODY, item, "Capítulo dois")
    assert named == BODY.replace("Capítulo  2\n", "Capítulo dois\n")
    assert checklist.change_item(BODY, item, "Capítulo 2", False) == BODY


def test_new_items_follow_the_list_as_it_is_written():
    added = checklist.add_items(BODY, ["Capítulo 4", " Capítulo\n5 "])
    assert added == BODY.replace(
        "* [-] Capítulo 3\n", "* [-] Capítulo 3\n* [ ] Capítulo 4\n* [ ] Capítulo 5\n"
    )
    assert "* [x] Antes\n* [x] Capítulo 1" in checklist.add_items(BODY, ["Antes"], at=1, done=True)


@pytest.mark.parametrize(
    ("body", "after"),
    [
        ("", "## Checklist\n- [ ] A\n"),
        ("Notas.\n", "Notas.\n\n## Checklist\n- [ ] A\n"),
        ("## Histórico\n- x\n", "## Checklist\n- [ ] A\n\n## Histórico\n- x\n"),
        ("N\n\n## Histórico\n- x\n", "N\n\n## Checklist\n- [ ] A\n\n## Histórico\n- x\n"),
        ("## Checklist\n\n## Histórico\n- x\n", "## Checklist\n- [ ] A\n\n## Histórico\n- x\n"),
        ("## Checklist\n## Histórico\n- x\n", "## Checklist\n- [ ] A\n\n## Histórico\n- x\n"),
    ],
)
def test_the_first_item_makes_the_section(body, after):
    assert checklist.add_items(body, ["A"]) == after


def test_removing_keeps_the_sub_items_and_says_all_that_went():
    item = checklist.find_item(BODY, "Capítulo 1")
    assert "* [ ] Exercícios\n* [ ] Capítulo  2" in checklist.remove_item(BODY, item)
    item = checklist.find_item(BODY, "Capítulo 2")
    assert checklist.removed_text(BODY, item) == "Capítulo 2 nota do capítulo 2"
    assert "nota do capítulo 2" not in checklist.remove_item(BODY, item)


def test_an_item_is_found_by_what_was_seen_or_refused():
    same = "## Checklist\n- [ ] A\n- [ ] B\n- [ ] A\n"
    assert checklist.find_item(same, "A", 3).number == 3
    assert checklist.find_item(same, "B", 1).number == 2  # it moved
    with pytest.raises(TaskError, match="número 1, 3"):
        checklist.find_item(same, "A", 2)
    with pytest.raises(TaskError, match="não está mais"):
        checklist.find_item(same, "C", 1)


def test_notes_edit_leaves_manual_sections_in_place():
    notes = checklist.description_of(BODY)
    assert notes == "Texto livre.\n- [ ] isto é só texto"
    changed = checklist.with_description(BODY, "Novo")
    assert changed == BODY.replace(notes, "Novo", 1)


@pytest.mark.parametrize(
    "manual",
    [
        "## Links\n[[Material]]\n",
        "[[Material]]\n",
        "%% comentário\n## Notas\n%%\n",
        "<!-- guardado -->\n",
    ],
)
def test_notes_edit_preserves_manual_links_and_comments(manual):
    suffix = f"\n{manual}\n## Checklist\n- [ ] Conferir\n"
    before = "Uma nota.\n" + suffix
    assert checklist.description_of(before) == "Uma nota."
    assert checklist.with_description(before, "Nova nota.") == "Nova nota.\n" + suffix


def test_an_explicit_notes_section_keeps_the_text_outside_it():
    before = "Preâmbulo.\n\n## Notas\n\nUma nota.\n\n## Outras informações\n[[Material]]\n"
    assert checklist.description_of(before) == "Uma nota."
    assert checklist.with_description(before, "Nova nota.") == before.replace(
        "Uma nota.", "Nova nota."
    )


# ---- the checklist of a task -------------------------------------------------------


def test_progress_reaches_the_index_and_all_done_finishes_nothing(box):
    ref = box.note([(TUE, P)], body=BODY)
    row = box.tasks.rows("t.id = ?", (ref,))[0]
    assert (row["checklist_done"], row["checklist_total"]) == (1, 4)
    for item in ("Exercícios", "Capítulo 2", "Capítulo 3"):
        box.tasks.update_subtask(ref, item, done=True, actor="app")
    row = box.tasks.rows("t.id = ?", (ref,))[0]
    assert (row["checklist_done"], row["checklist_total"], row["status"]) == (4, 4, "aberta")
    assert box.history == ["criada"]  # checking is not history
    box.unchanged(lambda: box.tasks.update_subtask(ref, "Capítulo 3", done=True, actor="app"))


def test_a_removed_item_stays_in_the_history(box):
    ref = box.note(body=BODY)
    box.tasks.remove_subtask(ref, "Capítulo 1", actor="app")
    assert box.history[-1] == "subtarefa excluída (feita): Capítulo 1"


@pytest.mark.parametrize("text", ["", "  \n ", "x" * 501])
def test_items_that_are_refused(box, text):
    ref = box.note(body=BODY)
    box.refuses(lambda: box.tasks.add_subtasks(ref, [text], actor="app"))
    box.refuses(lambda: box.tasks.update_subtask(ref, "Capítulo 1", text=text, actor="app"))


def test_an_item_cant_forge_history_or_sections(box):
    ref = box.note(body=BODY)
    box.tasks.add_subtasks(ref, ["A\n## Histórico\n- 2027-01-01 10:00: concluída"], actor="app")
    assert box.history == ["criada"] and box.tasks.details(ref)["subtasks"][-1]["number"] == 5


def test_create_with_subtasks(box, vault_dir):
    made = box.tasks.create("Curso", actor="app", description="Notas.", subtasks=["A", "B"])
    text = (vault_dir / made.path).read_text()
    assert "Notas.\n\n## Checklist\n- [ ] A\n- [ ] B\n\n## Histórico\n" in text
    assert box.tasks.details(made.task_id)["description"] == "Notas."


def test_notes_saved_as_typed_are_one_line_of_history(box):
    ref = box.note(body=BODY)
    for text in ("A", "A B", "A B C"):
        box.tasks.update(ref, {}, text, actor="app")
    assert box.history == ["criada", "editada (notas)"]
    assert box.tasks.details(ref)["description"] == "A B C"
    box.refuses(lambda: box.tasks.update(ref, {}, "x\n## Checklist\n- [ ] y", actor="app"))


def test_notes_dont_overwrite_an_edit_made_elsewhere(box):
    from assistant.tasks.service import text_fingerprint

    ref = box.note(body="Antes.\n")
    seen = text_fingerprint("Antes.")
    box.file.write_text(box.file.read_text().replace("Antes.", "No Obsidian."))
    box.services.sync_once()
    box.refuses(
        lambda: box.tasks.update(ref, {}, "Na app.", actor="app", seen_description=seen),
        "mudaram em outro lugar",
    )


def test_a_recurrence_starts_again_unchecked_and_undo_checks_it_back(box):
    extra = f"repetir: FREQ=WEEKLY\nprazo: {TUE}"
    ref = box.note([(TUE, P)], mode="recorrente", extra=extra, body=BODY)
    box.tasks.update_subtask(ref, "Capítulo 2", done=True, actor="app")
    before = box.file.read_text().split("## Histórico")[0]
    box.tasks.complete(ref, actor="app")
    assert checklist.progress(box.file.read_text()) == (0, 4)
    box.tasks.undo_completion(ref, actor="app")
    assert box.file.read_text().split("## Histórico")[0].split("---")[2] == before.split("---")[2]


def test_undo_leaves_a_checklist_that_changed_since(box):
    extra = f"repetir: FREQ=WEEKLY\nprazo: {TUE}"
    ref = box.note([(TUE, P)], mode="recorrente", extra=extra, body=BODY)
    box.tasks.complete(ref, actor="app")
    box.tasks.remove_subtask(ref, "Capítulo 1", actor="app")
    box.tasks.undo_completion(ref, actor="app")
    assert checklist.progress(box.file.read_text()) == (0, 3)


def test_finishing_a_single_task_keeps_its_checks(box):
    ref = box.note([(TUE, P)], body=BODY)
    box.tasks.complete(ref, actor="app")
    assert checklist.progress(box.file.read_text()) == (1, 4)


# ---- ending a day's work -------------------------------------------------------------


def days(box) -> list[tuple[str, str]]:
    return [(day, status) for _, day, status in box.plans]


def work(box, n: int = 0) -> dict:
    return {
        k: v for k, v in box.fm["planejamentos"][n].items() if k in ("minutos", "nota", "checklist")
    }


def test_the_day_is_worked_and_the_task_goes_on(box):
    extra = f"prazo: {FRI}\nquando: {TUE} 18:00"
    ref = box.note([(TUE, P), (THU, P)], extra=extra, body=BODY)
    box.tasks.end_day(ref, minutes=90, note="li 1 a 3", actor="app")
    fm = box.fm
    assert box.plans == [("p1", TUE, W), ("p2", THU, P)]
    assert work(box) == {"minutos": 90, "nota": "li 1 a 3", "checklist": "1/4"}
    assert (fm["status"], fm["prazo"], fm["quando"]) == ("aberta", FRI, f"{TUE} 18:00")
    assert box.history[-1] == (
        f"trabalhada em {TUE} (p1); tempo: 1h30; checklist: 1/4; observação: li 1 a 3"
    )
    assert [t["id"] for t in box.tasks.list("worked_today")] == [ref]


def test_going_on_in_several_days_keeps_the_planned_ones(box):
    ref = box.note([(TUE, P), (THU, P)])
    box.tasks.end_day(ref, [WED, THU, FRI], actor="app")
    assert days(box) == [(TUE, W), (THU, P), (WED, P), (FRI, P)]


def test_ending_with_no_other_day(box):
    ref = box.note([(TUE, P)], extra=f"prazo: {TUE}")
    box.tasks.end_day(ref, actor="app")
    assert days(box) == [(TUE, W)] and work(box) == {}
    assert ref not in {t["id"] for t in box.tasks.list("overdue")}  # worked today
    box.clock.set(2027, 1, 6, 8, 0)
    assert ref in {t["id"] for t in box.tasks.list("overdue")}


def test_ending_twice_changes_nothing_more(box):
    ref = box.note([(TUE, P)])
    box.tasks.end_day(ref, plan="p1", actor="app")
    box.refuses(lambda: box.tasks.end_day(ref, plan="p1", actor="app"), "já foi encerrado")
    box.refuses(lambda: box.tasks.end_day(ref, actor="app"), "update_work_log")


def test_a_late_plan_is_brought_to_the_day_worked(box):
    ref = box.note([(SUN, P), (MON, P), (THU, P)])
    box.tasks.end_day(ref, [WED], actor="app")
    assert days(box) == [(TUE, W), (MON, X), (THU, P), (WED, P)]


def test_a_late_plan_worked_on_its_day_but_not_said_then(box):
    ref = box.note([(SUN, P), (MON, P)])
    box.tasks.end_day(ref, [TUE], worked_on=MON, actor="app")
    assert days(box) == [(SUN, X), (MON, W), (TUE, P)]
    assert [t["id"] for t in box.tasks.list("today")] == [ref]


def test_work_on_a_day_that_was_not_planned(box):
    ref = box.note([(THU, P)])
    box.tasks.end_day(ref, minutes=20, actor="app")
    assert days(box) == [(THU, P), (TUE, W)]
    assert "estava planejada para nenhum" in box.history[-1]


def test_a_second_session_on_the_same_day(box):
    ref = box.note([(TUE, P)])
    box.tasks.end_day(ref, minutes=30, actor="app")
    box.tasks.plan(ref, TUE, actor="app")
    box.tasks.end_day(ref, minutes=45, actor="app")
    assert days(box) == [(TUE, W), (TUE, W)]
    assert len(box.tasks.details(ref)["worked_days"]) == 2


@pytest.mark.parametrize(
    "fields",
    [
        {"days": [MON]},
        {"days": [TUE]},
        {"days": ["2027-02-30"]},
        {"minutes": -5},
        {"minutes": "1h30"},
        {"minutes": 1441},
        {"worked_on": WED},
        {"worked_on": "ontem"},
        {"plan": "outro"},
    ],
)
def test_what_ending_a_day_refuses(box, fields):
    ref = box.note([(TUE, P)])
    box.refuses(lambda: box.tasks.end_day(ref, actor="app", **fields))


@pytest.mark.parametrize("status", ["feita", "cancelada", "aguardando"])
def test_only_an_open_task_ends_its_day(box, status):
    ref = box.note(status=status, extra=f"aguardando_desde: {MON}")
    box.refuses(lambda: box.tasks.end_day(ref, actor="app"))


def test_over_the_new_year(box):
    box.clock.set(2026, 12, 31, 23, 50)
    ref = box.note([("2026-12-31", P)])
    assert box.tasks.details(ref)["next_day"] == OLD
    box.tasks.end_day(ref, [OLD], actor="app")
    box.clock.set(2027, 1, 1, 0, 5)
    assert [t["id"] for t in box.tasks.list("today")] == [ref]
    assert box.tasks.undoable_day(ref) is None


def test_what_was_typed_by_hand_in_a_plan_stays(box):
    ref = box.note()
    text = box.file.read_text().replace(
        "modo: unica\n",
        "modo: unica\nplanejamentos:\n  # curso\n"
        f"  - id: a1   # meu\n    dia: '{TUE}'\n    local: biblioteca\n"
        "    status: planejado # ok\n",
    )
    box.file.write_text(text)
    box.services.sync_once()
    box.tasks.end_day(ref, minutes=60, note="a: b # c", actor="app")
    after = box.file.read_text()
    for kept in ("  # curso\n", "id: a1   # meu", f"dia: '{TUE}'", "biblioteca", "trabalhado # ok"):
        assert kept in after
    assert work(box) == {"minutos": 60, "nota": "a: b # c"}
    box.tasks.undo_day(ref, actor="app")
    kept = '    minutos: 60\n    nota: "a: b # c"\n'
    assert box.file.read_text().split("## Histórico")[0].replace(kept, "").strip() == text.strip()


@pytest.mark.parametrize("typed", ["1h30", "-3", "true", "[1]"])
def test_a_detail_typed_wrong_doesnt_cost_the_plans(box, typed):
    ref = box.note([(MON, W), (TUE, P)])
    text = box.file.read_text().replace(
        "status: trabalhado", f"status: trabalhado\n    minutos: {typed}"
    )
    box.file.write_text(text)
    box.services.sync_once()
    got = box.tasks.details(ref)
    assert got["problems"] == [] and got["worked_days"][0]["minutes"] is None
    assert [t["id"] for t in box.tasks.list("today")] == [ref]


def test_worked_days_survive_finishing_and_moving(box):
    ref = box.note([(MON, W), (TUE, P), (THU, P)])
    box.tasks.move_plan(ref, "p2", WED, actor="app")
    assert days(box) == [(MON, W), (WED, P), (THU, P)]
    box.tasks.complete(ref, actor="app")
    assert days(box)[0] == (MON, W)


def test_finishing_after_ending_the_day_shows_and_undoes(box):
    ref = box.note([(TUE, P)])
    box.tasks.end_day(ref, [WED], actor="app")
    before = days(box)
    box.tasks.complete(ref, actor="app")
    assert [t["id"] for t in box.tasks.list("finished_today")] == [ref]
    box.tasks.undo_completion(ref, actor="app")
    assert before == [(TUE, W), (WED, P)]
    assert days(box) == before


# ---- undoing it ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("plans", "fields"),
    [
        ([(TUE, P)], {"minutes": 30, "note": "x; dias cancelados: p9"}),
        ([(TUE, P), (THU, P)], {}),
        ([(SUN, P), (MON, P), (THU, P)], {}),
        ([(SUN, P), (MON, P)], {"worked_on": MON}),
        ([(MON, P), (TUE, P)], {}),
    ],
)
def test_undo_gives_the_plans_back(box, plans, fields):
    ref = box.note(plans, body=BODY)
    before = box.plans
    box.tasks.end_day(ref, [WED], actor="app", **fields)
    plan = box.tasks.undoable_day(ref)
    box.tasks.undo_day(ref, plan, actor="app")
    assert box.plans[: len(before)] == before
    assert [s for _, d, s in box.plans[len(before) :]] == [X]  # the day it added
    said = {"minutos": 30, "nota": fields["note"]} if fields.get("minutes") else {}
    assert work(box) == said  # kept for ending it again, without the old progress
    box.refuses(lambda: box.tasks.undo_day(ref, plan, actor="app"))


def test_undo_of_work_that_was_not_planned(box):
    ref = box.note()
    box.tasks.end_day(ref, actor="app")
    box.tasks.undo_day(ref, actor="app")
    assert days(box) == [(TUE, X)]


def test_undo_is_refused_once_something_else_happened(box):
    ref = box.note([(TUE, P)])
    box.tasks.end_day(ref, actor="app")
    box.tasks.complete(ref, actor="app")
    box.tasks.undo_completion(ref, actor="app")
    box.refuses(lambda: box.tasks.undo_day(ref, actor="app"))
    ref = box.note([(TUE, P)])
    box.tasks.end_day(ref, actor="app")
    box.refuses(lambda: box.tasks.undo_day(ref, "outro", actor="app"))
    box.tasks.plan(ref, TUE, actor="app")
    box.refuses(lambda: box.tasks.undo_day(ref, actor="app"))


def test_legacy_undo_keeps_a_following_day_that_was_already_changed(box):
    history = f"## Histórico\n- {TUE} 08:00: trabalhada em {TUE} (p1); dias acrescentados: p2\n"
    ref = box.note([(TUE, W), (WED, X)], body=history)
    box.tasks.undo_day(ref, actor="app")
    assert days(box) == [(TUE, P), (WED, X)]


def test_time_and_note_come_back_when_the_day_is_ended_again(box):
    ref = box.note([(TUE, P)], body=BODY)
    box.tasks.end_day(ref, minutes=90, note="li 1", actor="app")
    box.tasks.undo_day(ref, actor="app")
    assert box.tasks.details(ref)["kept_work"] == {"minutes": 90, "note": "li 1"}
    box.tasks.update_subtask(ref, "Capítulo 2", done=True, actor="app")
    box.tasks.end_day(ref, actor="app")
    assert work(box) == {"minutos": 90, "nota": "li 1", "checklist": "2/4"}
    box.tasks.undo_day(ref, actor="app")
    box.tasks.end_day(ref, minutes=120, note="", actor="app")  # the total, not a sum
    assert work(box) == {"minutos": 120, "checklist": "2/4"}


def test_kept_time_goes_with_the_day_when_the_task_is_finished(box):
    ref = box.note([(TUE, P)])
    box.tasks.end_day(ref, minutes=90, actor="app")
    box.tasks.undo_day(ref, actor="app")
    box.tasks.complete(ref, actor="app")
    assert box.plans == [("p1", TUE, C)] and work(box) == {"minutos": 90}


def test_kept_time_doesnt_follow_a_plan_to_another_day(box):
    ref = box.note([(TUE, P)])
    box.tasks.end_day(ref, minutes=90, note="li 1", actor="app")
    box.tasks.undo_day(ref, actor="app")
    box.tasks.move_plan(ref, "p1", WED, actor="app")
    assert work(box) == {} and "li 1" in " ".join(box.history)


def test_moving_keeps_a_note_typed_by_hand(box):
    ref = box.note([(TUE, P)])
    text = box.file.read_text().replace("status: planejado", "status: planejado\n    nota: minha")
    box.file.write_text(text)
    box.services.sync_once()
    box.tasks.move_plan(ref, "p1", WED, actor="app")
    assert work(box) == {"nota": "minha"}


@pytest.mark.parametrize("plans", [[], [(SUN, P), (MON, P)]])
def test_kept_time_of_a_day_that_was_late_or_not_planned(box, plans):
    ref = box.note(plans)
    box.tasks.end_day(ref, minutes=25, note="a", actor="app")
    box.tasks.undo_day(ref, actor="app")
    assert box.tasks.details(ref)["kept_work"] == {"minutes": 25, "note": "a"}
    box.tasks.end_day(ref, worked_on=MON if plans else None, minutes=40, actor="app")
    (day,) = box.tasks.details(ref)["worked_days"]
    assert (day["minutes"], day["note"]) == (40, "a")
    box.tasks.undo_day(ref, actor="app")
    assert box.tasks.details(ref)["kept_work"] == {"minutes": 40, "note": "a"}


# ---- correcting it -------------------------------------------------------------------


def test_the_record_of_a_day_is_corrected_later(box):
    ref = box.note([(TUE, P)])
    box.tasks.end_day(ref, [WED], minutes=30, note="a", actor="app")
    box.clock.set(2027, 1, 7, 8, 0)
    box.tasks.update_work(ref, TUE, 75, actor="app")
    assert work(box) == {"minutos": 75, "nota": "a"}
    box.tasks.update_work(ref, "p1", None, "", actor="app")
    assert work(box) == {"minutos": 75}
    box.unchanged(lambda: box.tasks.update_work(ref, "p1", 75, "", actor="app"))
    box.tasks.update_work(ref, "p1", 0, "b", actor="app")
    assert work(box) == {"nota": "b"}
    box.refuses(lambda: box.tasks.update_work(ref, WED, 10, actor="app"), "não encontrado")


def test_the_day_that_finished_a_task_may_have_a_record(box):
    ref = box.note([(TUE, P)])
    box.tasks.complete(ref, actor="app")
    box.tasks.update_work(ref, "p1", 40, "fim", actor="app")
    assert box.plans == [("p1", TUE, C)] and work(box) == {"minutos": 40, "nota": "fim"}


# ---- waiting ------------------------------------------------------------------------


def test_waiting_takes_the_task_out_of_its_days(box):
    ref = box.note([(MON, P), (TUE, P), (THU, P)], extra=f"prazo: {FRI}")
    box.tasks.mark_waiting(ref, waiting_for="resposta da escola", follow_up_on=THU, actor="app")
    fm = box.fm
    assert [s for _, s in days(box)] == [X, X, X]
    assert (fm["status"], fm["aguardando_desde"], fm["aguardando_por"], fm["cobrar_em"]) == (
        "aguardando",
        TUE,
        "resposta da escola",
        THU,
    )
    assert fm["prazo"] == FRI
    assert box.history[-1] == f"aguardando; cobrar em {THU}; por: resposta da escola"
    for name in ("today", "overdue", "follow_up"):
        assert ref not in [t["id"] for t in box.tasks.list(name)]
    assert ref in [t["id"] for t in box.tasks.list("waiting")]
    assert ref in [t["id"] for t in box.tasks.list("deadlines")]


def test_without_a_day_there_is_no_follow_up(box):
    ref = box.note([(TUE, P)])
    box.tasks.mark_waiting(ref, actor="app")
    assert box.fm["cobrar_em"] == "não" and "aguardando_por" not in box.fm
    assert box.tasks.resolve(ref)["due_at"] is None
    assert ref not in [t["id"] for t in box.tasks.list("reminders")]


def test_worked_today_and_then_stuck(box):
    ref = box.note([(MON, P), (TUE, P), (THU, P)])
    box.tasks.mark_waiting(ref, worked_today=True, minutes=15, work_note="pedi", actor="app")
    assert days(box) == [(MON, X), (TUE, W), (THU, X)]
    assert work(box, 1) == {"minutos": 15, "nota": "pedi"}
    assert box.tasks.undoable_day(ref) is None


def test_the_follow_up_day_asks_until_it_is_answered(box):
    ref = box.note([(TUE, P)])
    box.tasks.mark_waiting(ref, follow_up_on=WED, actor="app")
    box.clock.set(2027, 1, 7, 8, 0)
    assert ref in [t["id"] for t in box.tasks.list("follow_up")]
    box.tasks.still_waiting(ref, FRI, actor="app")
    assert (box.fm["aguardando_desde"], box.fm["cobrar_em"]) == (TUE, FRI)
    assert ref not in [t["id"] for t in box.tasks.list("follow_up")]
    box.tasks.resume(ref, days=[THU, FRI], actor="app")
    fm = box.fm
    assert fm["status"] == "aberta"
    assert not {"aguardando_desde", "aguardando_por", "cobrar_em"} & set(fm)
    assert days(box) == [(TUE, X), (THU, P), (FRI, P)]


def test_a_deadline_never_passes_in_silence(box):
    ref = box.note([(TUE, P)], extra=f"prazo: {WED}")
    box.tasks.mark_waiting(ref, actor="app")
    assert ref not in [t["id"] for t in box.tasks.list("follow_up")]
    box.clock.set(2027, 1, 6, 8, 0)
    assert ref in [t["id"] for t in box.tasks.list("follow_up")]


def test_changing_a_wait_changes_only_what_is_given(box):
    ref = box.note()
    box.tasks.mark_waiting(ref, waiting_for="A", follow_up_on=THU, actor="app")
    box.clock.set(2027, 1, 6, 8, 0)
    box.tasks.mark_waiting(ref, waiting_for="B", actor="app")
    assert (box.fm["aguardando_desde"], box.fm["cobrar_em"]) == (TUE, THU)
    box.tasks.mark_waiting(ref, follow_up_on="não", actor="app")
    assert (box.fm["aguardando_por"], box.fm["cobrar_em"]) == ("B", "não")
    box.unchanged(lambda: box.tasks.mark_waiting(ref, waiting_for="B", actor="app"))
    box.tasks.mark_waiting(ref, waiting_for="", actor="app")
    assert "aguardando_por" not in box.fm


@pytest.mark.parametrize("day", [TUE, MON, "2027-02-30", "amanhã"])
def test_a_follow_up_day_must_be_to_come(box, day):
    ref = box.note([(TUE, P)])
    box.refuses(lambda: box.tasks.mark_waiting(ref, follow_up_on=day, actor="app"))


@pytest.mark.parametrize(
    ("line", "due", "again"),
    [
        ("cobrar_em: 5 dias", "2027-01-06 09:00", "2027-01-10"),
        ("", "2027-01-04 09:00", "2027-01-08"),  # the default, as it always was
        ("cobrar_em: 2027-01-07", "2027-01-07 09:00", "2027-01-08"),
        ("cobrar_em: '2027-01-07'", "2027-01-07 09:00", "2027-01-08"),
        ("cobrar_em: não", None, "2027-01-08"),
    ],
)
def test_every_way_to_write_the_follow_up(box, line, due, again):
    ref = box.note(status="aguardando", extra=f"aguardando_desde: {OLD}\n{line}")
    assert box.tasks.resolve(ref)["due_at"] == due
    box.tasks.still_waiting(ref, actor="app")
    assert (box.fm["aguardando_desde"], box.fm["cobrar_em"]) == (OLD, again)


def test_plans_an_older_app_left_on_a_waiting_task(box):
    extra = f"aguardando_desde: {MON}\ncobrar_em: não"
    ref = box.note([(MON, P), (TUE, P), (THU, P)], status="aguardando", extra=extra)
    assert all(t["id"] != ref for t in box.tasks.list("today") + box.tasks.list("overdue"))
    box.tasks.resume(ref, days=[TUE], actor="app")
    assert days(box) == [(MON, X), (TUE, P), (THU, P)]


# ---- follow-up notifications -------------------------------------------------------


class Sender:
    enabled = True

    def has_devices(self):
        return True

    def send(self, payload):
        return "ok"


def engine(box) -> ReminderEngine:
    svc = box.services
    svc.db.execute("UPDATE finance_transactions SET state = 'confirmada'")
    svc.db.execute("UPDATE tasks SET status = 'feita' WHERE id IS NOT 'curso123'")
    return ReminderEngine(svc.db, svc.runtime, Sender(), svc.checkins)


def at(day: str, hour: int, minute: int = 0) -> dt.datetime:
    return dt.datetime.combine(dt.date.fromisoformat(day), dt.time(hour, minute), tzinfo=TZ)


def test_a_follow_up_notifies_once_per_day_asked(box):
    ref = box.note(extra='lembrar: "07:00"')
    box.tasks.mark_waiting(ref, waiting_for="Fulano", follow_up_on=WED, actor="app")
    eng = engine(box)
    assert eng.run(at(TUE, 20)) == [] and eng.run(at(WED, 7, 10)) == []  # quiet until 07:30
    (sent,) = eng.run(at(WED, 7, 30))
    assert sent["body"] == "Aguardando Fulano há 1 dia"
    assert [a["action"] for a in sent["actions"]] == ["resume", "still_waiting"]
    box.services.sync_once()
    assert eng.run(at(WED, 7, 31)) == []

    box.clock.set(2027, 1, 6, 8, 0)
    old = sent["occurrence"]
    box.tasks.apply_action(ref, "still_waiting", occurrence=old, actor="app")
    assert box.fm["cobrar_em"] == "2027-01-09"  # the default interval
    assert eng.run(at(WED, 12)) == []
    box.refuses(lambda: box.tasks.apply_action(ref, "resume", occurrence=old, actor="app"))
    (sent,) = eng.run(at("2027-01-09", 8))
    box.clock.set(2027, 1, 9, 8, 5)
    box.tasks.apply_action(ref, "resume", occurrence=sent["occurrence"], actor="app")
    assert box.fm["status"] == "aberta" and days(box) == [("2027-01-09", P)]


def test_old_reminder_cannot_complete_a_follow_up_at_the_same_minute(box):
    ref = box.note(extra=f"quando: {TUE} 10:00")
    (sent,) = engine(box).run(at(TUE, 10))
    box.clock.set(2027, 1, 5, 10, 1)
    box.tasks.mark_waiting(ref, follow_up_in="1 hora", actor="app")
    due = sent["occurrence"]
    assert box.tasks.resolve(ref)["due_at"] == due
    box.refuses(
        lambda: box.tasks.apply_action(ref, "done", occurrence=due, actor="app"),
        "outra ocorrência",
    )
    box.tasks.apply_action(ref, "still_waiting", occurrence=due, actor="app")
    assert box.fm["status"] == "aguardando"


def test_follow_up_can_resume_an_old_series_on_its_original_schedule(box):
    extra = f"aguardando_desde: {MON}\ncobrar_em: {TUE}\nquando: {WED}\nrepetir: FREQ=WEEKLY"
    ref = box.note(status="aguardando", extra=extra, mode="recorrente")
    (sent,) = engine(box).run(at(TUE, 9))
    box.tasks.apply_action(ref, "resume", occurrence=sent["occurrence"], actor="app")
    assert box.fm["status"] == "aberta" and box.fm["quando"] == WED
    assert "planejamentos" not in box.fm


def test_without_a_follow_up_nothing_notifies(box):
    ref = box.note([(TUE, P)], extra=f"quando: {WED} 10:00")
    box.tasks.mark_waiting(ref, actor="app")
    assert engine(box).run(at(FRI, 12)) == []
    assert box.fm["quando"] == f"{WED} 10:00"


def test_a_restart_reads_it_all_again(box):
    ref = box.note([(TUE, P)], body=BODY)
    box.tasks.end_day(ref, [WED], minutes=50, actor="app")
    before = box.tasks.rows("t.id = ?", (ref,))
    # As the index is right after migrating from the previous version.
    box.services.db.execute("UPDATE tasks SET checklist_total = 0")
    box.services.db.execute("UPDATE task_plans SET minutes = NULL")
    box.services.indexer._rule_roots = None  # what a start does
    box.services.indexer.apply_path_rules()
    again = box.tasks.rows("t.id = ?", (ref,))
    assert again[0]["checklist_total"] == 4 and again[0]["plans"] == before[0]["plans"]
    box.services.indexer.reindex_all()
    assert box.tasks.rows("t.id = ?", (ref,))[0]["plans"] == before[0]["plans"]
