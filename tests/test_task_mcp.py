"""Planning through MCP: parity with the app, over HTTP too. Invented data."""

from __future__ import annotations

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from assistant.mcp_server.server import DEFAULT_INSTRUCTIONS
from assistant.mcp_server.tools import VaultTools
from assistant.vault.frontmatter import Document, to_jsonable

from .test_mcp_server import call, connect, exchange, initialize, rpc

ACTOR = "Claude"
TUE, WED, THU, FRI = (f"2027-01-{n:02d}" for n in range(5, 9))


@pytest.fixture
def tools(services, clock) -> VaultTools:
    clock.install(services)
    return VaultTools(services)


def ids(listing: dict) -> list[str]:
    return [task["id"] for task in listing["tasks"]]


def test_the_course_example_over_http(logged_client, clock, vault_dir):
    client = logged_client
    clock.install(client.app.state.services)
    reg, verifier, query = connect(client)
    token = exchange(client, reg, verifier, query["code"][0]).json()["access_token"]
    initialize(client, token)

    def tool(name: str, **arguments) -> dict:
        result = call(client, token, name, **arguments)
        assert not result.get("isError"), result
        return result["structuredContent"]

    made = tool(
        "create_task",
        title="Estudar a seção 3 do curso de RAG",
        due=FRI,
        category="prioritario",
        planned_days=[TUE, WED],
    )
    ref = made["id"]
    (today,) = [t for t in tool("list_tasks")["tasks"] if t["id"] == ref]
    assert today["deadline"] == FRI and today["due_at"] is None
    assert [p["day"] for p in today["planned"]] == [TUE, WED]
    assert ids(tool("list_tasks", filter="deadlines")).count(ref) == 1
    assert ref not in ids(tool("list_tasks", filter="reminders"))

    wednesday = today["planned"][1]["id"]
    tool(
        "move_task_plan",
        task=ref,
        plan=today["planned"][0]["id"],
        day=WED,
        from_day=TUE,
        reason="sem tempo",
    )
    got = tool("get_task", task=ref)
    assert got["planned"] == [{"id": wednesday, "day": WED}]
    assert "motivo: sem tempo" in got["history"][-1]
    assert ref not in ids(tool("list_tasks"))

    clock.set(2027, 1, 6, 19, 0)
    assert ref in ids(tool("list_tasks"))
    finished = tool("complete_task", task=ref, occurrence=got["occurrence"])
    assert ids(tool("list_tasks", filter="finished_today")) == [ref]
    assert tool("get_task", task=ref)["can_undo"]
    tool("undo_task_completion", task=ref, version=finished["version"])
    assert ref in ids(tool("list_tasks"))

    fm = to_jsonable(Document.parse((vault_dir / made["path"]).read_text()).data())
    assert fm["prazo"] == FRI and fm["status"] == "aberta" and "quando" not in fm
    assert fm["planejamentos"] == [{"id": wednesday, "dia": WED, "status": "planejado"}]
    assert fm["criada_por"] == "Claude"

    bad = call(client, token, "plan_task", task=ref, days=["2027-02-30"])
    assert bad["isError"] and "não existe" in bad["content"][0]["text"]

    listed = rpc(client, token, "tools/list").json()["result"]["tools"]
    reading = {t["name"]: t["annotations"]["readOnlyHint"] for t in listed}
    assert reading["get_task"] and reading["list_tasks"]
    for name in (
        "plan_task",
        "move_task_plan",
        "replan_task",
        "cancel_task_plan",
        "undo_task_completion",
        "still_waiting",
        "end_task_day",
        "undo_task_day",
        "update_work_log",
        "add_subtasks",
        "update_subtask",
        "remove_subtask",
    ):
        assert reading[name] is False
    cancel = next(t for t in listed if t["name"] == "cancel_task")
    assert cancel["inputSchema"]["required"] == ["task"]


def test_every_planning_tool(tools):
    ref = tools.create_task(title="Relatório", planned_days=[TUE], actor=ACTOR)["id"]
    tools.plan_task(ref, [THU, FRI], actor=ACTOR)
    plans = tools.get_task(ref)["planned"]
    assert [p["day"] for p in plans] == [TUE, THU, FRI]
    tools.move_task_plan(ref, plans[1]["id"], WED, actor=ACTOR)
    tools.cancel_task_plan(ref, plans[2]["id"], "folga", actor=ACTOR)
    assert [p["day"] for p in tools.get_task(ref)["planned"]] == [TUE, WED]
    tools.cancel_task(ref, actor=ACTOR)
    assert tools.get_task(ref)["planned"] == []
    tools.resume_task(ref, actor=ACTOR)
    assert tools.get_task(ref)["status"] == "aberta"


