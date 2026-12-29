"""Account and category notes change only through the finance service. All data is invented."""

from __future__ import annotations

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from assistant.mcp_server.tools import VaultTools
from assistant.vault.paths import ProtectedPath

from .test_mcp_server import call
from .test_onedrive_app import FakeMsal, make_client, sign_in
from .test_onedrive_app import drive as drive  # fixture

ACTOR = "Claude"
ROOT = "2. Areas/Finanças Pessoais"
ACCOUNT = f"{ROOT}/Contas/Banco Exemplo.md"
CARD = f"{ROOT}/Contas/Cartão Exemplo.md"
CATEGORIES = f"{ROOT}/Categorias.md"
FAKE = "tipo: conta\nid: conta-falsa\ntipo_conta: corrente\nespaco: outro\n"
NOTE = f"---\n{FAKE}---\nTexto\n"
PLAIN = f"{ROOT}/Contexto.md"
REFUSED = "ferramentas de finanças"


@pytest.fixture
def tools(services) -> VaultTools:
    return VaultTools(services)


def refused(vault_dir, act, match=REFUSED):
    before = {p: p.read_bytes() for p in vault_dir.rglob("*") if p.is_file()}
    with pytest.raises(ToolError, match=match):
        act()
    assert {p: p.read_bytes() for p in vault_dir.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (ACCOUNT, "espaco: pessoal", "espaco: casal"),
        (ACCOUNT, "tipo_conta: corrente", "tipo_conta: cartao"),
        (CARD, "fechamento: 25", "fechamento: 9"),
        (CARD, 'desde: "2028-01"', 'desde: "2026-01"'),
        (CATEGORIES, "natureza: receita", "natureza: movimentacao"),
        (ACCOUNT, "tipo: conta", "tipo: nota"),  # turning it out of one
        (ACCOUNT, "---\ntipo: conta", " ---\ntipo: conta"),  # or hiding its properties
        (ACCOUNT, "espaco: pessoal", "espaco: [quebrado"),  # or breaking them
        (ACCOUNT, "espaco: pessoal\n---", "espaco: pessoal\n---x"),
        (ACCOUNT, "nome: Banco Exemplo", "nome: Banco Exemplo # comentário"),
    ],
)
def test_the_frontmatter_is_not_edited_as_text(tools, vault_dir, path, old, new):
    refused(vault_dir, lambda: tools.edit_note(path, old, new, actor=ACTOR))


@pytest.mark.parametrize("path", [ACCOUNT, CARD, CATEGORIES])
def test_the_frontmatter_is_not_rewritten(tools, vault_dir, path):
    read = tools.read_file(path)
    changed = read["content"].replace("tipo:", "extra: 1\ntipo:", 1)
    for content in (changed, "Só texto\n", NOTE):
        refused(
            vault_dir, lambda c=content: tools.rewrite_note(path, c, read["version"], actor=ACTOR)
        )


@pytest.mark.parametrize("path", [ACCOUNT, CATEGORIES])
def test_the_body_is_still_a_note(tools, vault_dir, path):
    head = (vault_dir / path).read_text().rsplit("---\n", 1)[0]
    tools.append(path, "Observação do dono.", actor=ACTOR)
    tools.edit_note(path, "Observação do dono.", "Observação revista.", actor=ACTOR)
    read = tools.read_file(path)
    tools.rewrite_note(path, read["content"] + "Mais uma linha.\n", read["version"], actor=ACTOR)
    text = (vault_dir / path).read_text()
    assert text.startswith(f"{head}---\n") and "revista.\nMais uma linha." in text


def test_the_body_of_a_note_that_ends_at_its_delimiter(tools, services, vault_dir):
    file = vault_dir / ACCOUNT
    file.write_text(file.read_text().split("\n---\n")[0] + "\n---")
    services.sync_once()
    tools.append(ACCOUNT, "Texto", actor=ACTOR)
    assert file.read_text().endswith("---\nTexto\n")


