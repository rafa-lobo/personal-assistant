"""Hoje: compact check-ins, tasks, and the finance and habit previews. Invented data."""

from __future__ import annotations

import datetime as dt
import re

import pytest

from assistant.mcp_server.tools import VaultTools

from .test_finance_description import from_bank

TODAY = dt.date(2026, 12, 20)
PREVIEW = "/financas/resumo"


@pytest.fixture
def svc(logged_client):
    services = logged_client.app.state.services
    services.finance.today = lambda: TODAY
    services.checkins.today = lambda: TODAY
    services.tasks.now = lambda: dt.datetime.combine(TODAY, dt.time(9))
    return services


def edit_config(svc, vault_dir, old: str, new: str) -> None:
    path = vault_dir / "_sistema/config.yaml"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))
    svc.sync_once()


def test_the_order_is_checkins_tasks_finance_habits(logged_client, svc):
    html = logged_client.get("/").text
    places = [html.index(f'id="hoje-{name}"') for name in ("checkins", "tarefas", "financas")]
    places.append(html.index('id="hoje-habitos"'))
    assert places == sorted(places)


def test_checkins_are_compact_rows_with_their_state(logged_client, svc):
    answers = {"modo": "trabalho", "sono": 5, "agua": "sim"}
    body = {"date": TODAY.isoformat(), "kind": "matinal", "answers": answers}
    assert logged_client.post("/api/checkin", json=body).status_code == 200
    html = logged_client.get("/").text
    rows = html[html.index('id="hoje-checkins"') : html.index('id="hoje-tarefas"')]
    assert rows.count('class="line-row"') == 4
    assert rows.count("feito") == 1 and rows.count("pendente") == 3
    assert '#check"' in rows and "ontem" in rows


def test_hoje_uses_sprite_icons_instead_of_emoji(logged_client, svc):
    svc.tasks.update("rg7pl4nt", {"quando": svc.tasks.now().date()}, actor="t")
    one_off = svc.tasks.create("Revisar tarefa", actor="t").task_id
    html = logged_client.get("/?salvo=matinal").text
    for emoji in ("⚠", "✨", "⏳", "🔁", "✓"):
        assert emoji not in html
    for name in ("triangle-alert", "check", "clock", "repeat", "plus"):
        assert f'#{name}"' in html
    token = svc.tasks.details(one_off)["token"]
    done = logged_client.post(
        f"/t/{one_off}/acao",
        data={"action": "complete", "ocorrencia": token},
        headers={"X-Task-Request": "1"},
    ).json()
    assert done["message"] == "Concluída"
    html = logged_client.get("/").text
    assert "Concluídas" in html and '#check"' in html and "✓" not in html


@pytest.mark.parametrize("url", ["/", "/tarefas"])
def test_the_new_task_button_does_not_float(logged_client, url):
    html = logged_client.get(url).text
    assert 'class="fab"' not in html
    link = re.search(r'<a [^>]*href="/tarefas/nova"[^>]*>', html).group(0)
    assert "add-btn" in link and 'aria-label="Nova tarefa"' in link


def test_hoje_itself_has_no_amount_or_description(logged_client, svc):
    from_bank(svc, descricao="Segredo Inventado")
    r = logged_client.get("/")
    assert f'hx-get="{PREVIEW}"' in r.text
    for private in ("Segredo Inventado", "Mercado Fictício", "230,45", "1.500,00"):
        assert private not in r.text
    # The loaded preview lives in this page: the browser must not keep it after logout.
    assert r.headers["cache-control"] == "no-store"


def test_hoje_without_finance_has_no_preview(logged_client, svc, vault_dir):
    edit_config(svc, vault_dir, "ativo: true", "ativo: false")
    html = logged_client.get("/").text
    assert PREVIEW not in html and 'id="hoje-habitos"' in html
    r = logged_client.get(PREVIEW)
    assert r.status_code == 404 and r.headers["cache-control"] == "no-store"


def test_preview_has_the_month_and_what_waits(logged_client, svc):
    r = logged_client.get(PREVIEW)
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert "<html" not in r.text  # a fragment
    assert "Despesas em dezembro" in r.text
    cents = svc.finance.totals("2026-12")["cents"]
    assert cents["sem_categoria_saidas"] == -6200
    assert "−62,00" in r.text and "sem categoria" in r.text
    assert re.findall(r'<li id="l-(\w+)"', r.text) == ["exemplo00004", "exemplo00003"]
    assert "Revisar 2 lançamentos" in r.text and 'href="/financas/revisar"' in r.text