def test_replanning_a_late_task(tools):
    ref = tools.create_task(title="Atrasada", due="2027-01-04", planned_days=[], actor=ACTOR)["id"]
    assert ref in ids(tools.list_tasks("overdue"))
    assert tools.get_task(ref)["can_replan"]
    tools.replan_task(ref, WED, actor=ACTOR)
    assert tools.get_task(ref)["planned"][0]["day"] == WED
    assert tools.get_task(ref)["deadline"] == "2027-01-04"


@pytest.mark.parametrize("destination_already_planned", [False, True])
def test_replan_retry_targets_the_original_plan(tools, clock, destination_already_planned):
    days = [TUE, WED, FRI] if destination_already_planned else [TUE, WED]
    ref = tools.create_task(title="Revisar planos", planned_days=days, actor=ACTOR)["id"]
    source, untouched, *destination = tools.get_task(ref)["planned"]
    clock.set(2027, 1, 7, 8, 0)
    with pytest.raises(ToolError, match="ID do planejamento"):
        tools.replan_task(ref, FRI, actor=ACTOR)

    args = {"plan": source["id"], "from_day": TUE, "actor": ACTOR}
    tools.replan_task(ref, FRI, **args)
    after = tools.get_task(ref)
    expected = destination or [{"id": source["id"], "day": FRI}]
    assert after["planned"] == [untouched, *expected]
    tools.replan_task(ref, FRI, **args)
    assert tools.get_task(ref) == after


def test_still_waiting_has_a_tool(tools):
    tools.still_waiting("m4rc3nar", actor=ACTOR)
    got = tools.get_task("m4rc3nar")
    assert (got["waiting_since"], got["follow_up"]) == ("2026-12-08", "2027-01-10")  # 5 days on
    tools.still_waiting("m4rc3nar", FRI, actor=ACTOR)
    assert tools.get_task("m4rc3nar")["due_at"] == f"{FRI} 09:30"


def test_a_study_day_over_http(logged_client, clock):
    client = logged_client
    clock.install(client.app.state.services)
    reg, verifier, query = connect(client)
    token = exchange(client, reg, verifier, query["code"][0]).json()["access_token"]
    initialize(client, token)

    def tool(name: str, **arguments) -> dict:
        result = call(client, token, name, **arguments)
        assert not result.get("isError"), result
        return result["structuredContent"]

    chapters = ["Capítulo 1", "Capítulo 2"]
    ref = tool("create_task", title="Estudar", planned_days=[TUE], subtasks=chapters)["id"]
    added = tool("add_subtasks", task=ref, subtasks=["Capítulo 3", "Sobra"])
    checked = tool(
        "update_subtask",
        task=ref,
        subtask="Capítulo 1",
        done=True,
        checklist_version=added["checklist_version"],
    )
    renamed = tool(
        "update_subtask",
        task=ref,
        subtask="Capítulo 3",
        new_text="Capítulo três",
        checklist_version=checked["checklist_version"],
    )
    tool(
        "remove_subtask", task=ref, subtask="Sobra", checklist_version=renamed["checklist_version"]
    )
    (today,) = [t for t in tool("list_tasks")["tasks"] if t["id"] == ref]
    assert (today["subtasks_done"], today["subtasks_total"]) == (1, 3)
    got = tool("get_task", task=ref)
    assert got["suggested_next_day"] == WED and got["description"] == ""
    assert got["subtasks"][2] == {"number": 3, "text": "Capítulo três", "done": False}

    plan = today["planned"][0]["id"]
    tool(
        "end_task_day",
        task=ref,
        days=[WED],
        minutes=90,
        note="cap. 1",
        plan=plan,
        plans_version=got["plans_version"],
    )
    repeated = call(
        client,
        token,
        "end_task_day",
        task=ref,
        days=[THU],
        plan=plan,
        plans_version=got["plans_version"],
    )
    assert repeated["isError"] and "já foi encerrado" in repeated["content"][0]["text"]
    assert ids(tool("list_tasks", filter="worked_today")) == [ref]
    got = tool("get_task", task=ref)
    assert got["can_undo_day"] and [p["day"] for p in got["planned"]] == [WED]
    assert got["worked_days"] == [
        {
            "id": plan,
            "day": TUE,
            "finished": False,
            "minutes": 90,
            "note": "cap. 1",
            "checklist": "1/3",
        }
    ]
    tool("update_work_log", task=ref, plan=plan, minutes=60)
    tool("undo_task_day", task=ref)
    assert ref in ids(tool("list_tasks"))

    tool("mark_waiting", task=ref, waiting_for="material", follow_up_on=THU, worked_today=True)
    got = tool("get_task", task=ref)
    assert (got["status"], got["waiting_for"], got["follow_up"]) == ("aguardando", "material", THU)
    assert got["planned"] == [] and len(got["worked_days"]) == 1
    refused = call(client, token, "plan_task", task=ref, days=[FRI])
    assert refused["isError"] and "resume_task" in refused["content"][0]["text"]
    clock.set(2027, 1, 7, 8, 0)
    assert ref in ids(tool("list_tasks", filter="follow_up"))
    tool("still_waiting", task=ref, follow_up_on=FRI)
    tool("resume_task", task=ref, days=[THU])
    assert ref in ids(tool("list_tasks"))