@pytest.mark.parametrize("path", [ACCOUNT, CATEGORIES])
def test_they_are_neither_moved_nor_deleted(tools, vault_dir, path):
    for to in ("0. Inbox/levada.md", f"{ROOT}/Renomeada.md", f"{path}.txt"):
        refused(vault_dir, lambda to=to: tools.move(path, to, actor=ACTOR))
    refused(vault_dir, lambda: tools.delete(path, actor=ACTOR))


@pytest.mark.parametrize(
    "content",
    [
        NOTE,
        NOTE.replace("\n", "\r\n"),
        f"\ufeff{NOTE}",
        f"\ufeff\ufeff{NOTE}",  # the index reads past both
        NOTE.replace("tipo: conta", "'tipo': conta"),
        NOTE.replace("tipo: conta", "tipo: !!str conta"),
        NOTE.replace("tipo: conta", "tipo: conta\ntipo: nota"),  # the first one wins
        "---\n{tipo: conta, id: conta-falsa, tipo_conta: corrente}\n---\n",
        "---\ntipo: categorias\ncategorias:\n  - {id: a.b, nome: B}\n---\n",
        "---\ntipo: conta\nespaco: [quebrado\n---\n",  # one fix away from being one
        f" {NOTE}",
    ],
)
def test_a_note_is_not_created_as_one(tools, vault_dir, content):
    path = f"{ROOT}/Contas/Falsa.md"
    refused(vault_dir, lambda: tools.create_note(path, content, actor=ACTOR))


@pytest.mark.parametrize(
    "path",
    [
        f"{ROOT}/Falsa.md",
        f"{ROOT.upper()}/Contas/Falsa.MD",
        f"{ROOT}./Contas/Falsa.md.",
        f"{ROOT}/Contas/Falsa.md .",
        "2. Areas/Financ\u0327as Pessoais/Falsa.md",
        f"x/../{ROOT}/Falsa.md",
        ROOT.replace("/", "\\") + "\\Falsa.md",
    ],
)
def test_other_spellings_of_the_folder_do_not_help(tools, vault_dir, path):
    match = f"{REFUSED}|só arquivos de texto"
    refused(vault_dir, lambda: tools.create_note(path, NOTE, actor=ACTOR), match)
    tools.create_note("0. Inbox/Modelo.md", NOTE, actor=ACTOR)
    refused(vault_dir, lambda: tools.move("0. Inbox/Modelo.md", path, actor=ACTOR))
    with pytest.raises(ProtectedPath):
        tools.vault.write_text(path, NOTE, None, actor=ACTOR, action="x")


def test_a_note_is_not_turned_into_one(tools, vault_dir):
    version = tools.create_note(PLAIN, "Contexto\n", actor=ACTOR)["version"]
    refused(vault_dir, lambda: tools.rewrite_note(PLAIN, NOTE, version, actor=ACTOR))
    refused(vault_dir, lambda: tools.edit_note(PLAIN, "Contexto", NOTE, actor=ACTOR))
    empty = f"{ROOT}/Vazia.md"
    tools.create_note(empty, "", actor=ACTOR)
    refused(vault_dir, lambda: tools.append(empty, NOTE, actor=ACTOR))
    other = f"{ROOT}/Outra.md"
    tools.create_note(other, "---\ntipo: nota\n---\nTexto\n", actor=ACTOR)
    refused(vault_dir, lambda: tools.edit_note(other, "tipo: nota", "tipo: conta", actor=ACTOR))


