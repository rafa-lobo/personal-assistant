"""Semana, Amanhã and undoing a change of days. Invented data."""

from __future__ import annotations

import datetime as dt
import re

import pytest

from assistant.checkin.workday import Holidays
from assistant.mcp_server.tools import VaultTools
from assistant.tasks.week import next_week_day, tomorrow_board, week_board

from .test_task_index import task
from .test_task_rules import FRI, MON, SUN, THU, TUE, WED, Box, C, P, W, X
from .test_task_screens import SCRIPT, Web

TODAY = dt.date(2027, 1, 5)  # a Tuesday
LAST, AFTER = "2027-01-12", "2027-01-13"  # D+7 and the day after
NONE = Holidays()


@pytest.fixture
def box(services, clock, vault_dir):
    clock.install(services)
    return Box(services, clock, vault_dir)


@pytest.fixture
def web(logged_client, clock, vault_dir):
    clock.install(logged_client.app.state.services)
    return Web(logged_client, clock, vault_dir)


# ---- the week --------------------------------------------------------------------------


@pytest.mark.parametrize("away", range(7))
def test_the_next_monday_is_always_in_sight(away):
    today = TODAY + dt.timedelta(days=away)
    week = week_board([], today, NONE)
    (marked,) = [d.day for d in week.days if d.next_week]
    assert len(week.days) == 8 and marked.weekday() == 0 and marked > today


def test_next_week_starts_after_a_holiday():
    monday = dt.date(2027, 1, 11)
    assert next_week_day(TODAY, Holidays({monday: "Feriado"})) == dt.date(2027, 1, 12)
    both = Holidays({monday: "", dt.date(2027, 1, 12): ""})
    assert next_week_day(TODAY, both) == monday  # no working day in sight
    assert next_week_day(dt.date(2027, 1, 4), Holidays({monday: ""})) == monday


def where(**fields) -> list[str]:
    plans = fields.pop("plans", ())
    week = week_board([task("T", *plans, **fields)], TODAY, NONE)
    out = [d.day.isoformat() for d in week.days if d.tasks]
    return out + [n for n in ("late", "unplanned", "later", "broken") if getattr(week, n)]


@pytest.mark.parametrize(
    ("fields", "places"),
    [
        ({}, ["unplanned"]),
        ({"plans": [(TUE, P), (THU, P), (LAST, P)]}, [TUE, THU, LAST]),
        ({"plans": [(THU, P), (AFTER, P)]}, [THU]),
        ({"plans": [(AFTER, P)]}, ["later"]),
        ({"plans": [(MON, P)]}, ["late"]),
        ({"plans": [(MON, P), (THU, P)]}, [THU, "late"]),
        ({"plans": [(MON, P), (TUE, P)]}, [TUE]),  # planned today: not late, as in Hoje
        ({"deadline": TUE}, ["late"]),
        ({"deadline": TUE, "plans": [(THU, P)]}, [THU]),
        ({"deadline": TUE, "plans": [(TUE, W)]}, ["unplanned"]),  # worked today, goes on
        ({"plans": [(TUE, X), (WED, C)]}, ["unplanned"]),
        ({"status": "aguardando", "plans": [(THU, P)], "deadline": TUE}, []),
        ({"status": "feita", "plans": [(TUE, C)]}, []),
        ({"form": "matinal"}, []),
        ({"mode": "recorrente", "deadline": LAST}, ["unplanned"]),
        ({"mode": "recorrente", "deadline": AFTER}, []),
        ({"mode": "recorrente", "due_at": f"{LAST} 09:00"}, ["unplanned"]),
        ({"mode": "recorrente", "deadline": AFTER, "plans": [(THU, P)]}, []),
        ({"invalid_fields": "planejamentos"}, ["broken"]),
        ({"invalid_fields": "prazo", "plans": [(THU, P)]}, [THU]),
        ({"invalid_fields": "prazo", "plans": [(MON, P)]}, ["late"]),
        ({"invalid_fields": "prazo"}, ["broken"]),
    ],
)
def test_where_a_task_is_in_the_week(fields, places):
    assert where(**fields) == places


