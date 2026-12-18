"""Extrato, transaction and settings screens. All data is invented."""

from __future__ import annotations

import datetime as dt
import re
from urllib.parse import quote

import pytest

from assistant.finance.model import FinanceError

from .test_finance_description import BANK_TEXT, from_bank

MONTH = "/financas?mes=2026-12"


@pytest.fixture
def svc(logged_client):
    return logged_client.app.state.services


def item(html, row_id):
    return re.search(rf'<li id="l-{row_id}".*?</li>', html, re.S).group(0)


def test_row_has_category_left_and_origin_right(logged_client):
    row = item(logged_client.get(MONTH).text, "exemplo00003")
    order = [row.index(f'class="txn-{part}') for part in ("title", "amount", "cat", "origin")]
    assert order == sorted(order)
    assert "ui.svg#shopping-cart" in row
    assert "230,45" in row and 'aria-label="sugerida"' in row


def test_row_without_category_asks_for_one(logged_client):
    row = item(logged_client.get(MONTH).text, "exemplo00004")
    assert "Definir categoria" in row and "needs" in row


def test_pix_row_shows_who_the_arrows_and_says_pix(logged_client, svc):
    from_bank(svc, "exemplo00002", tipo_banco="PIX", contraparte="Pessoa Inventada")
    row = item(logged_client.get(MONTH).text, "exemplo00002")
    assert "Pessoa Inventada" in row and "ui.svg#arrow-left-right" in row
    assert 'aria-label="Banco Exemplo, Pix"' in row
    detail = logged_client.get("/financas/l/exemplo00002").text
    assert "Banco Exemplo, Pix" in detail


def test_only_credit_is_a_filled_card(logged_client):
    html = logged_client.get(MONTH).text
    card, account = item(html, "exemplo00003"), item(html, "exemplo00002")
    assert "ui.svg#card-filled" in card
    assert "ui.svg#credit-card" not in card and "ui.svg#arrow-left-right" not in card
    # The card is the size of the other glyphs, has no letters and stands left of the bank.
    svg = re.search(r"<svg([^>]*)><use[^>]*#card-filled", card).group(1)
    assert re.search(r'class="i s credit"', svg)
    assert card.index("#card-filled") < card.index('class="bank"')
    assert 'aria-label="Cartão Exemplo, cartão de crédito"' in card
    assert 'class="acct"' in account and "card-filled" not in account


def test_finance_tabs_have_icons_and_the_count(logged_client):
    html = logged_client.get(MONTH).text
    tabs = re.search(r'<nav class="sections".*?</nav>', html, re.S).group(0)
    assert "ui.svg#list" in tabs and "ui.svg#inbox" in tabs
    assert re.search(r'<span class="ico">.*?<span class="badge info">2</span></span>', tabs)
    assert "Contas" not in tabs


def test_day_total_leaves_transfers_out(logged_client, svc):
    for amount, category in (("-10", "comida.fora"), ("-700", "entre-contas.transferencias")):
        svc.finance.create_transaction(
            who="usuario",
            account="banco-exemplo",
            date="2026-12-14",
            amount=amount,
            description="Teste inventado",
            category=category,
        )
    html = logged_client.get(MONTH).text
    assert re.search(r'14 dez(?: 2026)?</h3>\s*<span class="amount">−10,00</span>', html)


def test_installment_of_an_earlier_purchase_has_its_own_section(logged_client, svc):
    from_bank(svc, data="2026-09-10", competencia="2026-12", parcela="4", parcelas="6")
    html = logged_client.get(MONTH).text
    assert html.index("Parcelas de compras anteriores") < html.index('id="l-exemplo00004"')
    assert "4/6" in item(html, "exemplo00004")


def test_filter_shows_its_own_sum(logged_client):
    html = logged_client.get(f"{MONTH}&conta=cartao-exemplo").text
    assert "Filtrado: 2" in html and "−292,45" in html


def test_detail_goes_back_to_the_filtered_list(logged_client):
    here = f"{MONTH}&conta=cartao-exemplo"
    html = logged_client.get(here).text
    link = re.search(r'href="(/financas/l/exemplo00004[^"]*)"', html).group(1)
    detail = logged_client.get(link.replace("&amp;", "&")).text
    assert 'href="/financas?mes=2026-12&amp;conta=cartao-exemplo#l-exemplo00004"' in detail


@pytest.mark.parametrize(
    "volta",
    ["https://exemplo.test", "//exemplo.test", "/financasx", "/tarefas", "/financas/../tarefas"],
)
def test_back_link_stays_inside_finance(logged_client, volta):
    html = logged_client.get(f"/financas/l/exemplo00004?volta={quote(volta, safe='')}").text
    assert 'href="/financas?mes=2026-12#l-exemplo00004"' in html


def test_renaming_on_the_screen_keeps_the_bank_text(logged_client, svc):
    row = from_bank(svc)
    data = {"acao": "descricao", "versao": row["versao"], "exibida": "Mercado da esquina"}
    html = logged_client.post(f"/financas/l/{row['id']}", data=data).text
    assert "Mercado da esquina" in html and BANK_TEXT in html and "Voltar ao original" in html
    data = {"acao": "original", "versao": svc.finance.transaction(row["id"])["versao"]}
    html = logged_client.post(f"/financas/l/{row['id']}", data=data).text
    assert "Mercado da esquina" not in html
    assert svc.finance.transaction(row["id"])["titulo"] == BANK_TEXT


