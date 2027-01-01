"""The task screens: groups, badges at their boundaries, actions and escaping. Invented data."""

from __future__ import annotations

import datetime as dt
import re
from html import unescape

import pytest

from assistant.vault.frontmatter import Document, to_jsonable
from assistant.web import task_view

TODAY = dt.date(2027, 1, 5)  # a Tuesday
MON, TUE, WED, THU, FRI = (f"2027-01-{n:02d}" for n in range(4, 9))
SCRIPT = {"X-Task-Request": "1"}


@pytest.fixture
def web(logged_client, clock, vault_dir):
    clock.install(logged_client.app.state.services)
    return Web(logged_client, clock, vault_dir)


class Web:
    def __init__(self, client, clock, root):
        self.client, self.clock, self.root = client, clock, root
        self.tasks = client.app.state.tasks
        self.count = 0

    def note(
        self, title="Tarefa", plans=(), status="aberta", extra="", *, mode="unica", body=""
    ) -> str:
        self.count += 1
        ref = f"tela{self.count:04d}"
        text = f"tipo: tarefa\nid: {ref}\ntitulo: {title}\nstatus: {status}\nmodo: {mode}\n{extra}"
        if plans:
            text += "planejamentos:\n"
            for n, day in enumerate(plans, 1):
                text += f"  - id: p{n}\n    dia: {day}\n    status: planejado\n"
        (self.root / f"0. Inbox/Tarefas/{ref}.md").write_text(f"---\n{text}---\n{body}")
        self.client.app.state.services.sync_once()
        return ref

    def fm(self, ref: str) -> dict:
        path = self.root / self.tasks.resolve(ref)["path"]
        return to_jsonable(Document.parse(path.read_text()).data())

    def act(self, ref: str, action: str, **data):
        if action in ("complete", "undo"):
            data.setdefault("ocorrencia", self.tasks.details(ref)["token"])
        if action == "end_day":
            data.setdefault("versao_planos", self.tasks.details(ref)["plans_version"])
        if action in ("check_item", "edit_item", "remove_item"):
            data.setdefault("visto_checklist", self.tasks.details(ref)["checklist_version"])
        return self.client.post(f"/t/{ref}/acao", data={"action": action, **data}, headers=SCRIPT)

    def groups(self, url: str) -> dict[str, list[str]]:
        html = self.client.get(url).text
        board = html[html.index('id="task-board"') :]
        out = {}
        for name, inner in re.findall(
            r'<section data-group="([^"]+)">(.*?)</section>', board, re.S
        ):
            out[name] = re.findall(r'data-row="([^"]+)"', inner)
        return out

    def row(self, url: str, ref: str) -> str:
        html = self.client.get(url).text
        found = re.search(rf'<li class="task-row[^"]*" data-row="{ref}">.*?</li>', html, re.S)
        return " ".join(unescape(re.sub(r"<[^>]+>", " ", found.group(0))).split())


# ---- badges --------------------------------------------------------------------


def row(deadline=None, *days, status="aberta") -> dict:
    plans = [{"id": str(n), "day": d, "status": "planejado"} for n, d in enumerate(days)]
    return {"deadline": deadline, "plans": plans, "status": status, "form": None, "mode": "unica"}


@pytest.mark.parametrize(
    ("deadline", "text", "tone"),
    [
        ("2026-12-31", "Venceu há 5 dias", "red"),
        ("2027-01-03", "Venceu há 2 dias", "red"),
        (MON, "Venceu há 1 dia", "red"),
        (TUE, "Vence hoje", "orange"),
        (WED, "Vence amanhã", "yellow"),
        (THU, "Até qui 07/01 · em 2 dias", "plain"),
        (FRI, "Até sex 08/01 · em 3 dias", "plain"),
        ("2028-06-15", "Até qui 15/06/2028 · em 527 dias", "plain"),
    ],
)
def test_deadline_badge(deadline, text, tone):
    badge = task_view.deadline_badge(row(deadline), TODAY)
    assert (badge.text, badge.tone) == (text, tone)


