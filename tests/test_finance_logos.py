"""Bank logos, the card glyph and the open-bill clock. All data is invented."""

from __future__ import annotations

import base64
import datetime as dt
import re
import sqlite3
import struct
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from assistant.app import Services
from assistant.db import MIGRATIONS_DIR
from assistant.finance import looks
from assistant.finance.model import FinanceError, add_months

from .fake_pluggy import BANK, ITEM, FakePluggy
from .test_mcp_server import call

USER = "usuario"
ROOT = "2. Areas/Finanças Pessoais"
BANKS = Path(__file__).resolve().parent.parent / "assistant/web/static/banks"
FILES = sorted(BANKS.glob("*.svg"))
CONNECTORS_TEXT = """201 202 203 204 205 206 208 211 212 214 215 219 223 228 238 247 601 602 603 604
    606
    608 611 612 615 619 647 651 652 653 654 656 657 659 661 663 671 674 676 705 708 711
    716 717 719 720"""
CONNECTORS = CONNECTORS_TEXT.split()
SVG = "{http://www.w3.org/2000/svg}"
TAGS_TEXT = "svg g path rect circle ellipse polygon polyline defs linearGradient stop mask image"
TAGS = set(TAGS_TEXT.split())
ATTRS_TEXT = """viewBox width height x y x1 y1 x2 y2 cx cy r rx ry d points transform id fill stroke
    stroke-width stroke-linecap stroke-linejoin opacity fill-opacity fill-rule clip-rule
    offset stop-color stop-opacity gradientTransform gradientUnits maskUnits href
    preserveAspectRatio mask"""
ATTRS = set(ATTRS_TEXT.split())


@pytest.fixture
def svc(logged_client):
    return logged_client.app.state.services


def month_page(svc) -> str:
    return f"/financas?mes={svc.finance.today():%Y-%m}"


def spend(svc, account="cartao-exemplo", **changes):
    f = svc.finance
    row = f.create_transaction(
        who=USER,
        account=account,
        date=f.today().isoformat(),
        amount="-10",
        description="Compra Inventada",
    )
    if changes:
        f.edit_csv(
            f.ledger_path(dt.date.fromisoformat(row["data"])),
            lambda ledger: ledger.update(row["id"], changes),
            who="regra",
            action="test",
        )
    return f.transaction(row["id"])


def shown(html: str, row_id: str) -> str:
    return re.search(rf'<li id="l-{row_id}".*?</li>', html, re.S).group(0)


# ---- the published files


def test_every_connector_resolves_and_every_file_is_used():
    assert set(CONNECTORS) == set(looks.LOGO_IDS)
    used = set()
    for connector in CONNECTORS:
        picture = looks.picture(connector)
        used |= {picture["light"], picture["dark"] or picture["light"]}
    assert used == {path.name for path in FILES}


def test_a_notice_keeps_trademarks_out_of_the_license():
    text = (BANKS / "README.md").read_text(encoding="utf-8")
    assert "trademark" in text.lower() and "MIT" in text
    root = (BANKS.parents[3] / "README.md").read_text(encoding="utf-8")
    assert "trademark" in root.lower()


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.stem)
def test_published_logo_is_clean(path):
    text = path.read_text(encoding="utf-8")
    assert "<!" not in text and "<?" not in text
    assert not re.search(r"script|foreignObject|inkscape|sodipodi|metadata|<title|\son\w+=", text)
    root = ET.fromstring(text)
    ids = {e.get("id") for e in root.iter() if e.get("id")}
    for element in root.iter():
        assert element.tag.startswith(SVG) and element.tag[len(SVG) :] in TAGS
        assert set(element.attrib) <= ATTRS
        assert not (element.text or "").strip() and not (element.tail or "").strip()
        for name, value in element.attrib.items():
            if name == "href":
                if element.tag == f"{SVG}image":
                    assert value.startswith("data:image/png;base64,")
                    png_is_only_pixels(base64.b64decode(value.partition(",")[2], validate=True))
                else:
                    assert value[:1] == "#" and value[1:] in ids
            else:
                for target in re.findall(r"url\(([^)]*)\)", value):
                    assert target[:1] == "#" and target[1:] in ids


def png_is_only_pixels(data: bytes) -> None:
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    at, kinds = 8, set()
    while at < len(data):
        (size,) = struct.unpack(">I", data[at : at + 4])
        kinds.add(data[at + 4 : at + 8])
        at += 12 + size
    assert at == len(data) and kinds <= {b"IHDR", b"IDAT", b"IEND"}


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.stem)
def test_logos_share_one_box_and_are_small(path):
    assert ET.fromstring(path.read_bytes()).get("viewBox") == "0 0 26 20"
    assert path.stat().st_size < 50_000


