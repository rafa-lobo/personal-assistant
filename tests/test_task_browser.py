"""The task screens under human clicks and keys, in a real browser. Invented data.

Skipped without Playwright and a Chromium. To run them:

    uv run --with playwright pytest tests/test_task_browser.py
"""

from __future__ import annotations

import shutil
import socket
import threading
import time

import pytest
import uvicorn

from assistant.app import create_app
from assistant.mcp_server.tools import VaultTools
from assistant.tasks.planning import CATEGORIES

sync_api = pytest.importorskip("playwright.sync_api")


@pytest.fixture
def screen(settings, clock):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    settings.base_url = f"http://127.0.0.1:{sock.getsockname()[1]}"
    app = create_app(settings, background_jobs=False)
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    clock.install(app.state.services)
    tasks = app.state.tasks
    today = tasks.now().date()
    ids = [tasks.create(f"Tarefa {n}", actor="t", planned_days=[today]).task_id for n in range(4)]
    try:
        with sync_api.sync_playwright() as playwright:
            found = shutil.which("chromium") or shutil.which("google-chrome")
            try:
                browser = playwright.chromium.launch(executable_path=found, args=["--no-sandbox"])
            except sync_api.Error:
                pytest.skip("needs a Chromium")
            context = browser.new_context(
                viewport={"width": 1280, "height": 860},
                service_workers="block",
                timezone_id="America/Sao_Paulo",
            )
            context.clock.set_fixed_time("2027-01-05T11:00:00Z")
            page = context.new_page()
            page.set_default_timeout(8000)
            page.goto(f"{settings.base_url}/login")
            page.click("text=Entrar (modo desenvolvimento)")
            page.goto(f"{settings.base_url}/tarefas")
            page.wait_for_load_state("networkidle")
            yield page, tasks, ids, app.state.services
            browser.close()
    finally:
        server.should_exit = True
        thread.join(10)


def twice(page, target, gap: int) -> None:
    box = target.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.click(x, y)
    page.wait_for_timeout(gap)
    page.mouse.click(x, y)
    page.wait_for_timeout(700)


def finished(tasks, ids) -> list[str]:
    return [i for i in ids if tasks.resolve(i)["status"] == "feita"]


def open_task(page, task_id: str):
    page.click(f'[data-row="{task_id}"] .task-main')
    page.wait_for_selector("dialog[open] [data-panel]")
    return page.locator("dialog[open]")


@pytest.mark.parametrize("gap", [80, 200, 400])
def test_a_double_click_finishes_one_task(screen, gap):
    page, tasks, ids, _ = screen
    twice(page, page.locator(f'[data-row="{ids[0]}"] .circle'), gap)
    assert finished(tasks, ids) == [ids[0]]


def test_a_double_enter_finishes_one_task(screen):
    page, tasks, ids, _ = screen
    page.focus(f'[data-row="{ids[0]}"] .circle')
    page.keyboard.press("Enter")
    page.wait_for_timeout(200)
    page.keyboard.press("Enter")
    page.wait_for_timeout(700)
    assert finished(tasks, ids) == [ids[0]]


def test_finishing_one_after_another_still_works(screen):
    page, tasks, ids, _ = screen
    for task_id in ids[:3]:
        page.click(f'[data-row="{task_id}"] .circle')
        page.wait_for_timeout(750)
    assert finished(tasks, ids) == ids[:3]


def test_a_double_click_on_a_title_keeps_the_panel_open(screen):
    page, _, ids, _ = screen
    box = page.locator(f'[data-row="{ids[0]}"] .task-main').bounding_box()
    for _ in range(2):
        page.mouse.click(box["x"] + 30, box["y"] + box["height"] / 2)
        page.wait_for_timeout(150)
    page.wait_for_timeout(500)
    assert page.locator("dialog[open]").count() == 1


def test_a_double_click_on_concluir_opens_nothing_behind(screen):
    page, tasks, ids, _ = screen
    twice(page, open_task(page, ids[0]).get_by_role("button", name="Concluir tarefa"), 150)
    assert finished(tasks, ids) == [ids[0]] and page.locator("dialog[open]").count() == 0