def test_what_to_plan_is_in_order():
    rows = [
        task("b", created_at="2027-01-02"),
        task("a", category="prioritario"),
        task("prazo", deadline="2027-01-20"),
        task("logo", deadline=FRI),
        task("longe", ("2027-03-01", P)),
        task("perto", (AFTER, P)),
    ]
    week = week_board(rows, TODAY, NONE)
    assert [t["title"] for t in week.unplanned] == ["logo", "prazo", "a", "b"]
    assert [p.task["title"] for p in week.later] == ["perto", "longe"] and week.to_plan == 6


# ---- tomorrow ---------------------------------------------------------------------------


def test_tomorrow_has_each_task_once():
    rows = [
        task("planejada", (WED, P), deadline=WED, due_at=f"{WED} 10:00"),
        task("vence", (TUE, P), deadline=WED),
        task("aviso", due_at=f"{WED} 10:00"),
        task("cobrar", status="aguardando", due_at=f"{WED} 09:00"),
        task("atrasada", (MON, P)),
        task("depois", (THU, P), due_at=f"{THU} 09:00"),
        task("feita", (WED, P), status="feita"),
        task("rotina", (WED, P), form="matinal"),
    ]
    out = tomorrow_board(rows, TODAY)
    titles = [[t["title"] for t in g] for g in (out.planned, out.due, out.notices, out.open_today)]
    assert titles == [["planejada"], ["vence"], ["cobrar", "aviso"], ["atrasada", "vence"]]


def test_friday_is_followed_by_saturday():
    assert tomorrow_board([], dt.date(2027, 1, 8)).day == dt.date(2027, 1, 9)


# ---- undoing a change of days ----------------------------------------------------------


@pytest.mark.parametrize(
    ("plans", "change", "guards"),
    [
        ([(TUE, P)], ("move_plan", "p1", THU), {}),
        ([(TUE, P), (THU, P)], ("move_plan", "p1", THU), {}),  # the two had become one
        ([(SUN, P), (MON, P), (FRI, P)], ("replan", THU), {"plan": "p1", "from_day": SUN}),
        ([(SUN, P), (MON, P), (FRI, P)], ("replan", FRI), {"plan": "p1", "from_day": SUN}),
        ([(TUE, P)], ("plan", [THU, FRI]), {}),
        ([(TUE, P), (THU, P)], ("cancel_plan", "p2"), {}),
        ([(MON, W), (TUE, P)], ("cancel_plan", "p2"), {}),
    ],
)
def test_undo_puts_the_days_back(box, plans, change, guards):
    ref = box.note(plans)
    before = {p for p in box.plans}
    name, *args = change
    done = getattr(box.tasks, name)(ref, *args, actor="app", **guards)
    assert {p for p in box.plans} != before
    box.tasks.undo_planning(ref, done.undo, actor="app")
    after = {p for p in box.plans}
    assert before <= after and {s for _, _, s in after - before} <= {X}
    assert "mudança de dias desfeita" in box.history[-1]
    box.refuses(lambda: box.tasks.undo_planning(ref, done.undo, actor="app"), "mudaram")


def test_undo_brings_back_the_time_that_moving_cleared(box):
    ref = box.note([(TUE, P)])
    box.tasks.end_day(ref, minutes=30, note="li", actor="app")
    box.tasks.undo_day(ref, actor="app")
    done = box.tasks.move_plan(ref, "p1", THU, actor="app")
    box.tasks.undo_planning(ref, done.undo, actor="app")
    assert box.tasks.details(ref)["kept_work"] == {"minutes": 30, "note": "li"}


def test_undo_is_refused_when_the_days_changed_since(box):
    ref = box.note([(TUE, P)])
    done = box.tasks.move_plan(ref, "p1", THU, actor="app")
    box.tasks.plan(ref, FRI, actor="app")
    box.refuses(lambda: box.tasks.undo_planning(ref, done.undo, actor="app"), "mudaram")


