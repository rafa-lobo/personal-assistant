"""No page may run with another release's files: every address names the release."""

from __future__ import annotations

import re
from pathlib import Path

from assistant.web.assets import static_version

TEMPLATES = Path(__file__).resolve().parent.parent / "assistant/web/templates"


def test_no_template_writes_a_static_address_by_hand():
    by_hand = [p.name for p in TEMPLATES.glob("*.html") if "/static/" in p.read_text()]
    assert by_hand == []


def test_every_static_address_on_a_page_carries_the_version(logged_client):
    version = static_version()
    for page in (
        "/",
        "/tarefas",
        "/tarefas/prazos",
        "/configuracoes",
        "/financas",
        "/financas/revisar",
    ):
        html = logged_client.get(page).text
        found = re.findall(r'(?:src|href|srcset)="(/static/[^"#]*)', html)
        assert found, page
        assert [a for a in found if not a.endswith(f"?v={version}")] == [], page


def test_the_worker_keeps_the_addresses_the_pages_ask_for(client):
    sw = client.get("/sw.js").text
    shell = re.findall(r'"(/static/[^"]+)"', sw)
    assert shell and all(a.endswith(f"?v={static_version()}") for a in shell)
    for address in shell:
        assert client.get(address).status_code == 200


def test_only_this_releases_address_is_kept_for_good(client):
    # Development never keeps, so the mounted app is told to.
    mounted = next(r.app for r in client.app.routes if getattr(r, "name", "") == "static")
    mounted.keep = True
    kept = client.get(f"/static/app.css?v={static_version()}")
    assert "immutable" in kept.headers["cache-control"]
    for address in ("/static/app.css", "/static/app.css?v=antiga"):
        assert client.get(address).headers["cache-control"] == "no-cache"
    again = client.get("/static/app.css", headers={"If-None-Match": kept.headers["etag"]})
    assert again.status_code == 304 and again.headers["cache-control"] == "no-cache"