def test_selecting_text_past_the_panel_keeps_it_open(screen):
    page, _, ids, _ = screen
    box = open_task(page, ids[0]).locator("[name=titulo]").bounding_box()
    page.mouse.move(box["x"] + box["width"] - 8, box["y"] + 18)
    page.mouse.down()
    page.mouse.move(300, box["y"] + 18, steps=8)
    page.mouse.up()
    page.wait_for_timeout(400)
    assert page.locator("dialog[open]").count() == 1


def write_reason(panel, text: str):
    """A field that waits for its button. The title, the notes and the checklist save alone."""
    panel.locator('details[data-key="cancelar"] > summary').click()
    box = panel.locator('details[data-key="cancelar"] [name=motivo]')
    box.fill(text)
    return box


def test_escape_never_drops_unsaved_text(screen):
    page, _, ids, _ = screen
    box = write_reason(open_task(page, ids[0]), "Ainda não salvo")
    page.on("dialog", lambda question: question.dismiss())
    for _ in range(5):
        page.keyboard.press("Escape")
        page.wait_for_timeout(250)
    assert page.locator("dialog[open]").count() == 1 and box.input_value() == "Ainda não salvo"


def test_finishing_with_unsaved_text_still_offers_undo(screen):
    page, tasks, ids, _ = screen
    panel = open_task(page, ids[0])
    write_reason(panel, "Ainda não salvo")
    panel.get_by_role("button", name="Concluir tarefa").click()
    panel.locator("[data-said] button", has_text="Desfazer").click()
    page.wait_for_timeout(700)
    assert finished(tasks, ids) == []


@pytest.mark.parametrize("leave", ["Tab", "Enter", "Escape", "fechar", "voltar", "categoria"])
def test_the_title_saves_itself(screen, leave):
    page, tasks, ids, _ = screen
    panel = open_task(page, ids[0])
    assert panel.get_by_role("button", name="Salvar", exact=True).count() == 0
    panel.locator("[name=titulo]").fill("Título novo")
    if leave == "fechar":
        panel.locator("[data-sheet-close]").click()
    elif leave == "voltar":
        page.go_back()
    elif leave == "categoria":
        panel.locator("button[value=importante]").click()
    else:
        page.keyboard.press(leave)
    page.wait_for_timeout(700)
    row = tasks.resolve(ids[0])
    assert row["title"] == "Título novo"
    assert leave != "categoria" or row["category"] == "importante"
    if leave in ("Escape", "fechar", "voltar"):
        assert page.locator("dialog[open]").count() == 0


@pytest.mark.parametrize("width", [390, 1280])
@pytest.mark.parametrize("theme", ["claro", "escuro"])
def test_planning_in_both_themes_and_layouts(screen, width, theme, tmp_path):
    page, tasks, ids, services = screen
    today = "2027-01-05"
    tomorrow = "2027-01-06"
    deadline = "2027-01-08"
    base = page.url.removesuffix("/tarefas")
    page.set_viewport_size({"width": width, "height": 860})
    page.request.post(f"{base}/configuracoes/tema", form={"tema": theme})
    page.reload()
    assert page.locator("html").get_attribute("data-theme") == (
        "light" if theme == "claro" else "dark"
    )
    title = page.get_by_role("textbox", name="Título da nova tarefa")
    title.fill("Estudar a seção 3 do curso")
    title.press("Enter")
    page.wait_for_selector(".task-title:text-is('Estudar a seção 3 do curso')")
    ref = (
        page.locator(".task-row")
        .filter(has_text="Estudar a seção 3 do curso")
        .get_attribute("data-row")
    )
    row = page.locator(f'[data-row="{ref}"]')
    tasks.update(ref, {"prazo": deadline}, actor="t")
    tasks.plan(ref, [tomorrow], actor="t")
    for task_id, category in zip(
        [ref, *ids, tasks.create("Rever notas", actor="t").task_id], CATEGORIES, strict=True
    ):
        tasks.update(task_id, {"categoria": category}, actor="t")
    page.reload()
    colors = []
    for category, label in CATEGORIES.items():
        button = page.get_by_role("button", name=f"({label})", exact=False).first
        assert button.locator(f".cat-{category}").is_visible()
        colors.append(button.locator(".cat").evaluate("el => getComputedStyle(el).color"))
    assert len(set(colors)) == len(CATEGORIES)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert "em 3 dias" in row.inner_text()
    page.screenshot(path=tmp_path / f"hoje-{width}-{theme}.png")
    details = open_task(page, ref)
    assert details.get_by_text("Prioritário", exact=True).first.is_visible()
    page.keyboard.press("Escape")
    page.goto(f"{base}/tarefas/prazos")
    assert row.count() == 1 and "Amanhã" in row.inner_text()
    page.screenshot(path=tmp_path / f"prazos-{width}-{theme}.png")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")

    tools = VaultTools(services)
    before = tools.get_task(ref)
    assert [p["day"] for p in before["planned"]] == [today, tomorrow]
    assert before["deadline"] == deadline and before["due_at"] is None
    panel = open_task(page, ref)
    plan_id = before["planned"][0]["id"]
    move = panel.locator(f'details[data-key="move-{plan_id}"]')
    move.locator("summary").click()
    move.locator(f'button[value="{tomorrow}"]').click()
    page.wait_for_selector(f'details[data-key="move-{plan_id}"]', state="detached")
    assert tools.get_task(ref)["planned"] == before["planned"][1:]


