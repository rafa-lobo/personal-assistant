import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from assistant.tasks.durations import Duration, DurationError
from assistant.tasks.model import TaskValidator
from assistant.tasks.schedule import due_moment, next_occurrence
from assistant.tasks.service import TaskError, append_history, history_entries
from assistant.vault.config import VaultConfig
from assistant.vault.frontmatter import Document

CFG = VaultConfig.load(None, environ={})
V = TaskValidator()


def task(**fm):
    base = {"tipo": "tarefa", "titulo": "T", "status": "aberta", "modo": "unica"}
    base.update(fm)
    t, errors = V.validate("x.md", base)
    assert not errors, errors
    return t


@pytest.mark.parametrize(
    ("text", "unit", "amount"),
    [
        ("45 minutos", "minutes", 45),
        ("3 horas", "hours", 3),
        ("5 dias", "days", 5),
        ("1 semana", "weeks", 1),
        ("12 meses", "months", 12),
        ("1 mês", "months", 1),
        ("2 anos", "years", 2),
        ("10 min", "minutes", 10),
        ("2h", "hours", 2),
    ],
)
def test_durations(text, unit, amount):
    d = Duration.parse(text)
    assert (d.unit, d.amount) == (unit, amount)


@pytest.mark.parametrize("bad", ["", "três dias", "5", "0 dias", "5 quinzenas", None])
def test_bad_durations(bad):
    with pytest.raises(DurationError):
        Duration.parse(bad)


def test_validation_rules_and_portuguese_messages():
    _, errors = V.validate(
        "x.md", {"tipo": "tarefa", "titulo": "T", "status": "talvez", "modo": "unica"}
    )
    assert any("status" in e and "aberta" in e for e in errors)
    _, errors = V.validate(
        "x.md", {"tipo": "tarefa", "titulo": "T", "status": "aberta", "modo": "recorrente"}
    )
    assert any("exatamente um" in e for e in errors)
    _, errors = V.validate(
        "x.md",
        {
            "tipo": "tarefa",
            "titulo": "T",
            "status": "aberta",
            "modo": "unica",
            "repetir": "FREQ=DAILY",
        },
    )
    assert any("única" in e for e in errors)
    _, errors = V.validate(
        "x.md", {"tipo": "tarefa", "titulo": "T", "status": "aguardando", "modo": "unica"}
    )
    assert any("aguardando_desde" in e for e in errors)
    _, errors = V.validate(
        "x.md",
        {
            "tipo": "tarefa",
            "titulo": "T",
            "status": "aberta",
            "modo": "recorrente",
            "repetir": "FREQ=NUNCA",
        },
    )
    assert any("repetição inválida" in e for e in errors)
    _, errors = V.validate(
        "x.md",
        {
            "tipo": "tarefa",
            "titulo": "T",
            "status": "aberta",
            "modo": "unica",
            "quando": "2026-02-30",
        },
    )
    assert errors


def test_due_moments():
    assert due_moment(task(quando="2026-12-12"), CFG) == dt.datetime(2026, 12, 12, 9, 0)
    assert due_moment(task(quando="2026-12-12", lembrar="18:00"), CFG) == dt.datetime(
        2026, 12, 12, 18
    )
    assert due_moment(task(quando="2026-12-12 07:15"), CFG) == dt.datetime(2026, 12, 12, 7, 15)
    assert due_moment(task(), CFG) is None
    waiting = task(
        status="aguardando", aguardando_desde="2026-12-11", cobrar_em="5 dias", lembrar="09:00"
    )
    assert due_moment(waiting, CFG) == dt.datetime(2026, 12, 16, 9, 0)
    default = task(status="aguardando", aguardando_desde="2026-12-11")
    assert due_moment(default, CFG) == dt.datetime(2026, 12, 14, 9, 0)  # cobrar_em_padrao: 3 dias
    assert due_moment(task(status="feita", quando="2026-12-12"), CFG) is None


def test_next_occurrence_calendar_and_interval():
    weekly = task(modo="recorrente", repetir="FREQ=WEEKLY;BYDAY=FR", quando="2026-12-04")
    assert next_occurrence(weekly, dt.date(2026, 12, 11)) == dt.date(
        2026, 12, 18
    )  # done on a Friday
    assert next_occurrence(weekly, dt.date(2026, 12, 9)) == dt.date(2026, 12, 11)
    last_sunday = task(modo="recorrente", repetir="FREQ=MONTHLY;BYDAY=-1SU", quando="2026-11-29")
    assert next_occurrence(last_sunday, dt.date(2026, 11, 29)) == dt.date(2026, 12, 27)
    checkup = task(modo="recorrente", intervalo_apos_conclusao="12 meses", quando="2026-10-20")
    assert next_occurrence(checkup, dt.date(2026, 12, 11)) == dt.date(2027, 12, 11)
    timed = task(modo="recorrente", intervalo_apos_conclusao="2 semanas", quando="2026-12-01 18:30")
    assert next_occurrence(timed, dt.date(2026, 12, 11)) == dt.datetime(2026, 12, 25, 18, 30)
    finite = task(
        modo="recorrente", repetir="FREQ=DAILY;UNTIL=20261210T000000", quando="2026-12-01"
    )
    assert next_occurrence(finite, dt.date(2026, 12, 11)) is None


