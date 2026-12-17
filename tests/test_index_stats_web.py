import datetime as dt

from assistant.checkin.stats import DONE, MISSED, NO_DATA, habit_stats

from .conftest import CHECKINS


def test_reindex_is_idempotent(services):
    first = services.indexer.reindex_all()
    rows1 = services.db.query("SELECT path, content_hash, type FROM files ORDER BY path")
    second = services.indexer.reindex_all()
    rows2 = services.db.query("SELECT path, content_hash, type FROM files ORDER BY path")
    assert first == second
    assert [tuple(r) for r in rows1] == [tuple(r) for r in rows2]
    assert first["checkins"] > 40


def test_broken_yaml_becomes_problem_and_is_still_searchable(services):
    rows = services.db.query("SELECT path, kind FROM problems")
    assert ("0. Inbox/Nota com YAML quebrado.md", "leitura") in [tuple(r) for r in rows]
    hits = services.db.query("SELECT path FROM notes_fts WHERE notes_fts MATCH 'tela'")
    assert any("quebrado" in r["path"] for r in hits)


def test_search_ignores_accents(services):
    hits = services.db.query("SELECT path FROM notes_fts WHERE notes_fts MATCH 'fermentacao'")
    assert any("Pão" in r["path"] for r in hits)


def test_incremental_sync_and_conflict_copies(services, vault_dir):
    note = vault_dir / "0. Inbox" / "Ideias soltas.md"
    note.write_text("# Ideias\n\nkombucha caseira\n")
    copy = vault_dir / "0. Inbox" / "Ideias soltas-NOTEBOOK-EXEMPLO.md"
    copy.write_text("# cópia\n")
    services.sync_once()
    hits = services.db.query("SELECT path FROM notes_fts WHERE notes_fts MATCH 'kombucha'")
    assert [r["path"] for r in hits] == ["0. Inbox/Ideias soltas.md"]
    conflicts = services.db.query("SELECT path FROM problems WHERE kind = 'conflito'")
    assert [r["path"] for r in conflicts] == ["0. Inbox/Ideias soltas-NOTEBOOK-EXEMPLO.md"]
    copy.unlink()
    services.sync_once()
    assert not services.db.query("SELECT path FROM problems WHERE kind = 'conflito'")


def test_config_change_reloads_and_bad_config_keeps_last_valid(services, vault_dir):
    cfg = vault_dir / "_sistema" / "config.yaml"
    cfg.write_text(cfg.read_text().replace("fuso: America/Sao_Paulo", "fuso: UTC"))
    services.sync_once()
    assert str(services.runtime.tz) == "UTC"
    cfg.write_text("fuso: [quebrado\n")
    services.sync_once()
    assert str(services.runtime.tz) == "UTC"
    rows = services.db.query("SELECT kind FROM problems WHERE path = '_sistema/config.yaml'")
    assert [r["kind"] for r in rows] == ["leitura"]


def test_trash_moves_instead_of_deleting(services, vault_dir):
    meta = services.vault.trash("0. Inbox/Ideias soltas.md", actor="teste")
    assert meta.path.startswith("_sistema/lixeira/") and meta.path.endswith(
        "0. Inbox/Ideias soltas.md"
    )
    assert (vault_dir / meta.path).exists()
    assert not (vault_dir / "0. Inbox" / "Ideias soltas.md").exists()


def _checkins(values: dict[dt.date, str | None]):
    return {d: {"fields": {"x": v}, "statuses": {}} for d, v in values.items()}


