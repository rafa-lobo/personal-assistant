"""Theme, row icons and transaction time. All data is invented."""

from __future__ import annotations

import pytest

from assistant.finance import convert, looks

from .fake_pluggy import txn

ACCOUNT = {"closing_day": 25, "due_day": 5, "cycles": []}


def cells(raw, card=False):
    return convert.transaction(raw, card=card, account=ACCOUNT, bills={}, own_documents=set()).cells


@pytest.mark.parametrize(
    ("date", "time"),
    [
        ("2027-03-10T15:42:07.000Z", "12:42"),  # in the banks' time zone
        ("2027-03-10T00:00:00.000Z", ""),  # how date-only values arrive
        ("2027-03-10T03:00:00.000Z", ""),  # or as the bank's own midnight
        ("2027-03-10", ""),
    ],
)
def test_the_time_of_a_transaction(date, time):
    assert cells(txn("t1", -10.0, "2027-03-10") | {"date": date})["hora"] == time


def test_an_installment_has_the_time_of_the_purchase_not_of_the_posting():
    raw = txn("t2", 10.0, "2027-03-10")
    meta = {"installmentNumber": 2, "totalInstallments": 3}
    raw["creditCardMetadata"] = meta | {"purchaseDate": "2027-02-08T21:05:00.000Z"}
    assert cells(raw, card=True)["hora"] == "18:05"
    raw["creditCardMetadata"] = meta | {"purchaseDate": "2027-02-08"}
    assert cells(raw, card=True)["hora"] == ""


@pytest.mark.parametrize(
    ("label", "icon"),
    [("Barbearia", "scissors"), ("Barbeiro", "scissors"), ("Bicicleta", "bike"), ("Bike", "bike")],
)
def test_barber_and_bicycle_have_icons_of_their_own(label, icon):
    assert looks.category_icon({"label": label}) == icon
    assert icon in looks.CATEGORY_ICONS


@pytest.fixture
def web(logged_client):
    return logged_client


def choose(web, theme):
    return web.post("/configuracoes/tema", data={"tema": theme}, follow_redirects=False)


def test_the_theme_follows_the_system_until_one_is_chosen(web):
    page = web.get("/configuracoes").text
    assert "data-theme" not in page and 'content="light dark"' in page
    assert 'action="/configuracoes/tema"' in page


@pytest.mark.parametrize(("choice", "theme"), [("claro", "light"), ("escuro", "dark")])
def test_a_chosen_theme_holds_on_every_page(web, choice, theme):
    assert choose(web, choice).status_code == 303
    for url in ("/", "/configuracoes", "/tarefas"):
        page = web.get(url).text
        assert f'data-theme="{theme}"' in page and f'content="{theme}"' in page
        assert page.count('name="theme-color"') == 1


def test_going_back_to_the_system_theme(web):
    choose(web, "escuro")
    choose(web, "sistema")
    assert "data-theme" not in web.get("/").text


def test_an_unknown_theme_is_ignored(web):
    web.cookies.set("tema", '"><script>')
    page = web.get("/").text
    assert "data-theme" not in page and '<script>"' not in page