def test_preview_has_three_rows_and_one_per_purchase(logged_client, svc):
    path = svc.finance.ledger_path(dt.date(2026, 12, 1))

    def change(ledger):
        base = dict(ledger.get("exemplo00003"))
        for k in range(1, 4):
            part = {"data": "2026-12-15", "valor": "-100.00", "parcela": str(k), "parcelas": "3"}
            ledger.add({**base, **part, "id": f"parcela{k:05d}", "descricao": "Sofa Inventado"})
        for k in range(16, 19):
            extra = {"id": f"pendente{k:05d}", "data": f"2026-12-{k}", "categoria": ""}
            ledger.add({**base, **extra, "estado": "pendente", "descricao": f"Loja {k}"})

    svc.finance.edit_csv(path, change, who="usuario", action="test")
    html = logged_client.get(PREVIEW).text
    assert re.findall(r'<li id="l-(\w+)"', html) == [
        "pendente00018",
        "pendente00017",
        "pendente00016",
    ]
    assert f"Revisar {svc.finance_review.to_review()} lançamentos" in html


def test_preview_shows_installments_as_one_purchase(logged_client, svc):
    path = svc.finance.ledger_path(dt.date(2026, 12, 1))

    def change(ledger):
        base = dict(ledger.get("exemplo00003"))
        for k in range(1, 4):
            part = {"data": "2026-12-15", "valor": "-100.00", "parcela": str(k), "parcelas": "3"}
            ledger.add({**base, **part, "id": f"parcela{k:05d}", "descricao": "Sofa Inventado"})

    svc.finance.edit_csv(path, change, who="usuario", action="test")
    html = logged_client.get(PREVIEW).text
    assert html.count("Sofa Inventado") == 1
    assert "3x 100,00" in html and "−300,00" in html


def test_preview_shows_the_latest_when_nothing_waits(logged_client, svc):
    f = svc.finance
    for row_id in ("exemplo00003", "exemplo00004"):
        f.update_transaction(row_id, who="usuario", category="comida.supermercado")
    new = {"who": "usuario", "account": "banco-exemplo", "amount": "-9"}
    new["category"] = "comida.fora"
    f.create_transaction(**new, date="2026-12-19", description="Lanche Inventado")
    f.create_transaction(**new, date="2026-12-28", description="Futuro Inventado")
    html = logged_client.get(PREVIEW).text
    assert re.findall(r'class="txn-title">([^<]+)', html) == [
        "Lanche Inventado",
        "Loja Inventada",
        "Mercado Fictício",
    ]
    assert "Nada novo para revisar" in html


def test_preview_never_says_nothing_while_a_warning_waits(logged_client, svc):
    f = svc.finance
    for row_id in ("exemplo00003", "exemplo00004"):
        f.update_transaction(row_id, who="usuario", category="comida.supermercado")
    from_bank(svc, "exemplo00002", alerta="valor_alterado")
    html = logged_client.get(PREVIEW).text
    assert "Conferir 1 alerta" in html and "Nada novo" not in html


def test_preview_says_when_the_month_has_nothing(logged_client, svc):
    svc.finance.today = lambda: dt.date(2027, 2, 10)
    html = logged_client.get(PREVIEW).text
    assert "Despesas em fevereiro" in html and "nenhum lançamento no mês" in html
    assert "revisado" not in html


def test_preview_escapes_bank_text(logged_client, svc):
    from_bank(svc, descricao_editada='"><img src=x onerror=alert(1)>')
    assert "<img" not in logged_client.get(PREVIEW).text


def test_preview_without_a_session_is_an_empty_401(client):
    r = client.get(PREVIEW, follow_redirects=False)
    # A redirect would put the login page inside Hoje.
    assert r.status_code == 401 and not r.text
    assert r.headers["cache-control"] == "no-store"


def test_habits_show_seven_days_and_the_streak(logged_client, svc):
    html = logged_client.get("/").text
    block = html[html.index('id="hoje-habitos"') :]
    block = block[: block.index("</section>")]
    assert block.count('class="habit-row"') == 4
    assert block.count('<i class="cell ') == 28
    assert 'href="/habitos"' in block and "Exercício" in block
    assert re.search(r"sem sequência|dia seguido|dias seguidos", block)


def test_habits_show_at_most_five(logged_client, svc, vault_dir):
    extra = "".join(f"  - campo: extra{i}\n" for i in range(3))
    edit_config(svc, vault_dir, "escalas:", f"{extra}escalas:")
    html = logged_client.get("/").text
    assert html.count('class="habit-row"') == 5


def test_hoje_still_links_to_habits_when_none_is_configured(logged_client, svc, vault_dir):
    edit_config(svc, vault_dir, "\nhabitos:", "\nhabitos: []\noutros:")
    html = logged_client.get("/").text
    assert 'class="habit-row"' not in html
    block = html.partition('id="hoje-habitos"')[2].partition("</section>")[0]
    assert '<a href="/habitos">Ver tudo</a>' in block, "finance took the Hábitos tab"


def test_mcp_habits_summary_has_the_same_seven_days(logged_client, svc):
    body = {"date": "2026-12-19", "kind": "noturno", "answers": {"leitura": "sim"}}
    logged_client.post("/api/checkin", json=body)
    tools = VaultTools(svc)
    habit = tools.habits_summary(weeks=1)["habits"][0]
    days = habit["last_7_days"]
    assert [d["date"] for d in days] == [f"2026-12-{n}" for n in range(14, 21)]
    assert {d["state"] for d in days} <= {"feito", "nao_feito", "sem_dado"}
