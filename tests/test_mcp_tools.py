"""MCP tools, called directly (the server only wraps them)."""

from __future__ import annotations

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from assistant.mcp_server.tools import VaultTools, append_text, parse_pages

ACTOR = "Claude"


@pytest.fixture
def tools(services) -> VaultTools:
    return VaultTools(services)


def minimal_pdf(text: str) -> bytes:
    stream = f"BT /F1 18 Tf 20 100 Td ({text}) Tj ET".encode()
    objects = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 300 200]/Contents 4 0 R"
        b"/Resources<</Font<</F1 5 0 R>>>>>>",
        b"<</Length %d>>stream\n" % len(stream) + stream + b"\nendstream",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for n, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return out


def test_list_and_read(tools):
    root = tools.list_files("")
    assert "2. Areas" in root["folders"] and "_sistema" in root["folders"]
    assert all("/" not in f["path"] for f in root["files"])
    deep = tools.list_files("2. Areas/Casa", recursive=True)
    assert any(f["path"].endswith("Regar as plantas.md") for f in deep["files"])
    with pytest.raises(ToolError, match="não encontrada"):
        tools.list_files("Nao existe")

    note = tools.read_file("2. Areas/Casa/Tarefas/Regar as plantas.md")
    assert note["frontmatter"]["id"] == "rg7pl4nt" and note["version"]
    part = tools.read_file("2. Areas/Casa/Tarefas/Regar as plantas.md", offset=0, limit=10)
    assert len(part["content"]) == 10 and part["next_offset"] == 10


def test_paths_are_confined(tools):
    for bad in ("../fora.md", "/etc/passwd", ".obsidian/workspace.json", "a/../../x.md"):
        with pytest.raises(ToolError):
            tools.read_file(bad)
    with pytest.raises(ToolError, match="lixeira"):
        tools.create_note("_sistema/lixeira/x.md", "oi", actor=ACTOR)


def test_search_ignores_accents_and_filters_by_folder(tools):
    hits = tools.search("marcenaria orcamento")["results"]
    assert hits and "Orçamento da marcenaria" in hits[0]["path"]
    assert tools.search("marcenaria", folder="2. Areas")["results"] == []
    with pytest.raises(ToolError):
        tools.search("  ?? ")


def test_create_edit_append_rewrite(tools, services, vault_dir):
    path = "3. Resources/Receitas/Pão de queijo.md"
    created = tools.create_note(
        path,
        "# Pão de queijo\n\n## Ingredientes\n- polvilho\n\n## Preparo\nMisture.\n",
        actor=ACTOR,
    )
    with pytest.raises(ToolError, match="já existe"):
        tools.create_note(path, "x", actor=ACTOR)

    tools.edit_note(path, "Misture.", "Misture tudo.", actor=ACTOR)
    with pytest.raises(ToolError, match="não existe"):
        tools.edit_note(path, "inexistente", "x", actor=ACTOR)
    tools.append(path, "- queijo", section="Ingredientes", actor=ACTOR)
    tools.append(path, "Rende 20.", actor=ACTOR)
    text = (vault_dir / path).read_text(encoding="utf-8")
    assert "- polvilho\n- queijo\n\n## Preparo\nMisture tudo.\nRende 20.\n" in text
    with pytest.raises(ToolError, match="aparece 2 vezes"):
        tools.edit_note(path, "\n- ", "\n* ", actor=ACTOR)

    with pytest.raises(ToolError, match="mudou desde a leitura"):
        tools.rewrite_note(path, "novo", created["version"], actor=ACTOR)
    current = tools.read_file(path)["version"]
    tools.rewrite_note(path, "# Novo\n", current, actor=ACTOR)
    assert (vault_dir / path).read_text(encoding="utf-8") == "# Novo\n"

    actors = {
        r["actor"] for r in services.db.query("SELECT actor FROM audit_log WHERE path = ?", (path,))
    }
    assert actors == {ACTOR}
    # Writes are indexed immediately.
    assert tools.search("Novo", folder="3. Resources")["results"]


def test_move_delete_and_restore(tools, vault_dir):
    tools.create_note("0. Inbox/rascunho.md", "rascunho", actor=ACTOR)
    moved = tools.move("0. Inbox/rascunho.md", "3. Resources/rascunho.md", actor=ACTOR)
    assert moved["path"] == "3. Resources/rascunho.md"
    gone = tools.delete("3. Resources/rascunho.md", actor=ACTOR)
    assert gone["moved_to"].startswith("_sistema/lixeira/")
    assert (vault_dir / gone["moved_to"]).exists()  # never erased
    with pytest.raises(ToolError, match="lixeira"):
        tools.delete(gone["moved_to"], actor=ACTOR)
    tools.move(gone["moved_to"], "0. Inbox/rascunho.md", actor=ACTOR)  # restore is allowed
    assert (vault_dir / "0. Inbox/rascunho.md").exists()