def test_short_deadline_badge_and_no_badge():
    assert task_view.deadline_badge(row(FRI), TODAY).text.startswith("Até sex 08/01")
    assert task_view.deadline_badge(row(), TODAY) is None


def test_the_year_is_left_out_across_new_year():
    badge = task_view.deadline_badge(row(FRI), dt.date(2026, 12, 31))
    assert badge.text.startswith("Até sex 08/01")


@pytest.mark.parametrize(
    ("deadline", "days", "labels"),
    [
        (None, (), ["Sem dia"]),
        (FRI, (TUE, WED), ["Hoje", "Amanhã"]),
        (None, (WED, THU, FRI), ["Amanhã", "Quinta", "Sexta"]),
        (WED, (MON, THU), ["Planejada após o prazo", "Ontem", "Quinta · após o prazo"]),
        (WED, (TUE, THU), ["Hoje", "Quinta · após o prazo"]),
    ],
)
def test_plans_badges(deadline, days, labels):
    assert [b.text for b in task_view.plans_badges(row(deadline, *days), TODAY)] == labels


@pytest.mark.parametrize(
    ("day", "text"),
    [
        (None, "Sem prazo"),
        (dt.date(2027, 1, 3), "Venceu · dom 03/01"),
        (TODAY, "Hoje · ter 05/01"),
        (dt.date(2027, 1, 6), "Amanhã · qua 06/01"),
        (dt.date(2027, 1, 8), "Sex 08/01 · em 3 dias"),
    ],
)
def test_deadline_heading(day, text):
    assert task_view.deadline_heading(day, TODAY) == text


def test_day_buttons():
    labels = [label for _, label, _ in task_view.day_choices(TODAY)]
    assert labels == ["Hoje", "Amanhã", "Qui 07", "Sex 08", "Sáb 09", "Dom 10", "Seg 11", "Ter 12"]


# ---- screens --------------------------------------------------------------------


def test_the_course_example_on_both_screens(web):
    ref = web.note("Estudar a seção 3", [TUE, WED], extra=f"prazo: {FRI}\n")
    today = web.row("/tarefas", ref)
    assert "Até sex 08/01 · em 3 dias" in today and "Inbox" in today
    assert "Amanhã" not in today, "planned days are only on Prazos"
    deadlines = web.groups("/tarefas/prazos")
    assert deadlines[FRI] == [ref]
    on_prazos = web.row("/tarefas/prazos", ref)
    assert "Hoje" in on_prazos and "Amanhã" in on_prazos and "Até sex" not in on_prazos
    assert ref not in str(web.groups("/tarefas/lembretes"))


@pytest.mark.parametrize("url", ["/", "/tarefas"])
def test_hoje_groups_and_never_twice(web, url):
    late = web.note("Atrasada", ["2027-01-02", MON])
    today = web.note("De hoje", [MON, TUE], extra=f"prazo: {MON}\n")
    due = web.note("Vence", extra=f"prazo: {TUE}\n")
    future = web.note("Depois", [THU], extra=f"prazo: {MON}\n")
    groups = web.groups(url)
    assert {late, due, future} <= set(groups["atrasados"])
    assert groups["hoje"] == [today]
    every = [ref for refs in groups.values() for ref in refs]
    assert len(every) == len(set(every))


def test_only_late_rows_have_the_replan_icon(web):
    late = web.note("Atrasada", [MON])
    fine = web.note("Em dia", [TUE])
    for url in ("/tarefas", "/tarefas/prazos"):
        html = web.client.get(url).text
        assert f"/t/{late}#replanejar" in html and f"/t/{fine}#replanejar" not in html


