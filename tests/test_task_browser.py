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
            yield page, tasks, ids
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
    page, tasks, ids = screen
    twice(page, page.locator(f'[data-row="{ids[0]}"] .circle'), gap)
    assert finished(tasks, ids) == [ids[0]]


def test_a_double_enter_finishes_one_task(screen):
    page, tasks, ids = screen
    page.focus(f'[data-row="{ids[0]}"] .circle')
    page.keyboard.press("Enter")
    page.wait_for_timeout(200)
    page.keyboard.press("Enter")
    page.wait_for_timeout(700)
    assert finished(tasks, ids) == [ids[0]]


def test_finishing_one_after_another_still_works(screen):
    page, tasks, ids = screen
    for task_id in ids[:3]:
        page.click(f'[data-row="{task_id}"] .circle')
        page.wait_for_timeout(750)
    assert finished(tasks, ids) == ids[:3]


def test_a_double_click_on_a_title_keeps_the_panel_open(screen):
    page, _, ids = screen
    box = page.locator(f'[data-row="{ids[0]}"] .task-main').bounding_box()
    for _ in range(2):
        page.mouse.click(box["x"] + 30, box["y"] + box["height"] / 2)
        page.wait_for_timeout(150)
    page.wait_for_timeout(500)
    assert page.locator("dialog[open]").count() == 1


def test_a_double_click_on_concluir_opens_nothing_behind(screen):
    page, tasks, ids = screen
    twice(page, open_task(page, ids[0]).get_by_role("button", name="Concluir tarefa"), 150)
    assert finished(tasks, ids) == [ids[0]] and page.locator("dialog[open]").count() == 0


def test_selecting_text_past_the_panel_keeps_it_open(screen):
    page, _, ids = screen
    box = open_task(page, ids[0]).locator("[name=titulo]").bounding_box()
    page.mouse.move(box["x"] + box["width"] - 8, box["y"] + 18)
    page.mouse.down()
    page.mouse.move(300, box["y"] + 18, steps=8)
    page.mouse.up()
    page.wait_for_timeout(400)
    assert page.locator("dialog[open]").count() == 1


def write_description(panel, text: str):
    panel.locator('details[data-key="descricao"] > summary').click()
    box = panel.locator("[name=descricao]")
    box.fill(text)
    return box


def test_escape_never_drops_unsaved_text(screen):
    page, _, ids = screen
    box = write_description(open_task(page, ids[0]), "Ainda não salvo")
    page.on("dialog", lambda question: question.dismiss())
    for _ in range(5):
        page.keyboard.press("Escape")
        page.wait_for_timeout(250)
    assert page.locator("dialog[open]").count() == 1 and box.input_value() == "Ainda não salvo"


def test_finishing_with_unsaved_text_still_offers_undo(screen):
    page, tasks, ids = screen
    panel = open_task(page, ids[0])
    write_description(panel, "Ainda não salvo")
    panel.get_by_role("button", name="Concluir tarefa").click()
    panel.locator("[data-said] button", has_text="Desfazer").click()
    page.wait_for_timeout(700)
    assert finished(tasks, ids) == []


@pytest.mark.parametrize("leave", ["Tab", "Enter", "Escape", "fechar", "voltar", "categoria"])
def test_the_title_saves_itself(screen, leave):
    page, tasks, ids = screen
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
