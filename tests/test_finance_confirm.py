"""Revisar confirms in place and loses nothing. All data is invented."""

from __future__ import annotations

import datetime as dt
import re
import shutil
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from assistant.app import Services, create_app

USER, AI = "usuario", "ia:Assistente"
ROOT = "2. Areas/Finanças Pessoais"
FAIR, OUT, GIFT = "comida.feira", "comida.fora", "pessoal.presentes"
URL = "/financas/revisar"
JSON = {"Accept": "application/json"}


@pytest.fixture
def svc(settings, vault_dir):
    shutil.rmtree(vault_dir / ROOT, ignore_errors=True)
    services = Services(settings, {"ASSISTANT_CONFIG__FINANCAS__ATIVO": "true"})
    services.sync_once()
    f = services.finance
    f.save_account(who=USER, name="Banco Fictício", kind="corrente")
    f.save_category(who=USER, group="Comida", label="Feira")
    f.save_category(who=USER, group="Comida", label="Fora")
    f.save_category(who=USER, group="Pessoal", label="Presentes")
    return services


@pytest.fixture
def web(settings, svc):
    with TestClient(create_app(settings, background_jobs=False, services=svc)) as client:
        client.post("/login/dev")
        yield client


def add(svc, description="Barraca Inventada", who=USER, category=None, date="2027-03-10", **kw):
    row = svc.finance.create_transaction(
        who=who,
        account="banco-ficticio",
        date=date,
        amount="-12,34",
        description=description,
        category=category,
    )
    return cells(svc, row, **kw) if kw else row


def cells(svc, row, **changes):
    """Change cells as the sync or a hand edit would."""
    path = svc.finance.ledger_path(dt.date.fromisoformat(row["data"]))
    svc.finance.edit_csv(
        path, lambda ledger: ledger.update(row["id"], changes), who="regra", action="test"
    )
    return now(svc, row)


def now(svc, row):
    return svc.finance.transaction(row["id"])


def decided(svc, *rows):
    found = [now(svc, row) for row in rows]
    return [(r["estado"], r.get("categoria", "")) for r in found]


class Form(HTMLParser):
    """What a browser without JavaScript sends from the form of Revisar."""

    def __init__(self, html: str):
        super().__init__()
        self.inside, self.select, self.fields, self.buttons = False, None, [], []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.inside = a.get("id") == "revisar"
        elif not self.inside:
            return
        elif tag == "input" and a.get("name"):
            if a.get("type") != "checkbox" or "checked" in a:
                self.fields.append([a["name"], a.get("value", "")])
        elif tag == "select":
            self.select = [a["name"], ""]
            self.fields.append(self.select)
        elif tag == "option" and self.select and "selected" in a:
            self.select[1] = a.get("value", "")
        elif tag == "button" and a.get("name"):
            self.buttons.append((a["name"], a.get("value", "")))

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False
        elif tag == "select":
            self.select = None

    def pick(self, key: str, category: str) -> None:
        [field] = [f for f in self.fields if f[0] == f"categoria.{key}"]
        field[1] = category

    def uncheck(self, key: str) -> None:
        self.fields = [f for f in self.fields if f[0] != f"item.{key}"]

    def send(self, web, button: tuple[str, str] | None = None, **options):
        data: dict[str, list[str]] = {}
        for name, value in self.fields + ([list(button)] if button else []):
            data.setdefault(name, []).append(value)
        return web.post(URL, data=data, **options)


def shown(web, url=URL) -> Form:
    return Form(web.get(url).text)


def rows_shown(html: str) -> dict[str, str]:
    """key: what the screen knows of each row of that purchase (id|version|facts|by rule)."""
    found = re.findall(r'data-key="([^"]+)"[^>]*data-rows="([^"]+)"', html)
    return dict(found)


def screen(web, url=URL) -> dict[str, str]:
    return rows_shown(web.get(url).text)


def tap(web, data: dict, known: dict[str, str]):
    """What the page's script sends."""
    body = {**data, "tela": [f"{key} {rows}" for key, rows in known.items()]}
    response = web.post(URL, data=body, headers=JSON, follow_redirects=False)
    assert response.headers["cache-control"] == "no-store"
    return response


def value(known: dict[str, str], key: str, category: str = "") -> str:
    parts = [entry.split("|") for entry in known[key].split()]
    return " ".join(f"{i}|{version}|{category}" for i, version, *_ in parts)


def picked(known: dict[str, str], *picks: tuple[str, str]) -> dict[str, str]:
    data = {}
    for key, category in picks:
        data[f"item.{key}"] = value(known, key)
        data[f"categoria.{key}"] = category
    return data