@pytest.mark.parametrize(("width", "theme"), [(390, "escuro"), (1280, "claro")])
def test_options_open_after_capturing_a_future_task(screen, width, theme):
    page, tasks, _, _ = screen
    base = page.url.removesuffix("/tarefas")
    page.set_viewport_size({"width": width, "height": 860})
    page.request.post(f"{base}/configuracoes/tema", form={"tema": theme})
    page.goto(f"{base}/tarefas/nova?dia=2027-01-08")
    title = page.get_by_role("textbox", name="Título da nova tarefa")
    title.fill("Marcar para sexta")
    title.press("Enter")
    page.get_by_role("button", name="Opções").click()
    ref = tasks.resolve("0. Inbox/Tarefas/Marcar para sexta.md")["id"]
    page.wait_for_selector(f'dialog[open] [data-panel="{ref}"]')
    assert tasks.details(ref)["task"]["plans"][0]["day"] == "2027-01-08"
    assert page.locator(f'[data-row="{ref}"]').count() == 0


# ---- notes, checklist and the end of a day --------------------------------------------


@pytest.mark.parametrize("leave", ["esperar", "Escape", "fechar", "voltar", "categoria", "Tab"])
def test_the_notes_save_themselves(screen, leave):
    page, tasks, ids, _ = screen
    panel = open_task(page, ids[0])
    assert panel.get_by_role("button", name="Salvar notas").count() == 0
    panel.locator("[name=descricao]").click()
    page.keyboard.type("Primeira linha")
    page.keyboard.press("Enter")
    page.keyboard.type("Segunda")
    if leave == "esperar":
        page.wait_for_timeout(1500)
        assert panel.locator("[data-notes-state]").inner_text() == "Salvo"
    elif leave == "fechar":
        panel.locator("[data-sheet-close]").click()
    elif leave == "voltar":
        page.go_back()
    elif leave == "categoria":
        panel.locator("button[value=importante]").click()
    else:
        page.keyboard.press(leave)
    page.wait_for_timeout(800)
    assert tasks.details(ids[0])["description"] == "Primeira linha\nSegunda"
    assert (page.locator("dialog[open]").count() == 0) == (leave in ("Escape", "fechar", "voltar"))


def test_typing_goes_on_while_the_notes_are_saved(screen):
    page, tasks, ids, _ = screen
    panel = open_task(page, ids[0])
    panel.locator("[name=descricao]").click()
    for part in ("um ", "dois ", "três"):
        page.keyboard.type(part)
        page.wait_for_timeout(1400)
    assert panel.locator("[name=descricao]").input_value() == "um dois três"
    assert tasks.details(ids[0])["description"] == "um dois três"
    assert sum("notas" in line for line in tasks.details(ids[0])["history"]) == 1


def test_notes_that_could_not_be_saved_stay_on_screen(screen):
    page, tasks, ids, _ = screen
    panel = open_task(page, ids[0])
    page.context.set_offline(True)
    panel.locator("[name=descricao]").fill("Sem rede")
    page.on("dialog", lambda question: question.dismiss())
    page.keyboard.press("Escape")
    page.wait_for_timeout(500)
    assert panel.locator("[name=descricao]").input_value() == "Sem rede"
    assert "não salvas" in panel.locator("[data-said]").inner_text()
    page.context.set_offline(False)
    page.wait_for_timeout(800)
    assert tasks.details(ids[0])["description"] == "Sem rede"


