import datetime as dt
import json

import pytest

from assistant.__main__ import main as cli
from assistant.checkin.daily import apply_checkin, new_daily, read_daily
from assistant.checkin.form import AnswerError, build_submission
from assistant.checkin.schema import CheckinSchema, normalize_drops
from assistant.checkin.service import CheckinError
from assistant.checkin.workday import Holidays
from assistant.vault.frontmatter import Document

from .conftest import CHECKINS, EXAMPLE_VAULT

SCHEMA = CheckinSchema.from_json((EXAMPLE_VAULT / "_sistema/checkin/schema.json").read_text())


def test_every_example_daily_roundtrips_byte_identical():
    files = sorted((EXAMPLE_VAULT / CHECKINS).rglob("*.md"))
    assert len(files) > 40
    crlf = 0
    for p in files:
        raw = p.read_bytes().decode()
        crlf += "\r\n" in raw
        lf = raw.replace("\r\n", "\n")
        assert Document.parse(raw).render() == lf, p.name
    assert crlf == 1  # the CRLF fixture survived git


def test_check_daily_cli_passes_on_example(capsys):
    assert cli(["check-daily", str(EXAMPLE_VAULT), "--reapply"]) == 0
    assert "0 falhas" in capsys.readouterr().out


def test_workday_and_holidays():
    h = Holidays.from_frontmatter(
        {
            "feriados_2026": [{"data": dt.date(2026, 11, 20), "nome": "X"}],
            "pessoais_2026": ["2026-11-27"],
        }
    )
    assert h.is_workday(dt.date(2026, 11, 19))
    assert not h.is_workday(dt.date(2026, 11, 20))
    assert not h.is_workday(dt.date(2026, 11, 27))
    assert not h.is_workday(dt.date(2026, 11, 21))  # Saturday
    assert h.name(dt.date(2026, 11, 20)) == "X"


def test_normalize_drops():
    assert normalize_drops("10") == "10gts"
    assert normalize_drops(6) == "6gts"
    assert normalize_drops("nao") == "não"
    assert normalize_drops("muito") is None


def test_submission_visibility_and_else_values():
    sub = build_submission(
        SCHEMA, "matinal", {"modo": "descanso", "sono": 4, "local": None}, day_mode=None
    )
    assert sub.values["modo"] == "descanso"
    assert "prioridades" not in sub.values  # hidden, no senao
    assert "local" not in sub.values
    assert sub.values["local_detalhe"] is None  # hidden, senao: null
    sub = build_submission(
        SCHEMA, "matinal", {"modo": "trabalho", "local": "outro", "local_detalhe": " praça "}, None
    )
    assert sub.values["local_detalhe"] == "praça"


def test_submission_validation_errors_are_portuguese():
    with pytest.raises(AnswerError) as exc:
        build_submission(
            SCHEMA, "matinal", {"sono": 9, "agua": "talvez", "vitamina": "20gts", "x": 1}, None
        )
    errors = exc.value.errors
    assert set(errors) == {"sono", "agua", "vitamina", "x"}
    assert "1 a 5" in errors["sono"]


def test_evening_without_known_mode_asks_for_it():
    sub = build_submission(SCHEMA, "noturno", {"modo": "leve", "foco": 3}, day_mode=None)
    assert sub.values["modo"] == "leve" and sub.values["foco"] == 3
    sub = build_submission(SCHEMA, "noturno", {"foco": 3}, day_mode="descanso")
    assert "foco" not in sub.values


def test_new_daily_and_merge_order():
    text = new_daily(SCHEMA, dt.date(2026, 12, 1), True, {"matinal": "09:00", "noturno": None})
    assert text == (
        "---\ndata: 2026-12-01\nmodo: trabalho\ndia_util: true\n"
        'checkin_manha_horario: "09:00"\ncheckin_matinal_status: aguardando\n'
        "checkin_noite_horario: null\ncheckin_noturno_status: aguardando\n---\n"
    )
    # Evening first: its keys go at the end.
    eve = build_submission(SCHEMA, "noturno", {"humor_dia": 4, "leitura": "sim"}, "trabalho")
    text = apply_checkin(SCHEMA, text, "noturno", eve)
    # Morning later: its keys go before the evening block.
    mor = build_submission(SCHEMA, "matinal", {"modo": "leve", "sono": 5}, None)
    text = apply_checkin(SCHEMA, text, "matinal", mor)
    keys = Document.parse(text).keys()
    assert keys.index("sono") < keys.index("humor_dia")
    data = read_daily(text)
    assert data["modo"] == "leve"
    assert data["checkin_matinal_status"] == "completo"
    assert data["checkin_noturno_status"] == "completo"
    assert keys.index("modo") == 1  # mode kept in place


def test_merge_preserves_unknown_and_preserved_keys_and_nulls_stale():
    text = (
        "---\ndata: 2026-11-10\nmodo: trabalho\nnota: algo\nlembrete_categoria: geral\n"
        "checkin_matinal_status: pendente\nprioridades: sim\nlocal: casa\nextra: 1\n---\nCorpo\n"
    )
    sub = build_submission(SCHEMA, "matinal", {"modo": "descanso", "sono": 3}, None)
    out = apply_checkin(SCHEMA, text, "matinal", sub, stale=["prioridades", "local", "agua"])
    data = read_daily(out)
    assert data["nota"] == "algo" and data["extra"] == 1 and data["lembrete_categoria"] == "geral"
    assert data["prioridades"] is None and data["local"] is None
    assert "agua: null" in out  # visible but unanswered
    assert out.endswith("---\nCorpo\n")


def test_service_submit_creates_year_folder_and_marks_complete(services, vault_dir):
    svc = services.checkins
    day = dt.date(2026, 1, 1) if svc.today() >= dt.date(2026, 1, 1) else svc.today()
    path = svc.submit(day, "matinal", {"modo": "descanso", "sono": 4}, actor="teste")
    assert (vault_dir / path).exists()
    data = read_daily((vault_dir / path).read_text())
    assert data["checkin_matinal_status"] == "completo"
    assert data["checkin_manha_horario"] == "09:00"  # from the routine file
    assert svc.is_complete(day, "matinal")
    row = services.db.query_one("SELECT actor, action FROM audit_log ORDER BY id DESC")
    assert (row["actor"], row["action"]) == ("teste", "checkin")


def test_service_rejects_future_and_invalid_without_writing(services, vault_dir):
    svc = services.checkins
    with pytest.raises(CheckinError):
        svc.submit(svc.today() + dt.timedelta(days=1), "matinal", {}, actor="t")
    day = svc.today() - dt.timedelta(days=400)
    with pytest.raises(AnswerError):
        svc.submit(day, "matinal", {"sono": 7}, actor="t")
    assert not (vault_dir / svc.path_for(day)).exists()


def test_service_default_mode_follows_holidays(services):
    svc = services.checkins
    assert svc.load(dt.date(2026, 11, 19), "matinal").answers["modo"] == "trabalho"
    state = svc.load(dt.date(2027, 1, 1), "matinal") if svc.today() >= dt.date(2027, 1, 1) else None
    if state:
        assert state.answers["modo"] is None
    holiday = svc.load(dt.date(2026, 11, 20), "matinal")  # file exists: keeps recorded mode
    assert holiday.holiday == "Consciência Negra"


def test_index_has_checkins(services):
    row = services.db.query_one("SELECT statuses FROM checkins WHERE date = '2026-12-10'")
    assert json.loads(row["statuses"]) == {"matinal": "aguardando", "noturno": "aguardando"}