# ---- one button for everything the owner decided on the page


def test_confirm_all_takes_the_picked_rows_each_with_its_category(svc, web):
    suggested = add(svc, "Loja Sugerida", who=AI, category=FAIR)
    first, second = add(svc, "Loja Um"), add(svc, "Loja Dois")
    form = shown(web)
    form.pick(first["id"], OUT)
    form.pick(second["id"], GIFT)
    page = form.send(web)
    assert "3 confirmados" in page.text
    assert decided(svc, suggested, first, second) == [
        ("confirmada", FAIR),
        ("confirmada", OUT),
        ("confirmada", GIFT),
    ]


def test_a_row_without_a_category_is_never_sent(svc, web):
    picked_row, left = add(svc, "Loja Um"), add(svc, "Loja Dois")
    form = shown(web)
    form.pick(picked_row["id"], OUT)
    assert "1 confirmados" in form.send(web).text
    assert decided(svc, left) == [("pendente", "")]


def test_nothing_chosen_confirms_nothing(svc, web):
    row = add(svc, "Loja Um")
    page = shown(web).send(web)
    assert page.status_code == 422 and "categoria" in page.text
    assert decided(svc, row) == [("pendente", "")]


def test_an_unchecked_suggestion_stays(svc, web):
    kept, off = add(svc, "Loja Um", AI, FAIR), add(svc, "Loja Dois", AI, OUT)
    form = shown(web)
    form.uncheck(off["id"])
    form.send(web)
    assert decided(svc, kept, off) == [("confirmada", FAIR), ("sugerida", OUT)]


def test_a_merchants_checked_rows_get_the_groups_category(svc, web):
    rows = [add(svc) for _ in range(3)]
    form = shown(web)
    group = next(n for n, _ in form.fields if n.startswith("categoria."))[len("categoria.") :]
    out = next(v for n, v in form.fields if n == f"item.{group}" and rows[0]["id"] in v)
    form.fields.remove([f"item.{group}", out])
    form.pick(group, GIFT)
    assert "2 confirmados" in form.send(web).text
    assert decided(svc, rows[1], rows[2]) == [("confirmada", GIFT)] * 2
    assert now(svc, rows[0])["estado"] != "confirmada"


def test_another_category_replaces_the_suggestion_of_that_row(svc, web):
    row = add(svc, who=AI, category=FAIR)
    form = shown(web)
    form.pick(row["id"], GIFT)
    form.send(web)
    assert decided(svc, row) == [("confirmada", GIFT)]


def test_a_doubt_joins_only_with_the_owners_pick(svc, web):
    asked, answered = add(svc, "Loja Um"), add(svc, "Loja Dois")
    for row in (asked, answered):
        item = {"id": row["id"], "version": row["versao"]}
        svc.finance_review.doubt(item, "Qual?", [FAIR, OUT], who=AI)
    form = shown(web)
    form.pick(answered["id"], OUT)
    form.send(web)
    assert decided(svc, asked, answered) == [("duvida", ""), ("confirmada", OUT)]


def test_a_flagged_row_is_only_decided_by_its_own_button(svc, web):
    flagged = add(svc, "Loja Alerta", AI, FAIR, alerta="possivel_duplicata")
    other = add(svc, "Loja Dois")
    form = shown(web)
    assert f"item.{flagged['id']}" not in [name for name, _ in form.fields]
    form.pick(flagged["id"], OUT)
    form.pick(other["id"], GIFT)
    form.send(web)
    assert decided(svc, flagged, other) == [("sugerida", FAIR), ("confirmada", GIFT)]
    form = shown(web)
    form.pick(flagged["id"], OUT)
    form.send(web, ("so", flagged["id"]))
    assert decided(svc, flagged) == [("confirmada", OUT)]
    assert not now(svc, flagged).get("alerta")


def test_a_crafted_batch_cannot_take_a_flagged_row(svc, web):
    flagged = add(svc, "Loja Alerta", alerta="possivel_duplicata")
    known = screen(web)
    out = tap(web, picked(known, (flagged["id"], OUT)), known).json()
    assert flagged["id"] in out["recusados"]


def test_an_option_button_decides_that_row(svc, web):
    row = add(svc)
    item = {"id": row["id"], "version": row["versao"]}
    svc.finance_review.doubt(item, "Qual?", [FAIR, OUT], who=AI)
    form = shown(web)
    option = next(b for b in form.buttons if b[0] == "opcao" and b[1].startswith(OUT))
    form.send(web, option)
    assert decided(svc, row) == [("confirmada", OUT)]