def test_the_checklist_by_hand(screen):
    page, tasks, ids, _ = screen
    panel = open_task(page, ids[0])
    panel.locator(".check-add input[name=texto]").click()
    for n in range(1, 9):  # one after the other, without waiting
        page.keyboard.type(f"Capítulo {n}")
        page.keyboard.press("Enter")
    page.wait_for_timeout(1500)

    def items():
        return [(i["text"], i["done"]) for i in tasks.details(ids[0])["subtasks"]]

    assert [text for text, _ in items()] == [f"Capítulo {n}" for n in range(1, 9)]
    for n in range(3):
        panel.locator(".check-btn").nth(n).click()
    page.wait_for_timeout(900)
    assert [done for _, done in items()] == [True] * 3 + [False] * 5
    assert "3/8" in panel.locator(".panel-title").inner_text()

    box = panel.locator("textarea[name=novo]").nth(3)
    box.fill("Capítulo quatro")
    panel.locator(".check-btn").nth(3).click()  # leaves the text and checks it at once
    page.wait_for_timeout(900)
    assert items()[3] == ("Capítulo quatro", True)

    panel.get_by_role("button", name="Excluir: Capítulo 2").click()
    page.wait_for_timeout(700)
    assert len(items()) == 7
    panel.locator("[data-said] button", has_text="Desfazer").click()
    page.wait_for_timeout(700)
    assert items()[1] == ("Capítulo 2", True)
    page.keyboard.press("Escape")
    page.wait_for_timeout(500)
    assert "4/8" in page.locator(f'[data-row="{ids[0]}"]').inner_text()
    assert tasks.resolve(ids[0])["status"] == "aberta"


def test_closing_saves_the_item_being_edited(screen):
    page, tasks, ids, _ = screen
    tasks.add_subtasks(ids[0], ["A"], actor="t")
    open_task(page, ids[0]).locator("textarea[name=novo]").fill("B")
    page.keyboard.press("Escape")
    page.wait_for_timeout(800)
    assert tasks.details(ids[0])["subtasks"][0]["text"] == "B"
    assert page.locator("dialog[open]").count() == 0


@pytest.mark.parametrize(("width", "theme"), [(390, "escuro"), (1280, "claro")])
def test_a_panel_keeps_manual_notes_and_refuses_a_stale_checklist(screen, width, theme):
    page, tasks, _, services = screen
    today = tasks.now().date()
    manual = "## Links\n[[Material]]\n<!-- comentário manual -->"
    task = tasks.create(
        "Curso",
        actor="t",
        planned_days=[today],
        description=f"Rascunho.\n\n{manual}",
        subtasks=["Revisar", "Revisar"],
    )
    base = page.url.removesuffix("/tarefas")
    page.set_viewport_size({"width": width, "height": 860})
    page.request.post(f"{base}/configuracoes/tema", form={"tema": theme})
    page.reload()
    panel = open_task(page, task.task_id)
    notes = panel.locator("[name=descricao]")
    assert notes.input_value() == "Rascunho."
    notes.fill("Nova nota.")
    notes.press("Tab")
    panel.locator("[data-notes-state]:text-is('Salvo')").wait_for()
    text, _ = services.vault.read_text(task.path)
    assert "Nova nota." in text and manual in text

    tasks.remove_subtask(task.task_id, "Revisar", number=1, actor="mcp")
    panel.locator(".check-btn").first.click()
    panel.locator(".check-btn").nth(1).wait_for(state="detached")
    assert panel.locator(".check-btn").get_attribute("aria-checked") == "false"
    assert not tasks.details(task.task_id)["subtasks"][0]["done"]


@pytest.mark.parametrize("gap", [80, 400])
def test_the_half_moon_ends_one_day_and_can_be_undone(screen, gap):
    page, tasks, ids, _ = screen
    page.click(f'[data-row="{ids[0]}"] .end-day')
    sheet = page.locator("dialog[open]")
    sheet.locator("[name=minutos]").fill("45")
    twice(page, sheet.get_by_role("button", name="Encerrar por hoje"), gap)
    assert [t["id"] for t in tasks.list("worked_today")] == [ids[0]]
    assert page.locator("dialog[open]").count() == 0
    assert page.locator(f'[data-group="trabalhadas"] [data-row="{ids[0]}"]').count() == 1
    page.locator("#task-toast button", has_text="Desfazer").click()
    page.wait_for_timeout(700)
    assert len(tasks.list("today")) == 4