def test_an_edited_note_is_never_the_wrong_subtask(tools):
    ref = tools.create_task(title="Lista", subtasks=["A", "B", "A"], actor=ACTOR)["id"]
    seen = tools.get_task(ref)["checklist_version"]
    with pytest.raises(ToolError, match="mais de uma"):
        tools.update_subtask(ref, "A", done=True, seen_checklist=seen, actor=ACTOR)
    with pytest.raises(ToolError, match="não está mais"):
        tools.remove_subtask(ref, "C", checklist_version=seen, actor=ACTOR)
    tools.remove_subtask(ref, "A", number=1, checklist_version=seen, actor=ACTOR)
    with pytest.raises(ToolError, match="checklist mudou"):
        tools.update_subtask(ref, "A", number=1, done=True, seen_checklist=seen, actor=ACTOR)
    assert [item["done"] for item in tools.get_task(ref)["subtasks"]] == [False, False]


def test_editing_notes_over_mcp_requires_the_version_and_keeps_manual_links(
    tools, services, vault_dir
):
    made = tools.create_task(title="Texto", description="Antes.", actor=ACTOR)
    ref = made["id"]
    file = vault_dir / made["path"]
    version = tools.get_task(ref)["notes_version"]
    manual = "## Links\n[[Material atualizado]]\n<!-- anotação manual -->\n"
    file.write_text(file.read_text() + "\n" + manual)
    services.sync_once()
    with pytest.raises(ToolError, match="notes_version"):
        tools.update_task(ref, {"descricao": "Sem versão."}, actor=ACTOR)
    tools.update_task(ref, {"descricao": "Nova nota."}, notes_version=version, actor=ACTOR)
    assert tools.get_task(ref)["description"] == "Nova nota."
    assert manual in file.read_text()
    with pytest.raises(ToolError, match="mudaram em outro lugar"):
        tools.update_task(ref, {"descricao": "Versão antiga."}, notes_version=version, actor=ACTOR)
    assert tools.get_task(ref)["description"] == "Nova nota."


def test_a_reminder_call_stays_a_pure_reminder(tools):
    made = tools.create_task(title="Ligar", when=f"{TUE} 15:00", planned_days=[], actor=ACTOR)["id"]
    got = tools.get_task(made)
    assert got["planned"] == [] and got["deadline"] is None
    assert made in ids(tools.list_tasks("reminders"))
    assert made not in ids(tools.list_tasks("today"))


def test_every_filter_answers_and_pages_go_on(tools):
    from assistant.tasks.service import FILTERS

    for name in FILTERS:
        assert tools.list_tasks(name)["filter"] == name
    seen: list[str] = []
    offset = 0
    while offset is not None:
        page = tools.list_tasks("all", limit=3, offset=offset)
        seen += [t["path"] for t in page["tasks"]]
        offset = page["next_offset"]
    assert len(seen) == len(set(seen)) == page["total"]