def test_old_tasks_wait_in_lembretes_and_hoje_links_there(web):
    groups = web.groups("/tarefas")
    assert "l1g4r4st" in groups["atrasados"]
    html = web.client.get("/").text
    assert "5 lembretes até hoje" in html and 'href="/tarefas/lembretes"' in html
    shown = web.groups("/tarefas/lembretes")
    assert "l1g4r4st" in shown["Anteriores"] and "rotinas" in shown
    assert "l1g4r4st" in web.groups("/tarefas/prazos")["sem-prazo"]


def test_home_keeps_its_blocks(web):
    html = web.client.get("/").text
    places = [html.index(f'id="hoje-{n}"') for n in ("checkins", "tarefas", "financas", "habitos")]
    assert places == sorted(places) and "data-quick-add" in html


@pytest.mark.parametrize(
    ("url", "current"),
    [
        ("/tarefas", "/tarefas"),
        ("/tarefas/prazos", "/tarefas/prazos"),
        ("/tarefas/lembretes", "/tarefas/lembretes"),
        ("/tarefas/outras?f=feitas", "/tarefas/outras"),
    ],
)
def test_navigation_marks_the_section_in_both_layouts(web, url, current):
    html = web.client.get(url).text
    for block in ('class="sections task-sections"', 'class="side-sub"'):
        part = html[html.index(block) :]
        part = part[: part.index("</nav>" if "sections" in block else "</div>")]
        found = re.findall(r'href="([^"]+)" aria-current="page"', part)
        assert [link.partition("?")[0] for link in found] == [current]


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("/tarefas?f=aguardando", "/tarefas/outras?f=aguardando"),
        ("/tarefas?f=proximas", "/tarefas/prazos"),
        ("/tarefas/nova", "/tarefas?nova=1"),
        ("/t/rg7pl4nt/editar", "/t/rg7pl4nt"),
    ],
)
def test_old_addresses_still_lead_somewhere(web, old, new):
    assert web.client.get(old, follow_redirects=False).headers["location"] == new


def test_details_use_buttons_instead_of_dropdowns(web):
    ref = web.note("Detalhes", [TUE, WED])
    html = web.client.get(f"/t/{ref}/painel").text
    assert "<select" not in html and "<html" not in html
    for words in (
        "Também planejar",
        "Mover",
        "Cancelar planejamento",
        "Cancelar tarefa",
        "Concluir tarefa",
    ):
        assert words in html
    assert "Desfazer a conclusão" not in html


# ---- actions --------------------------------------------------------------------


def test_quick_add_is_general_for_today_without_reminder(web):
    ref = web.client.post("/tarefas/nova", data={"titulo": "Comprar pão"}, headers=SCRIPT).json()[
        "id"
    ]
    fm = web.fm(ref)
    assert fm["categoria"] == "geral" and "quando" not in fm and "prazo" not in fm
    assert [p["dia"] for p in fm["planejamentos"]] == [TUE]
    assert web.groups("/tarefas")["hoje"] == [ref]