@pytest.mark.parametrize(
    ("answer", "status"), [("resume", "aberta"), ("still_waiting", "aguardando")]
)
def test_the_bell_answers_in_one_more_tap(screen, answer, status):
    page, tasks, ids, _ = screen
    today = tasks.now().date().isoformat()
    tasks.mark_waiting(ids[0], waiting_for="Resposta", actor="t")
    tasks.update(ids[0], {"cobrar_em": today}, actor="t")
    page.reload()
    page.click(f'[data-group="verificar"] [data-row="{ids[0]}"] .follow-up')
    page.locator(f'dialog[open] form[data-key="{answer}"] .option').first.click()
    page.wait_for_timeout(800)
    assert page.locator("dialog[open]").count() == 0
    assert tasks.resolve(ids[0])["status"] == status
    group = "hoje" if answer == "resume" else "verificar"
    shown = page.locator(f'[data-group="{group}"] [data-row="{ids[0]}"]').count()
    assert shown == (1 if answer == "resume" else 0)


def test_what_was_worked_is_filled_in_after_undoing(screen):
    page, tasks, ids, _ = screen
    page.click(f'[data-row="{ids[0]}"] .end-day')
    page.fill("dialog[open] [name=horas]", "1")
    page.fill("dialog[open] [name=nota]", "Li")
    page.click("dialog[open] .end-day-go .primary")
    page.click(f'[data-row="{ids[0]}"] [title="Desfazer o encerramento"]')
    page.click(f'[data-group="hoje"] [data-row="{ids[0]}"] .end-day')
    assert page.input_value("dialog[open] [name=horas]") == "1"
    assert page.input_value("dialog[open] [name=nota]") == "Li"


@pytest.mark.parametrize("leave", ["Tab", "Enter", "Escape", "fechar", "voltar", "retomar"])
def test_the_reason_to_wait_saves_itself(screen, leave):
    page, tasks, ids, _ = screen
    tasks.mark_waiting(ids[0], waiting_for="Resposta", actor="t")
    page.goto(page.url.replace("/tarefas", "/tarefas/outras"))
    panel = open_task(page, ids[0])
    box = panel.locator(".waiting-box [name=por]")
    assert panel.locator(".waiting-box").get_by_role("button", name="Salvar").count() == 0
    short = box.bounding_box()["height"]
    text = "a imobiliária mandar a nova minuta do contrato, com os valores corrigidos " * 3
    box.fill(text)
    assert box.bounding_box()["height"] > short  # it grows with the text
    if leave == "fechar":
        panel.locator("[data-sheet-close]").click()
    elif leave == "voltar":
        page.go_back()
    elif leave == "retomar":
        panel.locator('details[data-key="retomar"] > summary').click()
        panel.locator('form[data-key="resume"] .option').first.click()
    else:
        page.keyboard.press(leave)
    page.wait_for_timeout(800)
    row = tasks.resolve(ids[0])
    if leave == "retomar":  # saved first, so the history has it
        assert row["status"] == "aberta"
        assert any(text.strip() in line for line in tasks.details(ids[0])["history"])
    else:
        assert row["waiting_for"] == text.strip()
    assert (page.locator("dialog[open]").count() == 0) == (leave in ("Escape", "fechar", "voltar"))


def test_the_reason_can_be_cleared(screen):
    page, tasks, ids, _ = screen
    tasks.mark_waiting(ids[0], waiting_for="Resposta", actor="t")
    page.goto(page.url.replace("/tarefas", "/tarefas/outras"))
    open_task(page, ids[0]).locator(".waiting-box [name=por]").fill("")
    page.keyboard.press("Escape")
    page.wait_for_timeout(800)
    assert tasks.resolve(ids[0])["waiting_for"] is None


# ---- Semana and Amanhã -------------------------------------------------------------------


def days_of(tasks, task_id: str) -> list[str]:
    rows = tasks.rows("t.id = ?", (task_id,))[0]["plans"]
    return sorted(p["day"][8:] for p in rows if p["status"] == "planejado")