def test_owner_text_is_escaped_everywhere(logged_client, svc):
    attack = '"><img src=x onerror=alert(1)>'
    from_bank(svc, descricao_editada=attack, nota=attack, contraparte=attack)
    for url in (MONTH, "/financas/l/exemplo00004", "/financas/revisar"):
        assert "<img" not in logged_client.get(url).text


def test_settings_change_icon_and_bank_mark(logged_client, svc):
    category = {"id": "casa.aluguel", "grupo": "Casa", "nome": "Aluguel", "icone": "landmark"}
    logged_client.post("/financas/categorias", data={**category, "natureza": "despesa"})
    assert "ui.svg#landmark" in item(logged_client.get(MONTH).text, "exemplo00002")
    account = {"conta": "cartao-exemplo", "nome": "Cartão Exemplo", "ativa": "sim"}
    logged_client.post("/financas/contas", data={**account, "sigla": "bx", "logo": "nenhum"})
    row = item(logged_client.get(MONTH).text, "exemplo00003")
    assert ">BX<" in row and "/static/banks/" not in row


def test_month_of_fifteen_hundred_rows_is_paged(logged_client, svc):
    def change(ledger):
        base = dict(ledger.get("exemplo00002"))
        for i in range(1500):
            ledger.add({**base, "id": f"volume{i:05d}", "valor": "-1.00"})

    path = svc.finance.ledger_path(dt.date(2026, 12, 1))
    svc.finance.edit_csv(path, change, who="usuario", action="test")
    first = logged_client.get(MONTH).text
    assert first.count('<li id="l-') == 500 and "inicio=500" in first


@pytest.mark.parametrize(
    ("tipo", "shown", "hidden"),
    [
        ("credito", "exemplo00003", "exemplo00002"),
        ("conta", "exemplo00002", "exemplo00003"),
    ],
)
def test_statement_shows_one_kind_of_account(logged_client, svc, tipo, shown, hidden):
    html = logged_client.get(f"{MONTH}&tipo={tipo}").text
    assert f'id="l-{shown}"' in html and f'id="l-{hidden}"' not in html
    switch = re.search(r'<nav class="switch".*?</nav>', html, re.S).group(0)
    assert re.search(rf'tipo={tipo}[^>]*aria-current="page"', switch)
    assert f'name="tipo" value="{tipo}"' in html  # a search stays in it
    assert f"tipo={tipo}" in re.search(r'href="([^"]+)" aria-label="Mês anterior"', html).group(1)
    assert f"tipo%3D{tipo}" in item(html, shown)  # and so does the way back from a row
    assert "Filtrado" not in html


def test_day_totals_follow_the_switch(logged_client, svc):
    for account, amount in (("banco-exemplo", "-10"), ("cartao-exemplo", "-30")):
        svc.finance.create_transaction(
            who="usuario",
            account=account,
            date="2026-12-14",
            amount=amount,
            description="Teste inventado",
            category="comida.fora",
        )
    for tipo, total in (("", "40,00"), ("conta", "10,00"), ("credito", "30,00")):
        html = logged_client.get(f"{MONTH}&tipo={tipo}").text
        day = r'14 dez(?: 2026)?</h3>\s*<span class="amount">−'
        assert re.search(f"{day}{total}</span>", html)


def test_account_and_credit_add_up_to_everything(svc):
    f = svc.finance
    parts = [f.totals("2026-12", account_kind=kind) for kind in ("conta", "credito")]
    whole = f.totals("2026-12")
    for key, cents in whole["cents"].items():
        assert cents == sum(p["cents"][key] for p in parts)
    assert whole["count"] == sum(p["count"] for p in parts)
    for _ in range(2):
        svc.indexer.reindex_all()
        assert f.totals("2026-12") == whole
        assert [f.totals("2026-12", account_kind=kind) for kind in ("conta", "credito")] == parts


def test_a_row_of_an_unknown_account_is_on_the_account_side(logged_client, svc):
    from_bank(svc, "exemplo00003", conta="conta-sumida")
    html = logged_client.get(f"{MONTH}&tipo=conta").text
    assert 'id="l-exemplo00003"' in html


def test_the_switch_drops_the_account_and_keeps_the_search(logged_client):
    html = logged_client.get(f"{MONTH}&conta=cartao-exemplo&q=mercado").text
    link = re.search(r'<a href="([^"]*tipo=conta[^"]*)"', html).group(1)
    assert "q=mercado" in link and "conta=cartao" not in link
    html = logged_client.get(f"{MONTH}&tipo=credito&q=mercado").text
    assert f'href="{MONTH}&amp;tipo=credito">Limpar</a>' in html


def test_an_unknown_kind_is_refused(logged_client, svc):
    with pytest.raises(FinanceError):
        svc.finance.totals("2026-12", account_kind="credito' OR '1'='1")
    assert logged_client.get(f"{MONTH}&tipo=debito").status_code == 400


@pytest.mark.parametrize("url", ["/configuracoes", MONTH, "/financas/contas"])
def test_settings_are_a_gear(logged_client, url):
    html = logged_client.get(url).text
    assert 'ui.svg#settings"' in html and "settings-2" not in html


def test_accounts_tab_is_a_bank(logged_client):
    html = logged_client.get("/financas/contas").text
    assert re.search(
        r'href="/financas/contas"[^>]*><span class="ico"><svg[^>]*><use[^>]*#landmark"', html
    )