def test_a_note_is_not_moved_or_restored_into_one(tools, vault_dir):
    outside = "0. Inbox/Rascunho.md"
    tools.create_note(outside, NOTE, actor=ACTOR)  # outside the finance folder it is none
    refused(vault_dir, lambda: tools.move(outside, f"{ROOT}/Contas/Falsa.md", actor=ACTOR))
    text = "0. Inbox/Rascunho.txt"
    tools.create_note(text, NOTE, actor=ACTOR)
    refused(vault_dir, lambda: tools.move(text, f"{ROOT}/Contas/Falsa.md", actor=ACTOR))
    trashed = tools.delete(outside, actor=ACTOR)["moved_to"]
    refused(vault_dir, lambda: tools.move(trashed, f"{ROOT}/Falsa.md", actor=ACTOR))


def test_broken_properties_of_a_finance_note_are_left_to_the_owner(tools, services, vault_dir):
    file = vault_dir / ACCOUNT
    broken = file.read_text().replace("espaco: pessoal", "espaco: [pessoal") + "Corpo\n"
    file.write_text(broken)
    services.sync_once()
    refused(vault_dir, lambda: tools.edit_note(ACCOUNT, "[pessoal", "casal", actor=ACTOR))
    refused(vault_dir, lambda: tools.delete(ACCOUNT, actor=ACTOR))
    tools.edit_note(ACCOUNT, "Corpo", "Corpo novo", actor=ACTOR)


def test_task_tools_are_not_a_way_around(tools, services, vault_dir):
    task = f"{ROOT}/Tarefas/Pagar.md"
    (vault_dir / task).parent.mkdir(parents=True)
    (vault_dir / task).write_text(
        "---\ntipo: tarefa\nid: pagar123\ntitulo: Pagar\nstatus: aberta\nmodo: unica\n---\n"
    )
    services.sync_once()
    tools.update_task(task, {"titulo": "Pagar conta"}, actor=ACTOR)
    with pytest.raises(ToolError):
        tools.update_task(task, {"tipo": "conta"}, actor=ACTOR)
    assert "tipo: tarefa" in (vault_dir / task).read_text()


def test_the_write_path_itself_refuses(services, vault_dir):
    """So whatever tool or route comes next is covered without remembering to check."""
    text, meta = services.vault.read_text(ACCOUNT)
    changed = text.replace("pessoal", "casal")
    with pytest.raises(ProtectedPath):
        services.vault.write_text(ACCOUNT, changed, meta.version, actor="app", action="x")
    with pytest.raises(ProtectedPath):
        services.vault.update_text(ACCOUNT, lambda _: changed, actor="app", action="x")
    with pytest.raises(ProtectedPath):
        services.vault.trash(ACCOUNT, actor="app")
    with pytest.raises(ProtectedPath):
        services.vault.move(ACCOUNT, "0. Inbox/x.md", actor="app")


def test_other_notes_of_the_finance_folder_stay_notes(tools, vault_dir):
    tools.create_note(PLAIN, "---\ntema: contexto\n---\nTexto\n", actor=ACTOR)
    tools.edit_note(PLAIN, "tema: contexto", "tema: metas", actor=ACTOR)
    tools.move(PLAIN, f"{ROOT}/Contexto 2.md", actor=ACTOR)
    tools.delete(f"{ROOT}/Contexto 2.md", actor=ACTOR)
    tools.create_note("0. Inbox/Exemplo de conta.md", NOTE, actor=ACTOR)