def drag(page, card, target, key: str | None = None) -> None:
    """By hand: the browser only starts a drag once the mouse really moves."""
    card.hover()
    page.mouse.down()
    box = target.bounding_box()
    x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] - 12
    if key:
        page.keyboard.down(key)
    page.mouse.move(x - 20, y - 5, steps=8)
    page.mouse.move(x, y, steps=4)
    page.mouse.up()
    if key:
        page.keyboard.up(key)
    page.wait_for_timeout(900)


@pytest.fixture
def week(screen):
    page, tasks, ids, _ = screen
    page.goto(page.url + "/semana")
    page.wait_for_load_state("networkidle")
    return page, tasks, ids


@pytest.fixture
def grid(week):
    week[0].click("[title=Grade]")
    return week


def day_box(page, day: str):
    return page.locator(f'.week-day[data-day="{day}"]')


def card_in(page, group: str, task_id: str):
    return page.locator(f'[data-group="{group}"] [data-row="{task_id}"]')


@pytest.mark.parametrize("look", ["week", "grid"])
def test_dragging_moves_and_ctrl_copies(look, request):
    page, tasks, ids = request.getfixturevalue(look)
    drag(page, card_in(page, "2027-01-05", ids[0]), day_box(page, "2027-01-07"))
    assert days_of(tasks, ids[0]) == ["07"]
    assert card_in(page, "2027-01-07", ids[0]).count() == 1
    assert page.locator('.week-day[data-day="2027-01-05"] .week-count').inner_text() == "3"
    page.locator("#task-toast button", has_text="Desfazer").click()
    page.wait_for_timeout(700)
    assert days_of(tasks, ids[0]) == ["05"]

    monday = day_box(page, "2027-01-11")
    drag(page, card_in(page, "2027-01-05", ids[1]), monday, key="Control")
    assert days_of(tasks, ids[1]) == ["05", "11"]
    assert page.locator(f'[data-row="{ids[1]}"]').count() == 2


def test_dragging_from_and_to_what_has_no_day(week):
    page, tasks, ids = week
    drag(page, card_in(page, "2027-01-05", ids[0]), page.locator(".to-plan"))
    assert days_of(tasks, ids[0]) == [] and tasks.resolve(ids[0])["status"] == "aberta"
    drag(page, card_in(page, "sem-dia", ids[0]), day_box(page, "2027-01-09"))
    assert days_of(tasks, ids[0]) == ["09"]


def test_dragging_a_late_task_replans_it(week):
    page, tasks, ids = week
    original = tasks.details(ids[0])["task"]["plans"][0]
    tasks.move_plan(ids[0], original["id"], "2027-01-06", actor="t")
    tasks.plan(ids[0], "2027-01-07", actor="t")
    real, tasks.now = tasks.now, lambda: real().replace(day=8)
    try:
        page.reload()
        page.wait_for_load_state("networkidle")
        drag(
            page,
            card_in(page, "atrasadas", ids[0]),
            day_box(page, "2027-01-11"),
        )
        assert days_of(tasks, ids[0]) == ["07", "11"]
        page.locator("#task-toast button", has_text="Desfazer").click()
        page.wait_for_timeout(700)
        assert days_of(tasks, ids[0]) == ["06", "07"]
    finally:
        tasks.now = real


def test_a_drop_in_the_same_place_or_offline_changes_nothing(week):
    page, tasks, ids = week
    drag(page, card_in(page, "2027-01-05", ids[0]), day_box(page, "2027-01-05"))
    assert days_of(tasks, ids[0]) == ["05"]
    page.context.set_offline(True)
    drag(page, card_in(page, "2027-01-05", ids[0]), day_box(page, "2027-01-07"))
    assert card_in(page, "2027-01-05", ids[0]).count() == 1
    assert "Sem conexão" in page.locator("#task-toast").inner_text()
    page.context.set_offline(False)
    assert days_of(tasks, ids[0]) == ["05"]


def test_several_drops_in_a_row_all_arrive(week):
    page, tasks, ids = week
    for n, task_id in enumerate(ids):
        card_in(page, "2027-01-05", task_id).hover()
        page.mouse.down()
        box = day_box(page, f"2027-01-{6 + n:02d}").bounding_box()
        middle = box["y"] + box["height"] / 2
        page.mouse.move(box["x"] + 40, middle - 4, steps=6)
        page.mouse.move(box["x"] + 50, middle, steps=3)
        page.mouse.up()
    page.wait_for_timeout(1500)
    assert [days_of(tasks, i) for i in ids] == [["06"], ["07"], ["08"], ["09"]]


