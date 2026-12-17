import datetime as dt

import pytest

from assistant.vault.frontmatter import Document, FrontmatterError, format_scalar

SAMPLE = """---
data: 2026-01-05
modo: trabalho
checkin_manha_horario: "08:30"

# Matinal
sono: 4
legado:
  a: true
  b: false
texto: null
---
Corpo da nota.
"""


def test_roundtrip_is_byte_identical():
    assert Document.parse(SAMPLE).render() == SAMPLE


def test_roundtrip_without_trailing_newline_and_without_frontmatter():
    for text in ["---\na: 1\n---", "sem frontmatter\n", "---\nnão fecha\n", ""]:
        assert Document.parse(text).render() == text


def test_crlf_and_bom_are_normalized():
    doc = Document.parse("﻿---\r\na: 1\r\n---\r\ncorpo\r\n")
    assert doc.render() == "---\na: 1\n---\ncorpo\n"


def test_data_parses_yaml_12():
    data = Document.parse(SAMPLE).data()
    assert data["data"] == dt.date(2026, 1, 5)
    assert data["checkin_manha_horario"] == "08:30"
    assert data["legado"] == {"a": True, "b": False}
    assert data["texto"] is None


def test_unquoted_time_stays_string():
    assert Document.parse("---\nh: 09:00\nb: não\n---\n").data() == {"h": "09:00", "b": "não"}


def test_set_unchanged_value_keeps_original_line():
    doc = Document.parse(SAMPLE)
    assert doc.set("checkin_manha_horario", "08:30") is False
    assert doc.render() == SAMPLE


def test_set_existing_key_replaces_in_place():
    doc = Document.parse(SAMPLE)
    doc.set("sono", 2)
    assert "sono: 2\nlegado:" in doc.render()


def test_set_replaces_nested_block_entirely():
    doc = Document.parse(SAMPLE)
    doc.set("legado", None)
    out = doc.render()
    assert "legado: null\ntexto: null" in out
    assert "  a: true" not in out


def test_new_key_goes_after_anchor_or_before_or_end():
    doc = Document.parse(SAMPLE)
    doc.set("humor", 5, after=["sono", "legado"])
    doc.set("novo", "x", before=["texto"])
    doc.set("fim", True)
    out = doc.render()
    assert "  b: false\nhumor: 5\nnovo: x\ntexto: null\nfim: true\n---" in out


def test_duplicate_keys_are_read_and_collapsed_on_write():
    text = "---\nstatus: completo\nx: 1\nstatus: aguardando\n---\n"
    doc = Document.parse(text)
    assert doc.duplicate_keys() == ["status"]
    assert doc.data()["status"] == "completo"  # first value wins
    doc.set("status", "completo")
    assert doc.render() == "---\nstatus: completo\nx: 1\n---\n"


def test_delete_key():
    doc = Document.parse(SAMPLE)
    assert doc.delete("legado")
    assert "legado" not in doc.render()
    assert not doc.delete("inexistente")


def test_broken_yaml_raises():
    with pytest.raises(FrontmatterError):
        Document.parse("---\nt: [abre\n---\n").data()


def test_set_on_file_without_frontmatter_creates_block():
    doc = Document.parse("corpo\n")
    doc.set("tipo", "tarefa")
    assert doc.render() == "---\ntipo: tarefa\n---\ncorpo\n"


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "null"),
        (True, "true"),
        (3, "3"),
        ("sim", "sim"),
        ("não", "não"),
        ("10gts", "10gts"),
        ("09:00", '"09:00"'),
        ("yes", '"yes"'),
        ("2026-12-10", '"2026-12-10"'),
        ("a: b", '"a: b"'),
        ("#tag", '"#tag"'),
        ("texto com acento, vírgula", "texto com acento, vírgula"),
        ("", '""'),
        ("linha\nduas", '"linha\\nduas"'),
        (dt.date(2026, 1, 2), "2026-01-02"),
    ],
)
def test_format_scalar(value, expected):
    assert format_scalar(value) == expected


@pytest.mark.parametrize(
    "text, expected",
    [
        ("---\ntipo: tarefa\n---\ncorpo\n", None),
        ("# Só texto\n\n---\n\nmais texto\n", None),
        ("Texto\n\n---\nautor: x\n", None),  # a rule followed by text, never closed
        ("  ---\n  tipo: tarefa\n  ---\n", "primeira linha"),
        ("\n---\ntipo: tarefa\n---\n", "primeira linha"),
        ("a\n---\ntipo: tarefa\ntitulo: X\n---\ncorpo\n", "primeira linha"),
        ("---\ntipo: tarefa\ntitulo: X\n\ncorpo\n", "fechamento"),
    ],
)
def test_frontmatter_hint(text, expected):
    from assistant.vault.frontmatter import frontmatter_hint

    hint = frontmatter_hint(text)
    assert (hint is None) if expected is None else (expected in hint)


def test_a_date_that_does_not_exist_is_one_notes_problem(services, vault_dir):
    (vault_dir / "Data errada.md").write_text("---\ndesde: 2027-02-30\n---\n", encoding="utf-8")
    (vault_dir / "Outra nota.md").write_text("---\ntitulo: Segue\n---\n", encoding="utf-8")
    services.sync_once()
    assert services.db.query_one("SELECT last_error FROM sync_state")["last_error"] is None
    assert services.db.query_one("SELECT 1 FROM files WHERE path = 'Outra nota.md'")
    found = services.db.query_one("SELECT kind FROM problems WHERE path = 'Data errada.md'")
    assert found["kind"] == "leitura"