def test_history_append():
    body = "Descrição.\n\n## Histórico\n- 2026-01-01 10:00: criada\n\n## Outra seção\nTexto\n"
    out = append_history(body, "2026-01-02 11:00", "concluída")
    assert out == (
        "Descrição.\n\n## Histórico\n- 2026-01-01 10:00: criada\n- 2026-01-02 11:00: concluída\n"
        "\n## Outra seção\nTexto\n"
    )
    assert (
        append_history("", "2026-01-02 11:00", "criada")
        == "## Histórico\n- 2026-01-02 11:00: criada\n"
    )
    assert append_history("Texto", "s", "x") == "Texto\n\n## Histórico\n- s: x\n"
    assert history_entries(out) == ["2026-01-01 10:00: criada", "2026-01-02 11:00: concluída"]


# ---- service (example vault) ---------------------------------------------------


def read_fm(vault_dir, path):
    return Document.parse((vault_dir / path).read_text()).data()


def test_example_tasks_indexed_with_problems(services):
    rows = {r["title"]: dict(r) for r in services.db.query("SELECT * FROM tasks")}
    assert "Regar as plantas" in rows and "Check-in matinal" in rows
    assert "Tarefa com erro" not in rows
    problems = services.db.query("SELECT message FROM problems WHERE path LIKE '%Tarefa com erro%'")
    assert problems and "exatamente um" in problems[0]["message"]
    assert rows["Orçamento da marcenaria"]["due_at"] == "2026-12-13 09:30"


def test_hand_made_task_gets_id(services, vault_dir):
    fm = read_fm(vault_dir, "0. Inbox/Tarefas/Renovar documento do carro.md")
    assert len(fm["id"]) == 8 and fm["criada_por"] == "obsidian"
    keys = Document.parse(
        (vault_dir / "0. Inbox/Tarefas/Renovar documento do carro.md").read_text()
    ).keys()
    assert keys[:2] == ["tipo", "id"]
    assert services.db.query_one("SELECT id FROM tasks WHERE id = ?", (fm["id"],))


def test_copied_task_gets_new_id(services, vault_dir):
    src = vault_dir / "2. Areas/Casa/Tarefas/Regar as plantas.md"
    (vault_dir / "2. Areas/Casa/Tarefas/Regar as plantas (cópia).md").write_text(src.read_text())
    services.sync_once()
    ids = {
        r["id"] for r in services.db.query("SELECT id FROM tasks WHERE title = 'Regar as plantas'")
    }
    assert len(ids) == 2 and None not in ids


def test_create_places_file_and_validates(services, vault_dir):
    svc = services.tasks
    r = svc.create(
        "Ligar: síndico?",
        actor="teste",
        when="2026-12-20",
        area="[[2. Areas/Casa/_Casa|Casa]]",
        description="Sobre a garagem.",
    )
    assert r.path == "2. Areas/Casa/Tarefas/Ligar- síndico-.md"
    text = (vault_dir / r.path).read_text()
    assert text.startswith("---\ntipo: tarefa\nid: ")
    assert "Sobre a garagem.\n\n## Histórico\n- " in text and ": criada\n" in text
    r2 = svc.create("Ligar: síndico?", actor="teste", area="[[Casa]]")
    assert r2.path == "2. Areas/Casa/Tarefas/Ligar- síndico- (2).md"
    r3 = svc.create("Sem área", actor="teste", repeat="FREQ=DAILY")
    assert r3.path.startswith("0. Inbox/Tarefas/")
    assert read_fm(vault_dir, r3.path)["modo"] == "recorrente"
    with pytest.raises(TaskError):
        svc.create("Ruim", actor="teste", repeat="FREQ=NUNCA")
    with pytest.raises(TaskError):
        svc.create("Ruim", actor="teste", nag_every="toda hora")
    audit = services.db.query("SELECT actor FROM audit_log WHERE action = 'create_task'")
    assert {a["actor"] for a in audit} == {"teste"}


def today_plus(days: int) -> str:
    today = dt.datetime.now(ZoneInfo("America/Sao_Paulo")).date()
    return (today + dt.timedelta(days=days)).isoformat()


