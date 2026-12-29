"""The service worker on stubs, in Node: what stays offline and what never does."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
SW = TESTS.parent / "assistant/web/static/sw.js"
NODE = shutil.which("node")


@pytest.fixture(scope="module")
def run():
    if not NODE:
        pytest.skip("needs node")
    done = subprocess.run(
        [NODE, str(TESTS / "sw_harness.mjs"), str(SW)], capture_output=True, text=True, timeout=30
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_only_hoje_and_the_checkins_visited_are_kept(run):
    assert run["cached"] == ["/", "/checkin?d=2026-12-19&t=noturno"]
    assert run["offlineHome"]["body"].startswith("page /")
    assert run["offlineCheckin"]["body"] == "page /checkin?d=2026-12-19&t=noturno"


@pytest.mark.parametrize("key", ["offlineOtherDay", "offlineFinance", "offlineTasks"])
def test_offline_says_so_instead_of_showing_another_page(run, key):
    assert "Sem conexão" in run[key]["body"] and run[key]["status"] == 503


def test_a_fetched_fragment_is_left_to_the_network(run):
    assert run["fragment"] is None and run["fragmentFetched"] == 0


def test_static_files_work_offline(run):
    assert run["offlineStatic"]["body"] == "static /static/app.css?v=__VERSION__"


def test_logout_clears_the_pages_and_keeps_the_shell(run):
    assert run["logoutAnswered"] is None  # the form post itself goes to the network
    assert run["afterLogout"] == [] and run["afterOfflineLogout"] == []
    assert run["shellKept"]
    assert "Sem conexão" in run["offlineAfterLogout"]["body"]


def test_the_login_page_clears_the_pages(run):
    assert run["afterLogin"] == []
    assert "Sem conexão" in run["offlineAfterExpiry"]["body"]


def test_a_page_loading_at_logout_is_not_cached_again(run):
    assert run["afterRace"] == []


def test_an_update_drops_older_caches(run):
    assert run["afterUpdate"] == []


def test_push_survives_a_logout(run):
    assert run["push"] == {"title": "Lembrete", "opened": ["/tarefas"], "unregistered": False}


def test_a_notification_action_names_its_occurrence(run):
    assert run["action"] == {
        "url": "/api/tasks/curso123/action",
        "sent": {"action": "done", "occurrence": "2027-01-05 09:00"},
    }


def test_login_page_asks_to_clear_and_logout_keeps_storage(logged_client):
    r = logged_client.post("/logout", follow_redirects=False)
    assert "clear-site-data" not in r.headers  # "storage" would drop the push subscription
    html = logged_client.get("/login").text
    assert "data-clear-pages" in html


def test_the_login_shown_with_an_error_asks_to_clear_too(client):
    client.app.state.settings.dev_login_code = "codigo-inventado"
    r = client.post("/login/dev", data={"code": "errado"})
    assert r.status_code == 403 and "data-clear-pages" in r.text


def test_the_checkin_is_not_kept_by_the_browser(logged_client):
    r = logged_client.get("/checkin?d=2026-12-01&t=matinal")
    assert r.headers["cache-control"] == "no-store"