@pytest.mark.parametrize("undo", ["", "x", "{}", "[]", '{"antes":[[1]],"novos":[],"marca":"x"}'])
def test_an_undo_that_makes_no_sense_is_refused(box, undo):
    ref = box.note([(TUE, P)])
    box.refuses(lambda: box.tasks.undo_planning(ref, undo, actor="app"))


def test_a_change_that_changed_nothing_has_no_undo(box):
    ref = box.note([(TUE, P)])
    assert box.tasks.plan(ref, TUE, actor="app").undo is None


# ---- the screens ------------------------------------------------------------------------


def test_semana_shows_every_day_even_empty(web):
    ref = web.note("Vários dias", [WED, FRI])
    html = web.client.get("/tarefas/semana").text
    html = html[html.index('class="week-days') :]
    boxes = re.findall(r'data-day="([^"]+)" data-drop>(.*?)</section>', html, re.S)
    groups = {day: re.findall(r'data-row="([^"]+)"', inner) for day, inner in boxes}
    days = [(TODAY + dt.timedelta(days=n)).isoformat() for n in range(8)]
    assert list(groups) == days
    assert groups[WED] == [ref] == groups[FRI] and groups[THU] == []
    assert html.count(">Próxima semana<") == 1 and html.count("Fim de semana") == 2
    assert html.count('class="week-pair"') == 1


@pytest.mark.parametrize("day", [(2027, 1, 9), (2027, 1, 10)])
def test_on_a_weekend_semana_is_an_even_grid(web, day):
    web.clock.set(*day, 9, 0)
    html = web.client.get("/tarefas/semana").text
    assert "week-days even" in html and "week-pair" not in html


def test_each_device_keeps_how_semana_looks(web):
    def look() -> str:
        return re.search(r"week-page view-(\w+)", web.client.get("/tarefas/semana").text).group(1)

    assert look() == "colunas"
    for chosen in ("grade", "inventada", "colunas"):
        web.client.post("/tarefas/semana/vista", data={"vista": chosen})
        assert look() == ("grade" if chosen == "inventada" else chosen)


def test_semana_says_the_project(web):
    ref = web.note("Armários", [TUE], extra='area: "[[2. Areas/Casa/_Casa|Casa]]"\n')
    html = web.client.get("/tarefas/semana").text
    card = html[html.index(f'data-row="{ref}"') :]
    assert '<span class="place">Casa</span>' in card[: card.index("</li>")]


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("/tarefas", "Outras"),
        ("/tarefas/semana?f=planejar", "Outras"),
        ("/tarefas/prazos", "Prazos"),
        ("/tarefas/lembretes", "Lembretes"),
        ("/tarefas/outras", "Aguardando"),
        ("/tarefas/outras?f=recorrentes", "Recorrentes"),
        ("/tarefas/outras?f=inventada", "Aguardando"),
    ],
)
def test_the_fourth_section_has_the_name_of_the_one_on_screen(web, url, name):
    html = web.client.get(url).text
    menu = html[html.index("data-menu") : html.index("</details>", html.index("data-menu"))]
    assert f'class="more-name">{name}<' in menu and menu.count("<a href=") == 5
    assert ("<summary aria-current" in menu) == (name != "Outras")


def test_semana_names_holidays(web):
    web.clock.set(2026, 12, 30, 9, 0)
    assert "Confraternização Universal" in web.client.get("/tarefas/semana").text


def test_a_long_title_wraps_up_to_a_limit(web):
    ref = web.note("palavra " * 40, [TUE])
    html = web.client.get("/tarefas/semana").text
    html = html[html.index(f'data-row="{ref}"') :]
    shown = html[html.index('week-title">') + 12 :].split("<")[0]
    assert 100 < len(shown) <= 120 and shown.endswith("…")