def test_own_button_confirms_that_row_only(svc, web):
    one, two = add(svc, "Loja Um"), add(svc, "Loja Dois")
    suggested = add(svc, "Loja Sugerida", AI, FAIR)
    form = shown(web)
    form.pick(one["id"], OUT)
    form.pick(two["id"], GIFT)
    form.send(web, ("so", one["id"]))
    assert decided(svc, one, two, suggested) == [
        ("confirmada", OUT),
        ("pendente", ""),
        ("sugerida", FAIR),
    ]


def test_own_button_without_a_category_does_not_approve_the_suggestion(svc, web):
    row = add(svc, who=AI, category=FAIR)
    assert shown(web).send(web, ("so", row["id"])).status_code == 422
    assert decided(svc, row) == [("sugerida", FAIR)]


def test_without_script_an_error_keeps_what_was_picked_and_unchecked(svc, web):
    changed, waiting = add(svc, "Loja Muda"), add(svc, "Loja Espera")
    off = add(svc, "Loja Sugerida", AI, FAIR)
    form = shown(web)
    form.uncheck(off["id"])
    form.pick(changed["id"], OUT)
    form.pick(waiting["id"], GIFT)
    cells(svc, changed, valor="-99.00")
    page = form.send(web, ("so", changed["id"]))
    assert page.status_code == 409
    again = Form(page.text)
    assert [f"categoria.{waiting['id']}", GIFT] in again.fields
    names = [name for name, _ in again.fields]
    assert f"item.{off['id']}" not in names
    assert f"item.{changed['id']}" not in names, "it changed, so it isn't left selected"


def test_one_write_and_one_refresh_per_request(svc, web, monkeypatch):
    rows = [add(svc, f"Loja {name}") for name in ("Um", "Dois", "Tres")]
    written, refreshed = [], []
    edit, refresh = svc.finance.edit_csv, svc.finance_review.refresh_suggestions

    def counted_edit(*args, **kw):
        written.append(kw["action"])
        return edit(*args, **kw)

    def counted_refresh():
        refreshed.append(1)
        return refresh()

    monkeypatch.setattr(svc.finance, "edit_csv", counted_edit)
    monkeypatch.setattr(svc.finance_review, "refresh_suggestions", counted_refresh)
    form = shown(web)
    for row, category in zip(rows, (FAIR, OUT, GIFT), strict=True):
        form.pick(row["id"], category)
    form.send(web)
    assert written == ["finance_confirm"] and refreshed == [1]


def test_two_hundred_rows_at_once(svc, web):
    for n in range(200):
        add(svc, "Barraca Cheia", AI, FAIR if n % 2 else OUT)
    known = {r["id"]: r for r in svc.finance_review.open_rows()}
    data = {f"item.{i}": f"{i}|{r['versao']}|{r['categoria']}" for i, r in known.items()}
    out = web.post(URL, data=data, headers=JSON).json()
    assert len(out["feitos"]) == 200 and not out["recusados"]


# ---- in place


def test_confirming_answers_without_a_redirect(svc, web):
    row = add(svc)
    known = screen(web)
    response = tap(web, picked(known, (row["id"], OUT)), known)
    out = response.json()
    assert response.status_code == 200 and out["feitos"] == [row["id"]]
    assert "Confirmado" in out["html"] and "Desfazer" in out["html"] and "Fora" in out["html"]
    assert out["contagens"] == {"recentes": 0, "historico": 0}


def test_two_rows_of_one_merchant_in_succession(svc, web):
    first, second, third = add(svc), add(svc), add(svc)
    known = screen(web)
    out = tap(web, picked(known, (first["id"], OUT)), known).json()
    assert out["feitos"] == [first["id"]]
    new = {**known, **rows_shown(out["html"])}
    assert new[second["id"]] != known[second["id"]], "the rule changed it, and the screen learns"
    out = tap(web, picked(new, (second["id"], GIFT)), new).json()
    assert out["feitos"] == [second["id"]] and not out["recusados"]
    assert decided(svc, first, second) == [("confirmada", OUT), ("confirmada", GIFT)]
    assert now(svc, third)["estado"] != "confirmada"