def test_the_owners_edits_still_work(logged_client, vault_dir):
    svc = logged_client.app.state.services
    saved = logged_client.post(
        "/financas/contas",
        data={
            "conta": "banco-exemplo",
            "nome": "Banco Renomeado",
            "tipo": "corrente",
            "espaco": "casal",
            "ativa": "sim",
        },
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert svc.finance.account("banco-exemplo")["space"] == "casal"
    category = logged_client.post(
        "/financas/categorias",
        data={"nome": "Padaria", "grupo": "Comida", "natureza": "despesa"},
        follow_redirects=False,
    )
    assert category.status_code == 303 and "Padaria" in (vault_dir / CATEGORIES).read_text()
    file = vault_dir / ACCOUNT  # Obsidian
    file.write_text(file.read_text().replace("casal", "familia"))
    svc.sync_once()
    assert svc.finance.account("banco-exemplo")["space"] == "familia"


def test_the_finance_tools_still_work(tools, services):
    assert services.finance.enabled
    tools.save_category(actor=ACTOR, label="Feira", group="Comida")
    tools.save_account(actor=ACTOR, account_id="banco-exemplo", name="Banco Novo")


def test_over_mcp_it_says_where_to_go(logged_client):
    oauth = logged_client.app.state.mcp.oauth
    token = oauth.create_manual("teste", logged_client.app.state.services.owner())
    out = call(
        logged_client,
        token,
        "edit_note",
        path=ACCOUNT,
        old_text="espaco: pessoal",
        new_text="espaco: casal",
    )
    assert out.get("isError") and REFUSED in str(out)
    assert "save_account" in str(out)


def test_the_guard_holds_on_case_insensitive_onedrive(tmp_path, drive, monkeypatch):
    FakeMsal.accounts, FakeMsal.revoked = [], False
    client, services = make_client(tmp_path, drive, monkeypatch)
    with client:
        sign_in(client, "owner@example.com")
        client.post("/configurar/vault", data={"item_id": drive.vault_id}, follow_redirects=False)
        services.sync_once()
        tools, path = VaultTools(services), ACCOUNT.replace("Contas", "CONTAS")
        before = services.vault.read_text(ACCOUNT)[0]
        for act in (
            lambda: tools.edit_note(path, "pessoal", "casal", actor=ACTOR),
            lambda: tools.move(path, "0. Inbox/x.md", actor=ACTOR),
            lambda: tools.delete(path, actor=ACTOR),
        ):
            with pytest.raises(ToolError, match=REFUSED):
                act()
        assert services.vault.read_text(ACCOUNT)[0] == before


# ---- public holidays move due dates -----------------------------------------------

HOLIDAYS = "_sistema/feriados.md"


def holidays(vault_dir, body):
    (vault_dir / HOLIDAYS).write_text(f"---\n{body}---\nTexto\n")


def test_an_ai_cannot_change_the_public_holidays(tools, vault_dir):
    holidays(vault_dir, "feriados_2027:\n  - 2027-03-01\npessoais_2027:\n  - 2027-03-02\n")
    refused(
        vault_dir,
        lambda: tools.edit_note(HOLIDAYS, "2027-03-01", "2027-03-04", actor=ACTOR),
        "feriados",
    )
    refused(vault_dir, lambda: tools.delete(HOLIDAYS, actor=ACTOR), "feriados")
    refused(vault_dir, lambda: tools.move(HOLIDAYS, "0. Inbox/f.md", actor=ACTOR), "feriados")


def test_an_ai_still_records_a_personal_day_off(tools, vault_dir):
    holidays(vault_dir, "feriados_2027:\n  - 2027-03-01\npessoais_2027:\n  - 2027-03-02\n")
    tools.edit_note(HOLIDAYS, "2027-03-02", "2027-03-05", actor=ACTOR)
    tools.append(HOLIDAYS, "Observação.", actor=ACTOR)
    assert "2027-03-05" in (vault_dir / HOLIDAYS).read_text()


# ---- a category's nature moves totals ---------------------------------------------


def test_an_ai_changes_a_nature_only_with_approval(tools, services):
    made = tools.save_category(actor=ACTOR, label="Feira", group="Comida", essential=True)
    same = {"label": "Feira livre", "group": "Comida", "category_id": made["id"]}
    renamed = tools.save_category(actor=ACTOR, **same)
    assert (renamed["natureza"], renamed["essencial"]) == ("despesa", True)  # kept
    services.sync_once()
    with pytest.raises(ToolError, match="natureza"):
        tools.save_category(actor=ACTOR, **same, nature="receita")
    changed = tools.save_category(actor=ACTOR, **same, nature="receita", approval="pode mudar")
    assert changed["natureza"] == "receita"