def test_habit_streaks_and_rates():
    today = dt.date(2026, 12, 10)  # Thursday
    habit = {"campo": "x", "conta_se": "sim"}
    days = {today - dt.timedelta(days=i): "sim" for i in range(1, 4)}  # 3 days before today
    days[today - dt.timedelta(days=4)] = "não"
    days.update({today - dt.timedelta(days=i): "sim" for i in range(5, 10)})  # 5-day run
    st = habit_stats(habit, _checkins(days), today)
    assert st.current_streak == 3  # today still open
    assert st.best_streak == 5
    assert (st.done_4w, st.answered_4w) == (8, 9)
    assert len(st.grid) == 7 and len(st.grid[0]) == 8
    assert st.grid[3][-1]["date"] == today and st.grid[3][-1]["state"] == NO_DATA
    assert st.grid[2][-1]["state"] == DONE
    other = habit_stats({"campo": "x", "conta_se_diferente_de": "não"}, _checkins(days), today)
    assert other.grid[2][-1]["state"] == DONE
    assert habit_stats(habit, _checkins({today: "não"}), today).grid[3][-1]["state"] == MISSED
    # Yesterday without a record yet does not break the streak; a "não" does.
    gap = {today - dt.timedelta(days=i): "sim" for i in range(2, 5)}
    assert habit_stats(habit, _checkins(gap), today).current_streak == 3
    gap[today - dt.timedelta(days=1)] = "não"
    assert habit_stats(habit, _checkins(gap), today).current_streak == 0


# ---- web -------------------------------------------------------------------


def test_health_is_public(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_pages_require_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert (
        client.post(
            "/api/checkin", json={"date": "2026-01-01", "kind": "x", "answers": {}}
        ).status_code
        == 401
    )


def test_pages_render(logged_client):
    for url in [
        "/",
        "/checkin",
        "/checkin?d=2026-11-03&t=noturno",
        "/habitos",
        "/atencao",
        "/configuracoes",
    ]:
        r = logged_client.get(url)
        assert r.status_code == 200, url
        assert 'lang="pt-BR"' in r.text
    assert "Nota com YAML quebrado" in logged_client.get("/atencao").text
    assert "Exercício" in logged_client.get("/habitos").text


def test_checkin_page_rejects_future(logged_client):
    future = (dt.date.today() + dt.timedelta(days=3)).isoformat()
    assert logged_client.get(f"/checkin?d={future}").status_code == 400


def test_api_checkin_roundtrip(logged_client, vault_dir):
    day = "2026-12-10"
    r = logged_client.post(
        "/api/checkin",
        json={
            "date": day,
            "kind": "matinal",
            "answers": {"modo": "trabalho", "sono": 5, "agua": "sim"},
        },
    )
    assert r.status_code == 200, r.text
    text = (vault_dir / CHECKINS / "2026" / f"{day}.md").read_text()
    assert "sono: 5" in text and "checkin_matinal_status: completo" in text
    page = logged_client.get(f"/checkin?d={day}&t=matinal").text
    assert "já preenchido" in page
    bad = logged_client.post(
        "/api/checkin", json={"date": day, "kind": "matinal", "answers": {"sono": 0}}
    )
    assert bad.status_code == 422 and "sono" in bad.json()["errors"]


def test_navigation_has_three_tabs_and_more(logged_client):
    html = logged_client.get("/").text
    nav = html[html.index('<nav class="tabbar"') : html.index("</nav>")]
    assert nav.count('href="/"') == 1
    assert 'href="/checkin"' not in nav.split('id="more-sheet"')[0]
    for href in ('href="/tarefas"', 'href="/habitos"', 'href="/atencao"', 'href="/configuracoes"'):
        assert href in nav
    # The example vault has a broken note, so the badge and the Hoje warning show.
    assert 'class="badge"' in nav
    assert "de atenção" in html
    assert 'href="/tarefas/nova"' in html
    # Check-in pages highlight Hoje; Ajustes highlights the "Mais" button.
    checkin = logged_client.get("/checkin?d=2026-12-01&t=matinal").text
    assert '<a href="/" aria-current="page">' in checkin
    settings = logged_client.get("/configuracoes").text
    assert (
        'aria-controls="more-sheet" @click="more = !more"\n            aria-current="page"'
        in settings
    )


def test_habit_grid_cells_link_to_checkin(logged_client):
    html = logged_client.get("/habitos").text
    assert '<a href="/checkin?d=' in html
    assert "&amp;t=" in html


def test_indented_frontmatter_is_reported(services, vault_dir):
    note = vault_dir / "0. Inbox" / "Colada.md"
    note.write_text("  ---\n  tipo: tarefa\n  titulo: Colada\n  ---\nTexto\n", encoding="utf-8")
    services.sync_once()
    rows = services.db.query("SELECT message FROM problems WHERE path = '0. Inbox/Colada.md'")
    assert rows and "primeira linha" in rows[0]["message"]
