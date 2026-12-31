"""The task format: validation, old notes and edits that keep what was typed. Invented data."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from assistant.tasks.document import TaskDocument, trailing_comment
from assistant.tasks.model import DEFAULT_SCHEMA, TaskValidator
from assistant.tasks.planning import CATEGORIES, PLAN_STATUSES
from assistant.tasks.service import TaskError
from assistant.vault.frontmatter import Document, FrontmatterError, parse_yaml, to_jsonable

EXAMPLE = Path(__file__).resolve().parent.parent / "example" / "vault"
BASE = {"tipo": "tarefa", "titulo": "T", "status": "aberta", "modo": "unica"}
CURSO = """\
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
    status: planejado
"""
OLD_SCHEMA = {
    "type": "object",
    "required": ["tipo", "titulo", "status", "modo"],
    "properties": {"tipo": {"const": "tarefa"}},
}


def doc_of(frontmatter: str, body: str = "Corpo.\n") -> TaskDocument:
    return TaskDocument.parse(f"---\n{frontmatter}---\n{body}")


def validate(schema: dict | None = None, **fields):
    return TaskValidator(schema).validate("x.md", {**BASE, **fields})


def plan(plan_id="p1", day="2027-01-05", status="planejado") -> dict:
    return {"id": plan_id, "dia": day, "status": status}


# ---- validation -----------------------------------------------------------------


def test_the_example_reads_as_written():
    task, errors = TaskValidator().validate("x.md", to_jsonable(doc_of(CURSO).data()))
    assert not errors and not task.field_errors
    assert (task.category, task.deadline.isoformat()) == ("prioritario", "2027-01-08")
    assert [(p.id, p.day.isoformat()) for p in task.planned] == [
        ("curso123-plano001", "2027-01-05"),
        ("curso123-plano002", "2027-01-06"),
    ]


def test_an_old_task_is_general_and_its_reminder_is_no_deadline():
    task, errors = validate(quando="2027-01-07 10:00")
    assert not errors and not task.field_errors
    assert (task.category, task.deadline, task.plans) == ("geral", None, ())


@pytest.mark.parametrize("fields", [{"categoria": None}, {"prazo": None}, {"planejamentos": None}])
def test_an_empty_property_is_no_error(fields):
    task, errors = validate(**fields)
    assert not errors and not task.field_errors


INVALID = [
    ("categoria", "urgente", "esperado um de"),
    ("categoria", "Prioritário", "esperado um de"),
    ("categoria", ["geral"], "esperado um de"),
    ("categoria", "", "esperado um de"),
    ("categoria", False, "esperado um de"),
    ("prazo", "2027-02-30", "não existe"),
    ("prazo", "2027-02-29", "não existe"),
    ("prazo", "2027-13-01", "não existe"),
    ("prazo", "0000-01-01", "não existe"),
    ("prazo", "2027-01-08 10:00", "sem hora"),
    ("prazo", "2027-01-08\n", "sem hora"),
    ("prazo", "20270108", "sem hora"),
    ("prazo", "08/01/2027", "sem hora"),
    ("prazo", "amanhã", "sem hora"),
    ("prazo", 20270108, "sem hora"),
    ("planejamentos", "2027-01-05", "esperado uma lista"),
    ("planejamentos", {"dia": "2027-01-05"}, "esperado uma lista"),
    ("planejamentos", ["2027-01-05"], "item 1"),
    ("planejamentos", [plan(), plan(day="2027-01-06")], "id repetido"),
    ("planejamentos", [plan(), plan("p1", "2027-01-06", "cancelado")], "id repetido"),
    ("planejamentos", [plan(day="2027-02-30")], "não existe"),
    ("planejamentos", [plan(day="2027-04-31", status="cancelado")], "não existe"),
    ("planejamentos", [plan(day="2027-01-05 09:00")], "sem hora"),
    ("planejamentos", [{"id": "p1", "status": "planejado"}], "dia"),
    ("planejamentos", [{"id": "p1", "dia": "2027-01-05"}], "status"),
    ("planejamentos", [plan(status="feito")], "esperado um de"),
    ("planejamentos", [plan(status=["planejado"])], "esperado um de"),
    ("planejamentos", [plan(status="concluído")], "esperado um de"),
    ("planejamentos", [plan(plan_id="com espaço")], "inválido"),
    ("planejamentos", [plan(plan_id="")], "inválido"),
    ("planejamentos", [plan(plan_id=7)], "inválido"),
    ("planejamentos", [plan("p1"), plan("p2")], "já há um planejamento ativo"),
]


@pytest.mark.parametrize("schema", [None, OLD_SCHEMA], ids=["bundled", "old-override"])
@pytest.mark.parametrize(("name", "value", "says"), INVALID)
def test_invalid_planning_is_named_and_the_task_survives(schema, name, value, says):
    task, errors = validate(schema, **{name: value})
    assert not errors and task is not None
    assert list(task.field_errors) == [name]
    assert says in " ".join(task.field_errors[name])
    assert task.plans == ()


def test_leap_day_exists_in_a_leap_year():
    task, _ = validate(prazo="2028-02-29", planejamentos=[plan(day="2028-02-29")])
    assert not task.field_errors


def test_one_day_may_repeat_when_only_one_plan_is_active():
    plans = [plan("a", status="cancelado"), plan("b", status="concluido"), plan("c")]
    task, errors = validate(planejamentos=plans)
    assert not errors and not task.field_errors and [p.id for p in task.planned] == ["c"]


def test_worked_is_reserved_and_never_shown_as_planned():
    task, _ = validate(planejamentos=[plan(status="trabalhado")])
    assert not task.field_errors and task.planned == [] and len(task.plans) == 1


def test_a_stricter_vault_schema_still_counts():
    strict = {"type": "object", "properties": {"categoria": {"enum": ["geral"]}}}
    task, errors = validate(strict, categoria="importante")
    assert not errors and "categoria" in task.field_errors


def test_both_schemas_are_the_same_and_agree_with_the_code():
    override = json.loads((EXAMPLE / "_sistema/tipos/tarefa.json").read_text())
    assert override == DEFAULT_SCHEMA
    task, errors = TaskValidator().validate("x.md", override["examples"][0])
    assert not errors and not task.field_errors and len(task.planned) == 2
    props = override["properties"]
    assert props["categoria"]["enum"] == [*CATEGORIES, None]
    assert props["planejamentos"]["items"]["properties"]["status"]["enum"] == list(PLAN_STATUSES)


# ---- parsing --------------------------------------------------------------------


def test_only_task_notes_read_an_impossible_date_as_text():
    assert parse_yaml("d: 2027-02-30", impossible_dates=True) == {"d": "2027-02-30"}
    with pytest.raises(FrontmatterError):
        parse_yaml("d: 2027-02-30")
    with pytest.raises(FrontmatterError):
        Document.parse("---\nd: 2027-02-30\n---\n").data()


@pytest.mark.parametrize(
    ("frontmatter", "expected"),
    [
        ("a:\n  - x\n\n  - y\nb: 1\n", [("a", 0, 4), ("b", 4, 5)]),
        ("a:\n  - x\n# nota\n  - y\nb: 1\n", [("a", 0, 4), ("b", 4, 5)]),
        ("a:\n- x\n\n- y\nb: 1\n", [("a", 0, 4), ("b", 4, 5)]),
        ("a:\n\n  b: 1\nc: 2\n", [("a", 0, 3), ("c", 3, 4)]),
        ("a: |\n  um\n\n  # texto\nb: 1\n", [("a", 0, 4), ("b", 4, 5)]),
        ("a: 1\n\n# seção\nb: 2\n", [("a", 0, 1), ("b", 3, 4)]),
        ("a: 1\n\n  # solto\nb: 2\n", [("a", 0, 1), ("b", 3, 4)]),
        ("a:\n  - x\n  # fim\nb: 1\n", [("a", 0, 3), ("b", 3, 4)]),
    ],
)
def test_a_key_owns_its_value_past_blank_lines_and_comments(frontmatter, expected):
    assert doc_of(frontmatter)._spans() == expected


@pytest.mark.parametrize("gap", ["\n", "# nota\n", "\n  # nota\n\n"])
def test_removing_a_key_with_gaps_leaves_valid_yaml(gap):
    doc = Document.parse(f"---\nt: T\nl:\n  - a: 1\n{gap}  - a: 2\ns: x\n---\n")
    doc.delete("l")
    assert doc.data() == {"t": "T", "s": "x"}


@pytest.mark.parametrize(
    ("line", "comment"),
    [
        ("titulo: Nome # meu", " # meu"),
        ('titulo: "Sala #3"', ""),
        ('titulo: "Sala #3"  # de cima', "  # de cima"),
        ("titulo: C#", ""),
        ("prazo: 2027-02-30 # errado", " # errado"),
    ],
)
def test_the_comment_that_ends_a_line_is_found(line, comment):
    assert trailing_comment(line) == comment


# ---- editing --------------------------------------------------------------------

LAYOUTS = {
    "plain": CURSO,
    "blank": CURSO.replace("  - id: curso123-plano002", "\n  - id: curso123-plano002"),
    "comment": CURSO.replace("  - id: curso123-plano002", "# depois\n  - id: curso123-plano002"),
    "flush": CURSO.replace("  - id:", "- id:")
    .replace("    dia", "  dia")
    .replace("    st", "  st"),
    "deep": CURSO.replace("  - id:", "    -   id:")
    .replace("    dia", "        dia")
    .replace("    status", "        status"),
    "dash": CURSO.replace("  - id:", "  -\n    id:"),
    "quoted": CURSO.replace("dia: 2027-01-05", "dia: '2027-01-05'"),
    "inline comment": CURSO.replace("dia: 2027-01-05", "dia: 2027-01-05   # terça"),
    "extra key": CURSO.replace(
        "    status: planejado\n", "    nota: manhã\n    status: planejado\n"
    ),
    "then a key": CURSO + "\n# avisos\nquando: 2027-01-07\ndesconhecido: {a: 1}\n",
}


@pytest.mark.parametrize("layout", LAYOUTS.values(), ids=LAYOUTS.keys())
def test_reading_and_writing_back_is_the_same_bytes(layout):
    text = f"---\n{layout}---\nCorpo.\n"
    assert TaskDocument.parse(text).render() == text


@pytest.mark.parametrize("layout", LAYOUTS.values(), ids=LAYOUTS.keys())
def test_changing_a_day_touches_that_value_only(layout):
    doc = doc_of(layout)
    assert doc.set_item("planejamentos", 0, "dia", parse_yaml("2027-01-07"))
    assert doc.render() == f"---\n{layout}---\nCorpo.\n".replace("2027-01-05", "2027-01-07", 1)


@pytest.mark.parametrize("layout", LAYOUTS.values(), ids=LAYOUTS.keys())
def test_changing_a_status_touches_that_line_only(layout):
    doc = doc_of(layout)
    before = list(doc.lines)
    doc.set_item("planejamentos", 1, "status", "cancelado")
    changed = [(a, b) for a, b in zip(before, doc.lines, strict=True) if a != b]
    assert len(changed) == 1 and changed[0][1].endswith("status: cancelado")
    assert doc.data()["planejamentos"][1]["status"] == "cancelado"


@pytest.mark.parametrize("layout", LAYOUTS.values(), ids=LAYOUTS.keys())
def test_adding_keeps_every_existing_line(layout):
    doc = doc_of(layout)
    before = list(doc.lines)
    doc.add_item("planejamentos", plan("novo", parse_yaml("2027-01-09")))
    rest = iter(doc.lines)
    assert all(line in rest for line in before)
    assert [p["id"] for p in doc.data()["planejamentos"]][-1] == "novo"


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize("layout", LAYOUTS.values(), ids=LAYOUTS.keys())
def test_removing_keeps_the_other_item_and_every_comment(layout, index):
    doc = doc_of(layout)
    data = to_jsonable(doc.data())
    comments = [line for line in doc.lines if line.lstrip().startswith("#")]
    doc.remove_item("planejamentos", index)
    del data["planejamentos"][index]
    assert to_jsonable(doc.data()) == data
    assert [line for line in doc.lines if line.lstrip().startswith("#")] == comments


def test_removing_the_only_item_leaves_an_empty_list():
    doc = doc_of("planejamentos: # dias\n  - id: a\n    dia: 2027-01-05\n    status: planejado\n")
    doc.remove_item("planejamentos", 0)
    assert doc.lines == ["planejamentos: [] # dias"]


@pytest.mark.parametrize(
    "empty", ["", "planejamentos:\n", "planejamentos: []\n", "planejamentos: null\n"]
)
def test_the_first_plan_of_a_task(empty):
    doc = doc_of(f"tipo: tarefa\n{empty}quando: 2027-01-07\n")
    doc.add_item("planejamentos", plan("a", parse_yaml("2027-01-05")), after=["tipo"])
    assert doc.lines == [
        "tipo: tarefa",
        "planejamentos:",
        "  - id: a",
        "    dia: 2027-01-05",
        "    status: planejado",
        "quando: 2027-01-07",
    ]


def test_a_list_in_braces_becomes_a_block():
    doc = doc_of("planejamentos: [{id: a, dia: 2027-01-05, status: planejado}]\noutra: 1\n")
    doc.set_item("planejamentos", 0, "status", "cancelado")
    assert doc.data()["planejamentos"][0]["status"] == "cancelado" and doc.data()["outra"] == 1


def test_what_cannot_be_edited_without_losing_a_comment_is_refused():
    doc = doc_of("planejamentos: [{id: a, dia: 2027-01-05, status: planejado}] # minha\n")
    before = doc.render()
    with pytest.raises(FrontmatterError, match="comentários"):
        doc.set_item("planejamentos", 0, "status", "cancelado")
    assert doc.render() == before


def test_a_missing_field_is_added_inside_its_item():
    doc = doc_of("planejamentos:\n  - dia: 2027-01-05\n    status: planejado\n")
    doc.set_item("planejamentos", 0, "id", "a1")
    assert doc.data()["planejamentos"][0]["id"] == "a1"


def test_a_changed_scalar_keeps_its_comment():
    doc = doc_of("titulo: Antes # meu\ncategoria: geral  # revisar\n")
    doc.set("categoria", "importante")
    assert doc.lines == ["titulo: Antes # meu", "categoria: importante  # revisar"]


# ---- in the app -----------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    ["categoria: Casa", "prazo: 2027-02-30", "planejamentos:\n  - dia: 2027-02-30\n    status: x"],
)
def test_bad_planning_typed_by_hand_keeps_the_task_and_its_reminder(services, vault_dir, line):
    path = "0. Inbox/Tarefas/Antiga.md"
    (vault_dir / path).write_text(
        "---\ntipo: tarefa\nid: antiga01\ntitulo: Antiga\nstatus: aberta\nmodo: unica\n"
        f"quando: 2027-01-05\n{line}\n---\nTexto.\n"
    )
    services.sync_once()
    row = services.db.query_one("SELECT due_at FROM tasks WHERE id = 'antiga01'")
    assert row["due_at"] == "2027-01-05 09:00"
    assert "antiga01" in [t.id for t in services.reminders._active_tasks()]
    assert services.db.query_one("SELECT 1 FROM problems WHERE path = ?", (path,))
    services.tasks.update("antiga01", {"titulo": "Antiga, renomeada"}, actor="t")
    assert line in (vault_dir / path).read_text()


@pytest.mark.parametrize("fields", [{"categoria": "urgente"}, {"prazo": "2027-02-30"}])
def test_the_app_does_not_write_invalid_planning(services, vault_dir, fields):
    path = vault_dir / "0. Inbox/Tarefas/Ligar para a assistência técnica.md"
    before = path.read_bytes()
    with pytest.raises(TaskError):
        services.tasks.update("l1g4r4st", fields, actor="t")
    assert path.read_bytes() == before


def test_a_wrong_field_is_fixed_through_the_app(services, vault_dir):
    path = "0. Inbox/Tarefas/Antiga.md"
    (vault_dir / path).write_text(
        "---\ntipo: tarefa\nid: antiga01\ntitulo: A\nstatus: aberta\nmodo: unica\n"
        "prazo: 2027-02-30 # era março\n---\n"
    )
    services.sync_once()
    services.tasks.update("antiga01", {"prazo": "2027-03-02"}, actor="t")
    assert "prazo: 2027-03-02 # era março" in (vault_dir / path).read_text()
    assert not services.db.query_one("SELECT 1 FROM problems WHERE path = ?", (path,))