# ---- which logo


def account_html(client, svc, account="cartao-exemplo") -> str:
    row = spend(svc, account)
    return shown(client.get(month_page(svc)).text, row["id"])


def test_the_chosen_logo_is_drawn_without_a_tile(logged_client, svc):
    svc.finance.save_account(who=USER, account_id="cartao-exemplo", logo="602")
    html = account_html(logged_client, svc)
    assert "/static/banks/202.svg" in html and "/static/banks/202-dark.svg" in html
    assert "prefers-color-scheme: dark" in html
    assert 'class="acct"' not in html


def test_marks_are_clock_then_glyph_then_logo(logged_client, svc):
    svc.finance.save_account(who=USER, account_id="cartao-exemplo", logo="201")
    row = spend(svc, status_banco="pendente")
    html = shown(logged_client.get(month_page(svc)).text, row["id"])
    order = [html.index(s) for s in ("ui.svg#clock", "ui.svg#card-filled", "/static/banks/")]
    assert order == sorted(order)


def test_an_account_and_its_card_may_differ(logged_client, svc):
    svc.finance.save_account(who=USER, account_id="cartao-exemplo", logo="652")
    svc.finance.save_account(who=USER, account_id="banco-exemplo", logo="651")
    assert "banks/652" in account_html(logged_client, svc, "cartao-exemplo")
    assert "banks/651" in account_html(logged_client, svc, "banco-exemplo")


def test_unknown_logos_are_refused_when_saved(svc):
    for bad in ("999", "../../app", '201" onload="x', "meu-banco"):
        with pytest.raises(FinanceError, match="logo"):
            svc.finance.save_account(who=USER, account_id="banco-exemplo", logo=bad)


@pytest.mark.parametrize("value", ["999", "[1, 2]", "{a: b}", "true", "'../../app'"])
def test_unknown_logos_in_a_note_are_ignored(services, vault_dir, value):
    note = vault_dir / ROOT / "Contas/Banco Exemplo.md"
    note.write_text(note.read_text().replace("---\n", f"---\nlogo: {value}\n", 1), "utf-8")
    services.sync_once()
    assert services.finance.account("banco-exemplo")["logo"] is None


def test_a_note_written_by_hand_takes_a_number(services, vault_dir):
    note = vault_dir / ROOT / "Contas/Banco Exemplo.md"
    note.write_text(note.read_text().replace("---\n", "---\nlogo: 651\n", 1), "utf-8")
    services.sync_once()
    assert services.finance.account("banco-exemplo")["logo"] == "651"
    services.indexer.reindex_all()
    assert services.finance.account("banco-exemplo")["logo"] == "651"


def test_a_note_with_the_old_color_still_works(services, vault_dir):
    note = vault_dir / ROOT / "Contas/Banco Exemplo.md"
    note.write_text(note.read_text().replace("---\n", "---\ncor: vinho\n", 1), "utf-8")
    services.sync_once()
    assert services.finance.account("banco-exemplo")["name"]
    services.finance.save_account(who=USER, account_id="banco-exemplo", initials="BX")
    assert "cor: vinho" in note.read_text(), "unknown keys survive"
    assert not services.db.query("SELECT 1 FROM problems WHERE path LIKE '%Banco Exemplo%'")


def test_choosing_in_settings(logged_client, svc):
    page = logged_client.get("/financas/contas").text
    assert 'name="cor"' not in page
    for option in ("Automática", "Sem logo", 'value="201"', 'loading="lazy"'):
        assert option in page
    form = {"conta": "banco-exemplo", "nome": "Banco Exemplo", "ativa": "sim"}
    logged_client.post("/financas/contas", data={**form, "logo": "651"})
    assert svc.finance.account("banco-exemplo")["logo"] == "651"
    logged_client.post("/financas/contas", data={**form, "logo": ""})
    assert svc.finance.account("banco-exemplo")["logo"] is None


def synced(settings, connector):
    bank = FakePluggy()
    if connector is not None:
        bank.item["connector"] = {"id": connector, "name": "Banco Inventado"}
    keys = {"pluggy_client_id": "i", "pluggy_client_secret": "s", "pluggy_item_ids": ITEM}
    svc = Services(settings.model_copy(update=keys), pluggy_transport=bank.transport)
    svc.sync_once()
    svc.finance_sync.discover()
    svc.finance_sync.map_account(BANK, who=USER, account="banco-exemplo")
    assert svc.finance_sync.run()["errors"] == []
    return svc, bank


def logo_of(svc, account="banco-exemplo"):
    [found] = [a for a in svc.finance.accounts() if a["id"] == account]
    return looks.account_logo(found)