def test_the_calendar_icon_knows_what_it_is_about(web):
    planned, late, free = web.note("A", [WED, FRI]), web.note("B", [MON]), web.note("C")
    far = web.note("D", ["2027-03-01"])

    def actions(url: str) -> list[str]:
        html = web.client.get(url).text
        return [a for a in ("move", "replan", "plan", "cancel_plan") if f'value="{a}"' in html]

    assert actions(f"/t/{planned}/dia/p2/painel") == ["move", "plan", "cancel_plan"]
    assert actions(f"/t/{late}/dias/painel") == ["replan"]
    assert actions(f"/t/{free}/dias") == ["plan"]
    assert actions(f"/t/{far}/dia/p1") == ["move", "plan", "cancel_plan"]
    assert web.client.get(f"/t/{planned}/dia/outro/painel").status_code == 404
    assert "próxima semana" in web.client.get(f"/t/{free}/dias").text


def test_a_drop_says_where_it_went_and_how_to_undo(web):
    ref = web.note("A", [TUE])
    out = web.act(ref, "move", plano="p1", dia=WED).json()
    assert out["message"] == "Movida para amanhã"
    undo = {k: v for k, v in out["undo"].items() if k != "url"}
    assert web.client.post(out["undo"]["url"], data=undo, headers=SCRIPT).json()["ok"]
    assert web.fm(ref)["planejamentos"][0]["dia"] == TUE
    assert web.act(ref, "plan", dia=FRI).json()["message"] == "Planejada para sex 08/01"


@pytest.mark.parametrize(
    ("dia", "days", "said"),
    [("sem", [], "sem dia"), (WED, [WED], "para amanhã"), ("", [TUE], "para hoje")],
)
def test_quick_add_for_a_day_or_none(web, dia, days, said):
    data = {"titulo": "Nova", "dia": dia}
    out = web.client.post("/tarefas/nova", data=data, headers=SCRIPT).json()
    assert out["message"] == f"Tarefa criada {said}"
    assert [p["dia"] for p in web.fm(out["id"]).get("planejamentos") or []] == days


@pytest.mark.parametrize("dia", [MON, "2027-02-30", "x"])
def test_quick_add_refuses_a_day_that_makes_no_sense(web, dia):
    data = {"titulo": "Nova", "dia": dia}
    assert web.client.post("/tarefas/nova", data=data, headers=SCRIPT).status_code == 422


def test_amanha_passes_what_is_left_of_today(web):
    existing = set(web.groups("/tarefas/amanha").get("abertas", []))
    today, late = web.note("Hoje", [TUE]), web.note("Atrasada", [SUN, MON])
    assert set(web.groups("/tarefas/amanha")["abertas"]) - existing == {today, late}
    assert web.act(today, "move", plano="p1", dia_origem=TUE, dia=WED).json()["ok"]
    assert web.act(late, "replan", plano="p1", dia_origem=SUN, dia=WED).json()["ok"]
    groups = web.groups("/tarefas/amanha")
    assert set(groups["amanha"]) == {today, late}
    assert set(groups["abertas"]) == existing | {late}  # the other past plan remains
    assert "Amanhã: 2 tarefas" in web.client.get("/").text
    assert "Amanhã: 2 tarefas" not in web.client.get("/tarefas").text


# ---- MCP ------------------------------------------------------------------------------


def test_planning_a_week_by_mcp(services, clock):
    clock.install(services)
    tools = VaultTools(services)
    ref = tools.create_task(title="Solta", planned_days=[], actor="Claude")["id"]
    week = tools.week_plan()
    assert week["next_week_day"] == "2027-01-11" and len(week["days"]) == 8
    assert ref in [t["id"] for t in week["unplanned"]]
    planned = tools.plan_task(ref, [week["next_week_day"]], actor="Claude")
    monday = next(d for d in tools.week_plan()["days"] if d["day"] == "2027-01-11")
    assert [t["id"] for t in monday["tasks"]] == [ref] and monday["weekday"] == "segunda-feira"
    tools.undo_task_planning(ref, planned["undo"], actor="Claude")
    assert ref in [t["id"] for t in tools.week_plan()["unplanned"]]
    tools.plan_task(ref, [WED], actor="Claude")
    assert [t["id"] for t in tools.tomorrow_plan()["planned"]] == [ref]