def test_transitions(services, vault_dir):
    svc = services.tasks
    today = svc.now().date()
    r = svc.create("Pagar conta", actor="t", when=today.isoformat())
    svc.snooze(r.task_id, "2099-01-01 10:00", actor="t")
    assert read_fm(vault_dir, r.path)["quando"] == "2099-01-01 10:00"
    with pytest.raises(TaskError):
        svc.snooze(r.task_id, "2000-01-01", actor="t")
    svc.mark_waiting(r.task_id, "5 dias", "e-mail enviado", actor="t")
    fm = read_fm(vault_dir, r.path)
    assert fm["status"] == "aguardando" and fm["cobrar_em"] == "5 dias"
    assert fm["aguardando_desde"] == today
    svc.still_waiting(r.task_id, actor="t")
    svc.resume(r.task_id, actor="t")
    fm = read_fm(vault_dir, r.path)
    assert fm["status"] == "aberta" and "aguardando_desde" not in fm
    svc.complete(r.task_id, "pago no app", actor="t")
    assert read_fm(vault_dir, r.path)["status"] == "feita"
    with pytest.raises(TaskError):
        svc.complete(r.task_id, actor="t")
    hist = history_entries(Document.parse((vault_dir / r.path).read_text()).body)
    assert [h.split(": ", 1)[1] for h in hist] == [
        "criada",
        "adiada para 2099-01-01 10:00",
        "aguardando; cobrar em 5 dias (e-mail enviado)",
        f"ainda esperando; cobrar em {today_plus(5)}",
        "retomada",
        f"concluída; status anterior: aberta; última conclusão: nenhum → {today}; "
        "observação: pago no app",
    ]
    r2 = svc.create("Outra", actor="t")
    svc.cancel(r2.task_id, "não precisa mais", actor="t")
    assert read_fm(vault_dir, r2.path)["status"] == "cancelada"


def test_complete_recurring_interval(services, vault_dir):
    svc = services.tasks
    path = "2. Areas/Casa/Tarefas/Trocar filtro do purificador.md"
    svc.complete("f1ltr0px", actor="t")
    fm = read_fm(vault_dir, path)
    today = svc.now().date()
    assert fm["ultima_conclusao"] == today and fm["status"] == "aberta"
    assert fm["quando"] == Duration.parse("6 meses").add(today)


def test_update_rejects_invalid_and_never_writes(services, vault_dir):
    svc = services.tasks
    path = vault_dir / "2. Areas/Casa/Tarefas/Regar as plantas.md"
    before = path.read_text()
    with pytest.raises(TaskError):
        svc.update("rg7pl4nt", {"repetir": None}, actor="t")  # recurring without a rule
    assert path.read_text() == before
    svc.update("rg7pl4nt", {"lembrar": "08:00", "insistir": "não"}, actor="t")
    fm = read_fm(vault_dir, "2. Areas/Casa/Tarefas/Regar as plantas.md")
    assert fm["lembrar"] == "08:00" and fm["insistir"] == "não"


def test_task_edited_in_obsidian_is_reindexed(services, vault_dir):
    p = vault_dir / "0. Inbox/Tarefas/Ligar para a assistência técnica.md"
    p.write_text(p.read_text().replace("quando: 2026-12-11 14:00", "quando: 2026-12-30 16:00"))
    services.sync_once()
    row = services.db.query_one("SELECT due_at FROM tasks WHERE id = 'l1g4r4st'")
    assert row["due_at"] == "2026-12-30 16:00"


def test_list_filters(services):
    svc = services.tasks
    assert {t["title"] for t in svc.list("waiting")} == {"Orçamento da marcenaria"}
    assert "Check-in matinal" not in {t["title"] for t in svc.list("all") if t["form"] is None}
    with pytest.raises(TaskError):
        svc.list("nada")


def test_copied_task_gets_a_new_id_and_reindex_keeps_the_original(services, vault_dir):
    inbox = vault_dir / "0. Inbox" / "Tarefas"
    original = inbox / "Ligar para a assistência técnica.md"
    copy = inbox / "A cópia.md"  # sorts before the original
    copy.write_text(original.read_text(encoding="utf-8"), encoding="utf-8")
    services.sync_once()
    assert "id: l1g4r4st" in original.read_text(encoding="utf-8")
    assert "id: l1g4r4st" not in copy.read_text(encoding="utf-8")

    copy.write_text(original.read_text(encoding="utf-8"), encoding="utf-8")
    services.indexer.reindex_all()
    services.sync_once()
    assert "id: l1g4r4st" in original.read_text(encoding="utf-8")
    assert "id: l1g4r4st" not in copy.read_text(encoding="utf-8")