def test_title_only_and_explicit_no_day_are_distinct(tools):
    today = tools.create_task(title="Hoje", actor=ACTOR)["id"]
    someday = tools.create_task(title="Sem dia", planned_days=[], actor=ACTOR)["id"]
    assert tools.get_task(today)["planned"][0]["day"] == TUE
    assert tools.get_task(someday)["fields"]["planejamentos"] == []
    assert today in ids(tools.list_tasks("today")) and someday not in ids(tools.list_tasks("today"))
    assert today not in ids(tools.list_tasks("reminders"))


@pytest.mark.parametrize(
    ("fields", "tool"),
    [({"status": "feita"}, "complete_task"), ({"planejamentos": []}, "plan_task")],
)
def test_update_task_points_to_the_right_tool(tools, fields, tool):
    with pytest.raises(ToolError, match=tool):
        tools.update_task("l1g4r4st", fields, actor=ACTOR)


def test_finishing_a_recurrence_again_says_how(tools):
    tools.complete_task("rg7pl4nt", actor=ACTOR)
    with pytest.raises(ToolError, match="occurrence="):
        tools.complete_task("rg7pl4nt", actor=ACTOR)


# ---- note tools ---------------------------------------------------------------

NOTE = "---\ntipo: tarefa\ntitulo: Nota\nstatus: aberta\nmodo: unica\n{}---\nTexto.\n"
BAD = [
    "prazo: 2027-02-30\n",
    "categoria: urgente\n",
    "planejamentos:\n  - dia: 2027-01-05\n    status: feito\n",
    "id: l1g4r4st\n",
    "quando: amanhã\n",
]


@pytest.mark.parametrize("lines", BAD)
def test_note_tools_cannot_write_an_invalid_task(tools, vault_dir, lines):
    path = "0. Inbox/Tarefas/Nota.md"
    with pytest.raises(ToolError, match="inválida"):
        tools.create_note(path, NOTE.format(lines), actor=ACTOR)
    assert not (vault_dir / path).exists()

    made = tools.create_note(path, NOTE.format(""), actor=ACTOR)
    before = (vault_dir / path).read_bytes()
    with pytest.raises(ToolError, match="inválida"):
        tools.edit_note(path, "modo: unica\n", f"modo: unica\n{lines}", actor=ACTOR)
    with pytest.raises(ToolError, match="inválida"):
        tools.rewrite_note(path, NOTE.format(lines), made["version"], actor=ACTOR)
    assert (vault_dir / path).read_bytes() == before


@pytest.mark.parametrize("new_id", ["id: outr0123\n", ""])
def test_note_tools_preserve_an_existing_task_id(tools, vault_dir, new_id):
    made = tools.create_task(title="Identidade estável", actor=ACTOR)
    path = vault_dir / made["path"]
    original = path.read_text()
    id_line = f"id: {made['id']}\n"
    with pytest.raises(ToolError, match="id.*preservados"):
        tools.edit_note(made["path"], id_line, new_id, actor=ACTOR)
    with pytest.raises(ToolError, match="id.*preservados"):
        tools.rewrite_note(
            made["path"], original.replace(id_line, new_id), made["version"], actor=ACTOR
        )
    assert path.read_text() == original


def test_note_tools_may_edit_the_text_of_a_task_already_wrong(tools, services, vault_dir):
    path = "0. Inbox/Tarefas/Nota.md"
    (vault_dir / path).write_text(NOTE.format("categoria: Casa\n"))
    services.sync_once()
    tools.edit_note(path, "Texto.", "Texto novo.", actor=ACTOR)
    tools.edit_note(path, "titulo: Nota", "titulo: Outra", actor=ACTOR)
    tools.edit_note(path, "categoria: Casa", "categoria: rotina_casa", actor=ACTOR)
    assert "rotina_casa" in (vault_dir / path).read_text()


def test_instructions_explain_the_dates_and_what_to_do_when_in_doubt(vault_dir):
    words = ("prazo", "planejamentos", "quando", "planned_days=[]", "ask the user")
    for word in (*words, "end_task_day", "add_subtasks", "mark_waiting"):
        assert word in DEFAULT_INSTRUCTIONS
    assert "ask me right away" in (vault_dir / "_sistema/instrucoes-ia.md").read_text()