def test_read_document(tools, vault_dir):
    (vault_dir / "3. Resources" / "contrato.pdf").write_bytes(minimal_pdf("Contrato de aluguel"))
    doc = tools.read_document("3. Resources/contrato.pdf")
    assert doc["total_pages"] == 1 and "Contrato de aluguel" in doc["pages"][0]["text"]
    with pytest.raises(ToolError, match="read_file"):
        tools.read_document("PARA.md")
    with pytest.raises(ToolError, match="read_document"):
        tools.read_file("3. Resources/contrato.pdf")
    assert parse_pages("1-3,5", 9) == [1, 2, 3, 5]
    with pytest.raises(ToolError):
        parse_pages("4-2", 9)


def test_task_tools(tools, services, clock, vault_dir):
    clock.set(2026, 12, 20, 9, 0)
    clock.install(services)
    created = tools.create_task(
        actor=ACTOR,
        title="Ligar para a construtora",
        when="2027-01-05 10:00",
        area="[[2. Areas/Casa/_Casa|Casa]]",
        description="Perguntar do cronograma.",
    )
    assert created["path"] == "2. Areas/Casa/Tarefas/Ligar para a construtora.md"
    text = (vault_dir / created["path"]).read_text(encoding="utf-8")
    assert "criada_por: Claude" in text and 'quando: "2027-01-05 10:00"' in text
    upcoming = tools.list_tasks("upcoming")["tasks"]
    assert any(t["id"] == created["id"] and t["due_at"] == "2027-01-05 10:00" for t in upcoming)

    tools.snooze_task(created["id"], "2027-01-06 09:00", actor=ACTOR)
    tools.mark_waiting(created["id"], follow_up_in="3 dias", note="mandei e-mail", actor=ACTOR)
    tools.resume_task(created["id"], actor=ACTOR)
    tools.update_task(created["id"], {"titulo": "Ligar para a construtora (obra)"}, actor=ACTOR)
    done = tools.complete_task(created["id"], note="resolvido", actor=ACTOR)
    assert done["result"].startswith("concluída")

    with pytest.raises(ToolError, match="filtro inválido"):
        tools.list_tasks("amanha")
    with pytest.raises(ToolError, match="não encontrada"):
        tools.complete_task("nao-existe", actor=ACTOR)
    with pytest.raises(ToolError, match="inválida"):
        tools.create_task(actor=ACTOR, title="Ruim", when="amanhã")


def test_checkin_and_habit_tools(tools):
    with pytest.raises(ToolError, match="sono"):
        tools.record_checkin("2026-12-10", "matinal", {"sono": 9}, actor=ACTOR)
    ok = tools.record_checkin(
        "2026-12-10", "matinal", {"modo": "trabalho", "sono": 4, "agua": "sim"}, actor=ACTOR
    )
    assert ok["status"] == "completo"
    days = tools.get_checkins("2026-12-09", "2026-12-10", fields=["sono"])["days"]
    assert days[-1]["fields"] == {"sono": 4}
    summary = tools.habits_summary(weeks=4)
    assert summary["habits"] and {"current_streak", "rate_percent"} <= set(summary["habits"][0])
    status = tools.status()
    assert status["timezone"] == "America/Sao_Paulo" and status["problems"]


def test_append_text_sections():
    doc = "# T\n\n## A\nlinha\n\n## B\nb\n"
    assert append_text(doc, "nova", "a", "x.md") == "# T\n\n## A\nlinha\nnova\n\n## B\nb\n"
    assert append_text(doc, "fim", "B", "x.md") == "# T\n\n## A\nlinha\n\n## B\nb\nfim\n"
    with pytest.raises(ToolError, match="seção"):
        append_text(doc, "x", "C", "x.md")


def test_shared_finance_export_tool(services, tools, vault_dir):
    from .test_shared_finance_export import DEC, configure, operation

    assert tools.shared_finances_export_status()["enabled"] is False
    with pytest.raises(ToolError, match="Ative"):
        tools.export_shared_finances("current")

    def write(path, text):
        target = vault_dir / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    configure(services, lambda path: services.vault.read_text(path)[0], write)
    operation(services.finance, "Café fictício")
    assert tools.export_shared_finances("2026-12", dry_run=True)["months"] == {
        "2026-12": "would_update"
    }
    assert services.storage.stat(DEC) is None
    assert tools.export_shared_finances("2026-12")["months"] == {"2026-12": "updated"}
    assert "2026-12" in tools.shared_finances_export_status()["months"]
    with pytest.raises(ToolError, match="AAAA-MM"):
        tools.export_shared_finances("../../outro")