def test_a_new_suggestion_arrives_unchecked(svc, web):
    first, second = add(svc), add(svc)
    known = screen(web)
    html = tap(web, picked(known, (first["id"], OUT)), known).json()["html"]
    row = re.search(rf'<li[^>]*data-key="{second["id"]}".*?</li>', html, re.S).group(0)
    box = re.search(r'<input type="checkbox"[^>]*>', row).group(0)
    assert " checked" not in box
    assert "Sugerida" in row and "Fora" in row


def test_a_row_changed_by_someone_else_is_refused_and_not_overwritten(svc, web):
    row, fine = add(svc, "Loja Um"), add(svc, "Loja Dois")
    known = screen(web)
    proposed = {"id": row["id"], "version": row["versao"], "category": GIFT}
    svc.finance_review.propose([proposed], who=AI)
    out = tap(web, picked(known, (row["id"], OUT), (fine["id"], FAIR)), known).json()
    assert list(out["recusados"]) == [row["id"]] and out["feitos"] == [fine["id"]]
    assert decided(svc, row, fine) == [("sugerida", GIFT), ("confirmada", FAIR)]
    assert f'data-key="{row["id"]}"' in out["html"]


@pytest.mark.parametrize("change", [{"valor": "-99.00"}, {"nota": "outra aba"}])
def test_changed_facts_are_not_taken_as_the_rules_change(svc, web, change):
    basis, other = add(svc), add(svc)
    known = screen(web)
    cells(svc, other, **change)
    html = tap(web, picked(known, (basis["id"], OUT)), known).json()["html"]
    assert other["id"] not in rows_shown(html)
    late = tap(web, picked(known, (other["id"], OUT)), known).json()
    assert other["id"] in late["recusados"]


def test_an_ais_change_is_not_taken_as_the_rules_change(svc, web):
    basis, other = add(svc), add(svc)
    known = screen(web)
    proposed = {"id": other["id"], "version": other["versao"], "category": GIFT}
    svc.finance_review.propose([proposed], who=AI)
    html = tap(web, picked(known, (basis["id"], OUT)), known).json()["html"]
    assert other["id"] not in rows_shown(html)


def test_a_retry_after_a_lost_answer_changes_nothing_and_says_so(svc, web):
    row = add(svc)
    known = screen(web)
    data = picked(known, (row["id"], OUT))
    tap(web, data, known)
    before = now(svc, row)
    again = tap(web, data, known).json()
    assert again["feitos"] == [row["id"]] and not again["recusados"]
    assert now(svc, row) == before


def test_a_retry_does_not_claim_what_someone_decided_otherwise(svc, web):
    row = add(svc)
    known = screen(web)
    svc.finance.update_transaction(row["id"], who=USER, category=GIFT)
    out = tap(web, picked(known, (row["id"], OUT)), known).json()
    assert out["recusados"] and decided(svc, row) == [("confirmada", GIFT)]
    assert "Presentes" in out["html"], "the screen shows what is saved"


def test_a_suggestion_that_changed_is_never_approved(svc, web):
    row = add(svc, who=AI, category=FAIR)
    known = screen(web)
    proposed = {"id": row["id"], "version": row["versao"], "category": OUT}
    svc.finance_review.propose([proposed], who=AI)
    data = {f"item.{row['id']}": value(known, row["id"], FAIR)}
    assert tap(web, data, known).json()["recusados"]
    assert decided(svc, row) == [("sugerida", OUT)]


def test_undo_in_place_and_again_after_a_lost_answer(svc, web):
    row = add(svc)
    known = screen(web)
    html = tap(web, picked(known, (row["id"], OUT)), known).json()["html"]
    known = {**known, **rows_shown(html)}
    data = {"desfazer": value(known, row["id"], OUT)}
    out = tap(web, data, known).json()
    assert out["feitos"] == [row["id"]] and out["contagens"]["recentes"] == 1
    assert decided(svc, row) == [("sugerida", OUT)]
    before = now(svc, row)
    assert tap(web, data, known).json()["feitos"] == [row["id"]]
    assert now(svc, row) == before


def test_undo_never_takes_back_a_newer_decision(svc, web):
    row = svc.finance.update_transaction(add(svc)["id"], who=USER, category=OUT)
    svc.finance.update_transaction(row["id"], who=USER, category=GIFT)
    data = {"desfazer": f"{row['id']}|{row['versao']}|{OUT}"}
    assert web.post(URL, data=data, headers=JSON).json()["recusados"]
    assert decided(svc, row) == [("confirmada", GIFT)]