def test_automatic_is_the_banks_connector_and_asks_nothing_more(settings):
    svc, bank = synced(settings, 601)
    assert logo_of(svc) == "201"
    items = [path for _, path in bank.seen if path.startswith("/items/")]
    assert len(items) == 2, "one per run: the discovery and the sync"
    svc.finance.save_account(who=USER, account_id="banco-exemplo", logo="651")
    assert logo_of(svc) == "651"
    svc.finance.save_account(who=USER, account_id="banco-exemplo", logo="nenhum")
    assert logo_of(svc) is None
    svc.finance.save_account(who=USER, account_id="banco-exemplo", logo="")
    assert logo_of(svc) == "201"


@pytest.mark.parametrize("connector", [None, 200, "x", True, {"a": 1}, 10**30])
def test_a_connector_without_a_file_shows_the_initial(settings, connector):
    svc, _ = synced(settings, connector)
    assert logo_of(svc) is None


def test_a_failed_read_keeps_the_connector(settings):
    svc, bank = synced(settings, 601)
    bank.fail[f"/items/{ITEM}"] = [404]
    svc.finance_sync.run()
    assert logo_of(svc) == "201"


def test_mcp_sets_and_lists_logos(logged_client, svc):
    token = logged_client.app.state.mcp.oauth.create_manual("Assistente", svc.owner())

    def use(name, **arguments):
        return call(logged_client, token, name, **arguments)

    saved = use("save_account", account_id="banco-exemplo", logo="651")["structuredContent"]
    assert saved["logo"] == "651"
    assert use("save_account", account_id="banco-exemplo", logo="999").get("isError")
    listed = use("list_accounts")["structuredContent"]
    assert "651" in listed["logos"]
    assert "651" in {a["logo"] for a in listed["accounts"]}


# ---- the clock


def test_an_open_bill_is_a_clock_without_a_line(logged_client, svc):
    row = spend(svc, status_banco="pendente")
    for url in (month_page(svc), "/financas/revisar"):
        html = shown(logged_client.get(url).text, row["id"])
        assert "fatura aberta" in html and "pendente no banco" not in html
        assert "txn-notes" not in html
        assert html.index("ui.svg#clock") < html.index("ui.svg#card-filled")
    preview = logged_client.get("/financas/resumo").text
    assert 'aria-label="fatura aberta"' in preview
    assert "fatura aberta" in logged_client.get(f"/financas/l/{row['id']}").text


def test_an_installment_still_to_come_says_so(logged_client, svc):
    month = add_months(f"{svc.finance.today():%Y-%m}", 2)
    row = spend(svc, status_banco="pendente", parcela="3", parcelas="5", competencia=month)
    html = shown(logged_client.get(f"/financas?mes={month}").text, row["id"])
    assert "parcela futura" in html and "fatura aberta" not in html
    assert "parcela futura" in logged_client.get(f"/financas/l/{row['id']}").text


def test_other_accounts_keep_the_words(logged_client, svc):
    row = spend(svc, "banco-exemplo", status_banco="pendente")
    html = shown(logged_client.get(month_page(svc)).text, row["id"])
    assert "pendente no banco" in html and "fatura aberta" not in html
    assert "pendente no banco" in logged_client.get(f"/financas/l/{row['id']}").text


def test_a_posted_card_row_has_no_clock(logged_client, svc):
    row = spend(svc)
    assert "ui.svg#clock" not in shown(logged_client.get(month_page(svc)).text, row["id"])


# ---- the schema


def test_upgrade_from_the_previous_schema(settings):
    Path(settings.db_path).parent.mkdir(parents=True, exist_ok=True)
    old = sqlite3.connect(settings.db_path)
    old.execute(
        "CREATE TABLE schema_migrations (name TEXT PRIMARY KEY,"
        " applied_at TEXT DEFAULT CURRENT_TIMESTAMP)"
    )
    for script in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if script.name >= "009":
            continue
        old.executescript(script.read_text(encoding="utf-8"))
        old.execute("INSERT INTO schema_migrations (name) VALUES (?)", (script.name,))
    old.commit()
    old.close()
    svc = Services(settings)
    svc.sync_once()
    names = {r["name"] for r in svc.db.query("SELECT name FROM schema_migrations")}
    assert "011_finance_logos.sql" in names
    assert all("logo" in account for account in svc.finance.accounts())


@pytest.mark.parametrize(("choice", "dark"), [("claro", None), ("escuro", 'media="all"')])
def test_a_chosen_theme_picks_the_logo_file(logged_client, svc, choice, dark):
    svc.finance.save_account(who=USER, account_id="cartao-exemplo", logo="602")
    logged_client.cookies.set("tema", choice)
    html = account_html(logged_client, svc)
    assert "prefers-color-scheme" not in html
    assert ("202-dark.svg" in html) == bool(dark) and (dark or "") in html