def test_quick_add_without_script_returns_to_its_page(web):
    data = {"titulo": "Sem script", "volta": "/tarefas/prazos"}
    r = web.client.post("/tarefas/nova", data=data, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/tarefas/prazos?msg=")


@pytest.mark.parametrize(
    "volta", ["//evil.example", "https://evil.example", "/\\evil.example", "/\t/evil.example"]
)
def test_the_way_back_stays_in_the_app(web, volta):
    data = {"titulo": "Volta", "volta": volta}
    r = web.client.post("/tarefas/nova", data=data, follow_redirects=False)
    where = r.headers["location"]
    assert where.startswith("/") and not where.startswith("//") and "\t" not in where


def test_every_planning_action(web):
    ref = web.note("Ações", [TUE])
    assert web.act(ref, "plan", dia=THU).json()["ok"]
    assert "já estava" in web.act(ref, "plan", dia=THU).json()["message"]
    assert web.act(ref, "move", plano="p1", dia="outro", outro_dia=WED).json()["ok"]
    assert [p["dia"] for p in web.fm(ref)["planejamentos"]] == [WED, THU]
    assert web.act(ref, "cancel_plan", plano="p1", motivo="folga").json()["ok"]
    assert web.act(ref, "categoria", categoria="importante").json()["ok"]
    assert web.act(ref, "prazo", dia=FRI).json()["ok"]
    fm = web.fm(ref)
    assert (fm["categoria"], fm["prazo"]) == ("importante", FRI) and "quando" not in fm
    assert web.act(ref, "prazo", dia="").json()["ok"] and web.fm(ref).get("prazo") is None
    assert web.act(ref, "cancel").json()["ok"] and web.fm(ref)["status"] == "cancelada"


def test_replanning_from_the_screen(web):
    ref = web.note("Atrasada", [MON])
    assert web.act(ref, "replan", plano="p1", dia_origem=MON, dia=THU).json()["ok"]
    assert ref not in str(web.groups("/tarefas"))


def test_stale_move_form_preserves_the_current_plan_day(web):
    ref = web.note("Mover", [TUE])
    assert web.act(ref, "move", plano="p1", dia_origem=TUE, dia=WED).json()["ok"]
    result = web.act(ref, "move", plano="p1", dia_origem=TUE, dia=THU)
    assert not result.json()["ok"] and "dia do planejamento mudou" in result.json()["message"]
    assert [p["dia"] for p in web.fm(ref)["planejamentos"]] == [WED]


def test_completed_task_keeps_a_neutral_deadline(web):
    ref = web.note("Fechar relatório", [TUE], extra=f"prazo: {MON}\n")
    assert "Venceu há 1 dia" in web.row("/tarefas", ref)
    assert web.act(ref, "complete").json()["ok"]
    completed = web.row("/tarefas", ref)
    assert "Prazo · seg 04/01" in completed and "Venceu" not in completed


def test_the_circle_finishes_and_offers_undo(web):
    ref = web.note("Círculo", [TUE, FRI])
    out = web.act(ref, "complete").json()
    assert out["ok"] and out["undo"]["ocorrencia"]
    assert web.groups("/tarefas")["concluidas"] == [ref]
    assert ref not in str(web.groups("/tarefas/prazos"))
    back = {"action": "undo", "ocorrencia": out["undo"]["ocorrencia"]}
    assert web.client.post(out["undo"]["url"], data=back, headers=SCRIPT).json()["ok"]
    assert web.groups("/tarefas")["hoje"] == [ref]


def test_a_double_tap_finishes_one_occurrence(web):
    token = web.tasks.details("rg7pl4nt")["token"]
    assert web.act("rg7pl4nt", "complete", ocorrencia=token).json()["ok"]
    after = web.fm("rg7pl4nt")
    again = web.act("rg7pl4nt", "complete", ocorrencia=token)
    assert again.status_code == 422 and "mudou" in again.json()["message"]
    assert web.fm("rg7pl4nt") == after


@pytest.mark.parametrize(
    ("action", "data", "says"),
    [
        ("plan", {"dia": MON}, "passado"),
        ("plan", {"dia": "2027-02-30"}, "não existe"),
        ("plan", {"dia": "outro"}, "scolha uma data"),
        ("categoria", {"categoria": "urgente"}, "inválid"),
        ("complete", {"ocorrencia": ""}, "tualize"),
        ("nada", {}, "desconhecida"),
    ],
)
def test_refusals_are_said_and_write_nothing(web, action, data, says):
    ref = web.note("Recusa")
    before = web.fm(ref)
    r = web.act(ref, action, **data)
    assert r.status_code == 422 and says in r.json()["message"]
    assert web.fm(ref) == before


@pytest.mark.parametrize("url", ["/", "/tarefas", "/tarefas/prazos", "PAINEL", "PAGINA"])
def test_text_from_the_vault_is_escaped(web, url):
    bad = "'\"><img src=x onerror=alert(1)>'"
    ref = web.note(bad, [TUE], extra=f"projeto: {bad}\n")
    url = {"PAINEL": f"/t/{ref}/painel", "PAGINA": f"/t/{ref}"}.get(url, url)
    html = web.client.get(url).text
    assert "<img src=x" not in html and "&lt;img" in html


@pytest.mark.parametrize(
    "url", ["/tarefas", "/tarefas/prazos", "/t/rg7pl4nt", "/t/rg7pl4nt/painel"]
)
def test_task_pages_are_not_kept_by_the_browser(web, url):
    assert web.client.get(url).headers["cache-control"] == "no-store"


@pytest.mark.parametrize("url", ["/tarefas", "/tarefas/prazos", "/t/x/painel"])
def test_task_pages_need_a_session(client, url):
    assert client.get(url, follow_redirects=False).headers["location"] == "/login"


def test_at_midnight_the_screens_move_on(web):
    ref = web.note("Virada", [TUE], extra=f"prazo: {TUE}\n")
    web.clock.set(2027, 1, 5, 23, 59)
    assert "Vence hoje" in web.row("/tarefas", ref)
    web.clock.set(2027, 1, 6, 0, 0)
    assert web.groups("/tarefas")["atrasados"].count(ref) == 1
    assert "Venceu há 1 dia" in web.row("/tarefas", ref)


@pytest.mark.parametrize("data", [{"titulo": "Da home"}, {"titulo": " "}])
def test_home_says_what_happened_without_script(web, data):
    page = web.client.post("/tarefas/nova", data={**data, "volta": "/"})
    assert page.url.path == "/"
    assert "Tarefa criada para hoje" in page.text or "nforme o título" in page.text


@pytest.mark.parametrize(
    ("repeat", "following"),
    [
        ({"repetir": "FREQ=WEEKLY;BYDAY=TU"}, "2027-01-12"),
        ({"intervalo_apos_conclusao": "6 meses"}, "2027-07-05"),
    ],
)
def test_app_and_mcp_share_the_existing_series_flow(web, repeat, following):
    from assistant.mcp_server.tools import VaultTools

    assert "Nova tarefa recorrente" in web.client.get("/tarefas/outras?f=recorrentes").text
    made = web.client.post(
        "/tarefas/nova",
        data={"titulo": "Série", "recorrente": "1", "quando": TUE, "hora": "09:00", **repeat},
        headers=SCRIPT,
    ).json()
    assert made["ok"], made
    ref = made["id"]
    svc = web.client.app.state.services
    tools = VaultTools(svc)
    task = tools.get_task(ref)
    assert task["mode"] == "recorrente" and task["deadline"] is None and task["planned"] == []
    assert web.groups("/tarefas")["hoje"].count(ref) == 1
    tools.update_task(ref, {"quando": f"{TUE} 10:00"}, actor="t")
    assert web.act(ref, "complete").json()["ok"]
    svc.indexer.reindex_all()
    row = tools.get_task(ref)
    assert row["when_value"] == row["due_at"] == f"{following} 10:00"
    assert {"prazo", "planejamentos"}.isdisjoint(row["fields"])
    assert web.fm(ref)["ultima_conclusao"] == TUE


def test_quick_capture_for_a_chosen_date_or_no_day(web):
    page = web.client.get(f"/tarefas/nova?dia={FRI}")
    assert f'name="dia" value="{FRI}"' in page.text
    chosen = web.client.post("/tarefas/nova", data={"titulo": "Sexta", "dia": FRI}, headers=SCRIPT)
    blank = web.client.post(
        "/tarefas/nova", data={"titulo": "Algum dia", "sem_dia": "1"}, headers=SCRIPT
    )
    assert web.fm(chosen.json()["id"])["planejamentos"][0]["dia"] == FRI
    assert web.fm(blank.json()["id"])["planejamentos"] == []


def test_the_date_of_a_waiting_task_moves_its_follow_up(web):
    ref = web.note("Espera", status="aguardando", extra=f"aguardando_desde: {MON}\n")
    assert web.act(ref, "lembrete", data=FRI, hora="15:00").json()["ok"]
    fm = web.fm(ref)
    assert (fm["cobrar_em"], fm["lembrar"]) == (FRI, "15:00") and "quando" not in fm
    assert web.tasks.resolve(ref)["due_at"] == f"{FRI} 15:00"
    assert f'name="data" value="{FRI}"' in web.client.get(f"/t/{ref}/painel").text


# ---- progress, the day's work and waiting ------------------------------------------


def test_the_half_moon_is_only_on_hoje(web):
    today = web.note("Hoje", [TUE], extra=f"prazo: {FRI}\n")
    late = web.note("Atrasada", [MON])
    link = 'href="/t/{}/encerrar"'
    for url in ("/", "/tarefas"):
        html = web.client.get(url).text
        assert link.format(today) in html and link.format(late) in html
    for url in ("/tarefas/prazos", "/tarefas/outras", "/tarefas/lembretes"):
        assert "/encerrar" not in web.client.get(url).text


def test_ending_the_day_offers_the_next_day_planned_else_tomorrow(web):
    def chips(ref):
        html = web.client.get(f"/t/{ref}/encerrar/painel").text
        return {
            value: rest
            for value, rest in re.findall(r'name="dias" value="([^"]+)"([^>]*)>', html)
            if "checked" in rest
        }

    alone = web.note("Só hoje", [TUE])
    assert list(chips(alone)) == [WED] and "disabled" not in chips(alone)[WED]
    assert "sem planejar outro dia" in web.client.get(f"/t/{alone}/encerrar/painel").text
    far = "2027-02-20"
    more = web.note("Mais dias", [TUE, FRI, far])
    assert list(chips(more)) == [FRI, far] and "disabled" in chips(more)[FRI]


def test_ending_the_day_and_undoing_from_the_toast(web):
    ref = web.note("Estudar", [TUE])
    data = {"plano": "p1", "trabalhou": TUE, "dias": [WED, FRI], "outro_dia": "2027-01-20"}
    out = web.act(ref, "end_day", **data, horas="1", minutos="30", nota="li").json()
    assert out["ok"] and out["undo"]["plano"] == "p1"
    assert web.groups("/tarefas")["trabalhadas"] == [ref]
    assert "1h30" in web.row("/tarefas", ref)
    plans = web.fm(ref)["planejamentos"]
    assert [p["dia"] for p in plans] == [TUE, WED, FRI, "2027-01-20"]
    assert plans[0]["minutos"] == 90
    assert not web.act(ref, "end_day", **data).json()["ok"]
    assert web.act(ref, out["undo"]["action"], plano="p1").json()["ok"]
    assert ref in web.groups("/tarefas")["hoje"]


def test_ending_with_no_other_day(web):
    ref = web.note("Estudar", [TUE])
    data = {"plano": "p1", "trabalhou": TUE, "dias": [WED], "outro_dia": FRI, "sem_dias": "1"}
    assert web.act(ref, "end_day", **data).json()["ok"]
    assert [p["dia"] for p in web.fm(ref)["planejamentos"]] == [TUE]


def test_an_old_end_day_form_cannot_advance_another_plan(web):
    ref = web.note("Estudar", ["2027-01-03", MON])
    sheet = web.client.get(f"/t/{ref}/encerrar/painel").text
    version = re.search(r'name="versao_planos" value="([^"]+)"', sheet)[1]
    web.tasks.move_plan(ref, "p1", THU, actor="mcp")
    out = web.act(ref, "end_day", plano="p1", trabalhou=TUE, versao_planos=version).json()
    assert not out["ok"]
    assert [(p["dia"], p["status"]) for p in web.fm(ref)["planejamentos"]] == [
        (THU, "planejado"),
        (MON, "planejado"),
    ]


def test_ending_for_a_selected_past_day_uses_its_own_plan(web):
    ref = web.note("Estudar", ["2027-01-03", MON])
    sheet = web.client.get(f"/t/{ref}/encerrar/painel").text
    target = re.search(rf'name="plano_{MON}" value="([^"]+)"', sheet)[1]
    out = web.act(ref, "end_day", plano="p1", trabalhou=MON, **{f"plano_{MON}": target}).json()
    assert out["ok"] and out["undo"]["plano"] == "p2"


def test_undo_end_day_does_not_cancel_a_rescheduled_following_day(web):
    ref = web.note("Estudar", [TUE])
    out = web.act(ref, "end_day", plano="p1", trabalhou=TUE, dias=[WED]).json()
    assert out["ok"]
    following = web.fm(ref)["planejamentos"][1]["id"]
    web.tasks.move_plan(ref, following, THU, actor="mcp")
    assert not web.act(ref, "undo_day", plano=out["undo"]["plano"]).json()["ok"]
    assert [(p["dia"], p["status"]) for p in web.fm(ref)["planejamentos"]] == [
        (TUE, "trabalhado"),
        (THU, "planejado"),
    ]


def test_a_legacy_series_has_no_unavailable_end_day_action(web):
    ref = web.note("Recorrente", mode="recorrente", extra=f"quando: {TUE}\nrepetir: FREQ=WEEKLY\n")
    assert ref in web.groups("/tarefas")["hoje"]
    assert f"/t/{ref}/encerrar" not in web.client.get("/tarefas").text
    assert 'id="encerrar"' not in web.client.get(f"/t/{ref}/painel").text
    assert web.client.get(f"/t/{ref}/encerrar/painel").status_code == 404


def test_a_screen_left_open_past_midnight_ends_the_day_it_showed(web):
    ref = web.note("Estudar", [TUE])
    web.clock.set(2027, 1, 6, 0, 10)
    out = web.act(ref, "end_day", plano="p1", trabalhou=TUE, dias=[WED]).json()
    assert out["ok"]
    plans = [(p["dia"], p["status"]) for p in web.fm(ref)["planejamentos"]]
    assert plans == [(TUE, "trabalhado"), (WED, "planejado")]


@pytest.mark.parametrize("time", [{"horas": "1,5"}, {"minutos": "-1"}, {"horas": "25"}])
def test_a_time_that_makes_no_sense_is_refused(web, time):
    ref = web.note("Estudar", [TUE])
    assert not web.act(ref, "end_day", plano="p1", **time).json()["ok"]
    assert web.fm(ref)["planejamentos"][0]["status"] == "planejado"


def test_the_checklist_without_script(web):
    ref = web.note("Curso", [TUE])
    for text in ("Um", "Dois <b>"):
        web.act(ref, "add_item", texto=text)
    web.act(ref, "check_item", numero="1", texto="Um", feito="1")
    for url in ("/tarefas", "/tarefas/prazos", f"/t/{ref}"):
        assert "1/2" in web.client.get(url).text
    assert "Dois &lt;b&gt;" in web.client.get(f"/t/{ref}").text
    web.act(ref, "edit_item", numero="2", texto="Dois <b>", novo="Dois")
    out = web.act(ref, "remove_item", numero="1", texto="Um", feito="1").json()
    back = {k: v for k, v in out["undo"].items() if k not in ("url", "action")}
    web.act(ref, out["undo"]["action"], **back)
    items = [(i["text"], i["done"]) for i in web.tasks.details(ref)["subtasks"]]
    assert items == [("Um", True), ("Dois", False)]


def test_a_stale_checklist_form_cannot_check_another_item_with_the_same_text(web):
    body = "## Checklist\n- [ ] Revisar\n  Primeira parte\n- [ ] Revisar\n  Segunda parte\n"
    ref = web.note("Capítulo", body=body)
    panel = web.client.get(f"/t/{ref}/painel").text
    version = re.search(r'name="visto_checklist" value="([^"]+)"', panel)[1]
    assert web.act(ref, "remove_item", numero="1", texto="Revisar").json()["ok"]
    out = web.act(
        ref, "check_item", numero="1", texto="Revisar", feito="1", visto_checklist=version
    )
    assert not out.json()["ok"]
    assert not web.tasks.details(ref)["subtasks"][0]["done"]


def test_waiting_from_the_screen(web):
    ref = web.note("Depende", [TUE, FRI])
    assert web.act(ref, "waiting", por="Resposta", trabalhei="1", dia=THU).json()["ok"]
    assert [p["status"] for p in web.fm(ref)["planejamentos"]] == ["trabalhado", "cancelado"]
    assert ref not in str(web.groups("/tarefas"))
    assert web.row("/tarefas/outras", ref) == "Depende Inbox desde hoje (aguardando) Resposta"
    assert ref in web.groups("/tarefas/outras")[THU]
    web.clock.set(2027, 1, 7, 8, 0)
    assert ref in web.groups("/tarefas")["verificar"]
    assert ref in web.groups("/tarefas/outras")[THU]
    assert "Verificar hoje" in web.client.get("/tarefas/outras").text
    assert web.row("/tarefas", ref) == "Depende Inbox há 2 dias (aguardando) Resposta"
    assert f'href="/t/{ref}/verificar"' in web.client.get("/tarefas").text
    assert web.act(ref, "still_waiting", dia="não").json()["ok"]
    assert ref in web.groups("/tarefas/outras")["sem-cobranca"]
    assert web.fm(ref)["cobrar_em"] == "não"
    assert web.act(ref, "resume", dia=THU).json()["ok"]
    assert ref in web.groups("/tarefas")["hoje"]


def test_notes_come_right_after_the_checklist(web):
    html = web.client.get(f"/t/{web.note('Curso')}/painel").text
    places = [html.index(mark) for mark in ("<h3>Checklist", 'id="notas"', "<h3>Planejamento")]
    assert places == sorted(places)


def test_the_bell_opens_both_answers_and_only_for_a_waiting_task(web):
    extra = f"aguardando_desde: {MON}\naguardando_por: Alguém <b>\nprazo: {TUE}\n"
    ref = web.note("Espera", status="aguardando", extra=extra)
    for url in (f"/t/{ref}/verificar", f"/t/{ref}/verificar/painel"):
        html = web.client.get(url).text
        assert 'value="resume"' in html and 'value="still_waiting"' in html
        assert "Alguém &lt;b&gt;" in html and "O prazo já chegou" in html
    for url in ("/tarefas", "/tarefas/outras", "/tarefas/lembretes"):
        assert f"/t/{ref}/verificar" in web.client.get(url).text
    assert "Alguém" not in web.row("/tarefas/prazos", ref)
    assert web.client.get(f"/t/{web.note('Aberta')}/verificar/painel").status_code == 404


def test_a_full_checklist_is_green(web):
    ref = web.note("Curso", [TUE])
    web.tasks.add_subtasks(ref, ["A"], actor="t")
    assert "pill green" not in web.client.get("/tarefas").text
    web.tasks.update_subtask(ref, "A", done=True, actor="t")
    for url in ("/tarefas", "/tarefas/prazos", f"/t/{ref}/painel", f"/t/{ref}/encerrar/painel"):
        assert "pill green" in web.client.get(url).text


def test_worked_today_is_crossed_out_only_on_hoje(web):
    ref = web.note("Curso", [TUE, WED])
    web.act(ref, "end_day", plano="p1", horas="1", minutos="30", nota="li")
    closed = f'<li class="task-row closed" data-row="{ref}">'
    assert closed in web.client.get("/tarefas").text
    assert closed not in web.client.get("/tarefas/prazos").text
    web.act(ref, "undo_day", plano="p1")
    html = web.client.get(f"/t/{ref}/encerrar/painel").text
    assert re.search(r'name="horas"[^>]*value="1"', html)
    assert re.search(r'name="minutos"[^>]*value="30"', html) and ">li</textarea>" in html
    web.act(ref, "end_day", plano="p1", horas="", minutos="", nota="")  # cleared on screen
    assert "minutos" not in web.fm(ref)["planejamentos"][0]