def test_checking_a_warning_in_place_and_again(svc, web):
    row = add(svc, category=FAIR)
    flagged = cells(svc, row, alerta="valor_alterado")
    key = f"c:{row['id']}"
    known = screen(web)
    assert key in known
    data = {"conferir": f"{row['id']}|{flagged['versao']}|{FAIR}"}
    for _ in range(2):
        out = tap(web, data, known).json()
        assert out["feitos"] == [row["id"]] and "Conferido" in out["html"]
    assert not now(svc, row).get("alerta")


def test_installments_are_confirmed_and_shown_as_one(svc, web):
    rows = [
        add(svc, "Loja Parcelada", AI, FAIR, parcela=str(k), parcelas="3", competencia=f"2027-0{k}")
        for k in (3, 4, 5)
    ]
    known = screen(web)
    [key] = known
    out = tap(web, {f"item.{key}": value(known, key, FAIR)}, known).json()
    assert sorted(out["feitos"]) == sorted(r["id"] for r in rows)
    assert len(rows_shown(out["html"])[key].split()) == 3


def test_an_expired_session_says_so_and_writes_nothing(svc, web):
    row = add(svc)
    known = screen(web)
    web.cookies.clear()
    assert tap(web, picked(known, (row["id"], OUT)), known).status_code == 401
    assert decided(svc, row) == [("pendente", "")]


def test_a_failed_write_is_told_per_row(svc, web, monkeypatch):
    from assistant.storage.base import StorageError

    row = add(svc)
    known = screen(web)

    def broken(*args, **kw):
        raise StorageError("OneDrive fora do ar")

    monkeypatch.setattr(svc.finance, "edit_csv", broken)
    out = tap(web, picked(known, (row["id"], OUT)), known).json()
    assert out["recusados"] == {row["id"]: "OneDrive fora do ar"}


def test_a_request_of_another_site_is_refused(svc, web):
    row = add(svc)
    known = screen(web)
    headers = {**JSON, "Origin": "https://outro.test"}
    response = web.post(URL, data=picked(known, (row["id"], OUT)), headers=headers)
    assert response.status_code == 403 and decided(svc, row) == [("pendente", "")]


def test_bank_text_in_the_answer_is_escaped(svc, web):
    row = add(svc, "<img src=x onerror=alert(1)>")
    known = screen(web)
    out = tap(web, picked(known, (row["id"], OUT)), known).json()
    assert "<img src=x" not in out["html"]


# ---- Ver mais


def names(count: int) -> list[str]:
    letters = "abcdefghijklmnopqrst"
    return [f"Loja {letters[n // 20]}x{letters[n % 20]}" for n in range(count)]


def following(html: str) -> str | None:
    link = re.search(r'href="([^"]+)">Ver mais<', html)
    return link.group(1).replace("&amp;", "&") if link else None


def test_ver_mais_neither_skips_nor_repeats_after_rows_left(svc, web):
    rows = [add(svc, name, AI, FAIR) for name in names(130)]
    rows += [add(svc, f"Outra {name}", AI, OUT) for name in names(130)]
    first = web.get(URL).text
    seen = list(rows_shown(first))
    for key in seen[:40]:
        row = now(svc, {"id": key})
        item = {"id": key, "version": row["versao"], "category": row["categoria"]}
        svc.finance_review.approve([item], who=USER)
    url = following(first)
    while url:
        page = web.get(url).text
        more = list(rows_shown(page))
        assert more and not set(more) & set(seen)
        seen += more
        url = following(page)
    assert sorted(seen) == sorted(r["id"] for r in rows)


def test_ver_mais_does_not_skip_a_row_that_moved_up(svc, web):
    for name in names(100):
        add(svc, name)
    last = add(svc, "Zelador Inventado")
    first = web.get(URL).text
    assert last["id"] not in rows_shown(first)
    proposed = {"id": last["id"], "version": last["versao"], "category": FAIR}
    svc.finance_review.propose([proposed], who=AI)  # now it sorts before everything shown
    assert list(rows_shown(web.get(following(first)).text)) == [last["id"]]


def test_the_place_in_the_queue_survives_a_restart(settings, svc, web):
    for name in names(101):
        add(svc, name)
    url = following(web.get(URL).text)
    again = Services(settings, {"ASSISTANT_CONFIG__FINANCAS__ATIVO": "true"})
    with TestClient(create_app(settings, background_jobs=False, services=again)) as client:
        client.post("/login/dev")
        assert len(rows_shown(client.get(url).text)) == 1


def test_an_unknown_place_starts_over_and_says_so(svc, web):
    row = add(svc)
    html = web.get(f"{URL}?depois=0000000000000000").text
    assert row["id"] in rows_shown(html) and "do início" in html
