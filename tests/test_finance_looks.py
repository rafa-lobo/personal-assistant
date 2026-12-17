"""How accounts, categories and payment types look. All data is invented."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from assistant.finance import looks
from assistant.finance.model import FinanceError

from .test_mcp_server import call

ROOT = "2. Areas/Finanças Pessoais"
STATIC = Path(__file__).resolve().parent.parent / "assistant/web/static"
SPRITE = set(re.findall(r'<symbol id="([^"]+)"', (STATIC / "icons/ui.svg").read_text()))


def test_every_icon_is_in_the_sprite():
    payments = {name for name, _ in looks.PAYMENTS.values() if name != looks.CARD}
    assert set(looks.CATEGORY_ICONS) | payments <= SPRITE
    assert {name for _, name in looks.KEYWORDS} <= set(looks.CATEGORY_ICONS)


def test_icons_used_by_templates_exist():
    used = set()
    for template in (STATIC.parent / "templates").glob("*.html"):
        used |= set(re.findall(r"icon\('([a-z0-9-]+)'", template.read_text()))
    assert used and used <= SPRITE


def test_the_sprite_has_no_icon_nobody_uses():
    named = {name for name, _ in looks.PAYMENTS.values()} | set(looks.CATEGORY_ICONS)
    for template in (STATIC.parent / "templates").glob("*.html"):
        text = template.read_text()
        # Every quoted word: icons also come from lists in the templates.
        named |= set(re.findall(r"'([a-z0-9-]+)'", text))
    assert not SPRITE - named


def test_settings_use_a_gear():
    assert "settings" in SPRITE
    assert not {"settings-2", "pix", "wallet-cards"} & SPRITE


def test_the_sprite_has_only_shapes():
    sprite = (STATIC / "icons/ui.svg").read_text()
    tags = set(re.findall(r"<([a-zA-Z]+)", sprite))
    shapes = {"path", "circle", "rect", "line", "polyline", "polygon", "ellipse"}
    assert tags <= shapes | {"svg", "symbol"}
    assert not re.search(r"\son\w+=|href=", sprite)


@pytest.mark.parametrize(
    ("kind", "bank_type", "icon", "words"),
    [
        ("cartao", "PIX", "cartao", "cartão de crédito"),
        ("cartao", "ENCARGOS_JUROS", "cartao", "cartão de crédito"),
        ("corrente", "BOLETO", "barcode", "boleto"),
        ("corrente", "CONVENIO_ARRECADACAO", "barcode", "convênio"),
        ("corrente", "TARIFA_SERVICOS_AVULSOS", "percent", "tarifa"),
        ("corrente", "ENCARGOS_JUROS", "percent", "juros"),
        ("corrente", "PIX", "arrow-left-right", "Pix"),
        ("corrente", "CARTAO", "arrow-left-right", "débito"),
        ("corrente", "TED", "arrow-left-right", "transferência"),
        ("corrente", "OPERACAO_CREDITO", "arrow-left-right", "crédito liberado"),
        ("corrente", "RESGATE_APLIC_FINANCEIRA", "arrow-left-right", "aplicação"),
        ("corrente", "SAQUE", "arrow-left-right", "dinheiro"),
        ("dinheiro", "", "arrow-left-right", "dinheiro"),
        ("corrente", "OUTROS", "arrow-left-right", "conta"),
        ("corrente", "ALGO_NOVO", "arrow-left-right", "conta"),
        ("corrente", None, "arrow-left-right", "conta"),
        (None, None, "arrow-left-right", "conta"),
    ],
)
def test_payment(kind, bank_type, icon, words):
    mark, label = looks.payment(kind, bank_type)
    assert mark == icon and words in label


def test_there_are_four_payment_marks():
    marks = {mark for mark, _ in looks.PAYMENTS.values()}
    assert marks == {looks.CARD, "barcode", "percent", "arrow-left-right"}


@pytest.mark.parametrize(
    ("label", "group", "nature", "icon"),
    [
        ("Supermercado", "Comida", "despesa", "shopping-cart"),
        ("Luz", "Casa", "despesa", "zap"),
        ("Coisa nova", "Casa", "despesa", "house"),
        ("Coisa nova", "Outros", "receita", "arrow-down-to-line"),
        ("Coisa nova", "Outros", "despesa", "tag"),
    ],
)
def test_category_icon_guess(label, group, nature, icon):
    category = {"label": label, "grp": group, "nature": nature}
    assert looks.category_icon(category) == icon
    assert looks.category_icon({**category, "icon": "plane"}) == "plane"


def test_bank_mark_is_the_same_for_a_banks_account_and_card():
    account = looks.bank_mark({"name": "Banco Aurora"})
    card = looks.bank_mark({"name": "Cartão Aurora"})
    assert account == card and account[0] == "A" and account[1] in looks.COLORS
    chosen = {"name": "Conta", "initials": "BX", "color": "vinho"}
    assert looks.bank_mark(chosen) == ("BX", "vinho")


def test_identity_is_saved_and_cleared(services, vault_dir):
    f = services.finance
    saved = f.save_account(
        who="usuario",
        account_id="banco-exemplo",
        institution="Banco Aurora",
        initials="au",
        color="verde",
    )
    assert (saved["institution"], saved["initials"], saved["color"]) == (
        "Banco Aurora",
        "AU",
        "verde",
    )
    cleared = f.save_account(who="usuario", account_id="banco-exemplo", color="", initials="")
    assert (cleared["institution"], cleared["color"], cleared["initials"]) == (
        "Banco Aurora",
        None,
        None,
    )


def test_saving_without_looks_leaves_the_note_alone(services, vault_dir):
    note = vault_dir / ROOT / "Contas/Banco Exemplo.md"
    before = note.read_text()
    services.finance.save_account(
        who="usuario", account_id="banco-exemplo", institution="", initials="", color=""
    )
    assert note.read_text() == before


def test_unknown_looks_are_refused(services):
    f = services.finance
    with pytest.raises(FinanceError, match="cor"):
        f.save_account(who="usuario", account_id="banco-exemplo", color="red;}")
    with pytest.raises(FinanceError, match="sigla"):
        f.save_account(who="usuario", account_id="banco-exemplo", initials="ABC")
    with pytest.raises(FinanceError, match="ícone"):
        f.save_category(who="usuario", group="Casa", label="Luz", icon="../x")


def test_category_icon_survives_an_edit_that_does_not_send_it(services):
    f = services.finance
    values = dict(who="usuario", category_id="casa.aluguel", group="Casa", label="Aluguel")
    f.save_category(**values, icon="landmark")
    f.save_category(**values)
    icons = {c["id"]: c["icon"] for c in f.categories()}
    assert icons["casa.aluguel"] == "landmark"
    f.save_category(**values, icon="")
    assert {c["id"]: c["icon"] for c in f.categories()}["casa.aluguel"] is None


def test_a_bad_look_in_the_vault_does_not_drop_the_row(services, vault_dir):
    path = vault_dir / ROOT / "Categorias.md"
    text = path.read_text().replace("nome: Aluguel,", "nome: Aluguel, icone: nada,")
    path.write_text(text, encoding="utf-8")
    services.sync_once()
    assert {c["id"]: c["icon"] for c in services.finance.categories()}["casa.aluguel"] is None


def test_mcp_sets_identity(logged_client):
    svc = logged_client.app.state.services
    token = logged_client.app.state.mcp.oauth.create_manual("Assistente", svc.owner())
    account = call(
        logged_client,
        token,
        "save_account",
        account_id="cartao-exemplo",
        color="roxo",
        initials="CE",
        institution="Banco Exemplo",
    )["structuredContent"]
    assert (account["color"], account["initials"]) == ("roxo", "CE")
    category = call(
        logged_client,
        token,
        "save_category",
        category_id="casa.aluguel",
        group="Casa",
        label="Aluguel",
        icon="key-does-not-exist",
    )
    assert category["isError"]
    listed = call(logged_client, token, "list_accounts")["structuredContent"]["accounts"]
    assert "Banco Exemplo" in {a["institution"] for a in listed}