def test_the_keyboard_moves_a_task_in_semana(week):
    page, tasks, ids = week
    card_in(page, "2027-01-05", ids[0]).locator(".plan-day-link").focus()
    page.keyboard.press("Enter")
    page.wait_for_selector("dialog[open] form[data-key=move]")
    page.locator("dialog[open] form[data-key=move] .next-week").focus()
    page.keyboard.press("Enter")
    page.wait_for_timeout(900)
    assert days_of(tasks, ids[0]) == ["11"] and page.locator("dialog[open]").count() == 0


def test_what_is_being_typed_survives_a_drop(week):
    page, tasks, ids = week
    page.fill(".to-plan [name=titulo]", "Ainda escrevendo")
    drag(page, card_in(page, "2027-01-05", ids[0]), day_box(page, "2027-01-07"))
    assert page.input_value(".to-plan [name=titulo]") == "Ainda escrevendo"
    page.press(".to-plan [name=titulo]", "Enter")
    page.wait_for_timeout(900)
    assert page.locator('[data-group="sem-dia"]', has_text="Ainda escrevendo").count() == 1


def test_amanha_passes_a_task_and_stays_open(screen):
    page, tasks, ids, _ = screen
    page.goto(page.url + "/amanha")
    page.locator(".board-more > summary").click()
    card_in(page, "abertas", ids[0]).locator(".to-tomorrow").click()
    page.wait_for_timeout(800)
    assert days_of(tasks, ids[0]) == ["06"] and card_in(page, "amanha", ids[0]).count() == 1
    assert card_in(page, "abertas", ids[1]).is_visible()


def test_dropping_on_the_strip_of_days(week):
    page, tasks, ids = week
    strip = page.locator('.week-strip [data-day="2027-01-11"]')
    drag(page, card_in(page, "2027-01-05", ids[0]), strip)
    assert days_of(tasks, ids[0]) == ["11"] and "1" in strip.inner_text()
    drag(page, card_in(page, "2027-01-05", ids[1]), page.locator(".week-strip .is-today"))
    assert days_of(tasks, ids[1]) == ["05"]  # the day it was already in


def test_the_strip_goes_to_a_day_and_stays_in_sight(week):
    page, tasks, ids = week
    for n in range(25):
        tasks.create(f"Mais {n}", actor="t", planned_days=["2027-01-05"])
    page.reload()
    last = day_box(page, "2027-01-12")
    before = page.url
    page.click('.week-strip [data-day="2027-01-12"]')
    page.wait_for_timeout(1200)
    strip, box = page.locator(".week-strip").bounding_box(), last.bounding_box()
    assert strip["y"] >= 0 and strip["y"] + strip["height"] <= box["y"] < 860
    panel = page.locator(".to-plan").bounding_box()
    assert panel["y"] >= strip["y"] + strip["height"] - 1 and page.url == before


def test_the_look_of_semana_is_kept(week):
    page, _, _ = week
    page.click("[title=Grade]")
    assert not page.locator(".week-strip").is_visible()
    page.wait_for_timeout(400)
    page.reload()
    assert page.locator("[title=Grade]").get_attribute("aria-pressed") == "true"
    assert not page.locator(".week-card .place").first.is_visible()
    page.click("[title='Duas colunas']")
    assert page.locator(".week-strip").is_visible()
    assert page.locator(".week-card .place").first.is_visible()


def test_the_menu_of_sections_with_a_mouse_and_the_keyboard(screen):
    page, _, _, _ = screen
    page.set_viewport_size({"width": 390, "height": 844})
    menu, options = page.locator("[data-menu] summary"), page.locator(".more-menu")
    menu.click()
    page.mouse.click(100, 600)
    assert not options.is_visible()
    menu.focus()
    page.keyboard.press("Enter")
    page.keyboard.press("Escape")
    assert not options.is_visible()
    page.wait_for_timeout(700)
    menu.click()
    options.get_by_text("Prazos").click()
    page.wait_for_url("**/tarefas/prazos")
    assert page.locator(".more-name").inner_text() == "Prazos"
