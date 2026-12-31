"""XAIOS-314 (D4-2a): the ops console serves the MINDNEX portal; every page opens and nothing on it is a demo control.

One test per acceptance criterion (D45). A headless Chromium (pytest-playwright; a missing browser fails the test)
opens the console on a dynamic port with a temporary data directory. The prototype's original files in
``docs/specs/mindnex-portal/src`` are opened from disk in the same browser as the reference for the pages that are
not connected to system data yet.
"""

from __future__ import annotations

import http.client
import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from aios.common import context
from aios.common.context import REPO_ROOT
from aios.console import ConsoleService
from playwright.sync_api import Page

PROTOTYPE = REPO_ROOT / "docs" / "specs" / "mindnex-portal"
NAV_INVENTORY = PROTOTYPE / "docs" / "nav_inventory.json"
WIRED_PAGES: set[str] = set()  # pages that show system data (XAIOS-327, XAIOS-328); they have no prototype twin
REMOVED_DEMO_CONTROL = "▶ 模擬推進下一階段"  # the one control of the original that the portal does not have
DEMO_WORDS = ("情境", "腳本", "即時資料", "示範")
PRODUCT_PHRASES = ("風險情境評估", "安全情境")  # product wording of the prototype, not demo controls (lead decision 3)
TENANT = "demo-tw-mfg"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AIOS_MODE", "build")
    context._reset_for_tests()
    yield
    context._reset_for_tests()


def _fetch(service: ConsoleService, path: str) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", service.port, timeout=30)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
    finally:
        connection.close()


def _watch(page: Page) -> list[str]:
    """Collect browser console errors, uncaught page errors and CSP violations of this page."""
    problems: list[str] = []
    page.on("console", lambda m: problems.append(f"console {m.type}: {m.text}") if m.type in ("error", "warning") else None)
    page.on("pageerror", lambda e: problems.append(f"pageerror: {e}"))
    page.add_init_script(
        "document.addEventListener('securitypolicyviolation',e=>console.error('CSP violation: '+e.violatedDirective))"
    )
    return problems


def _inline_handlers(page: Page) -> list[str]:
    return page.evaluate(
        "[...document.querySelectorAll('*')].flatMap(e=>[...e.attributes].filter(a=>/^on/i.test(a.name))"
        ".map(a=>e.tagName+'['+a.name+']'))"
    )


def _open_role(page: Page, role: str) -> None:
    page.select_option("#role", role)
    page.locator("#nav .navall button").first.click()  # expand all sections: every page has a menu entry to click


def _visit_all(page: Page, role: str, count: int) -> list[str]:
    """Click every menu entry of the role in order; return the text of the main area after each click."""
    items = page.locator("#nav .it")
    assert items.count() == count, (role, items.count(), count)
    texts = []
    for i in range(count):
        items.nth(i).click()
        texts.append(page.locator("#main").inner_text())
    return texts


def test_every_menu_page_opens_under_every_role(env: None, page: Page) -> None:
    inventory = json.loads(NAV_INVENTORY.read_text(encoding="utf-8"))
    with ConsoleService("normal", port=0, readonly_selfcheck=False).start() as service:
        status, headers, _ = _fetch(service, "/")
        assert status == 200
        directives = {d.split()[0]: d.split()[1:] for d in headers["content-security-policy"].split(";") if d.strip()}
        assert "'unsafe-inline'" not in directives["script-src"] and "script-src-attr" not in directives
        assert _fetch(service, "/portal/app.js")[0] == 200 and _fetch(service, "/portal/../server.py")[0] == 404

        ours = page
        problems = _watch(ours)
        ours.goto(f"http://127.0.0.1:{service.port}/")
        original = ours.context.new_page()
        original.goto((PROTOTYPE / "src" / "index.html").as_uri())
        defined = ours.evaluate("Object.keys(PAGES)")
        assert sorted(defined) == sorted(inventory["pages"]), "pages of the portal differ from nav_inventory.json"

        for role, _name in inventory["roles"]:
            entries = [it for sec in inventory["nav"][role] for it in sec["items"]]
            for p in (ours, original):
                _open_role(p, role)
            shown = ours.evaluate("[...document.querySelectorAll('#nav .it')].map(e=>JSON.parse(e.dataset.args)[0])")
            assert shown == [it["id"] for it in entries], role
            seen = _visit_all(ours, role, len(entries))
            assert all(t.strip() for t in seen), (role, [e["id"] for e, t in zip(entries, seen) if not t.strip()])
            assert not _inline_handlers(ours), role
            reference = _visit_all(original, role, len(entries))
            for entry, got, want in zip(entries, seen, reference, strict=True):
                if entry["id"].split(":")[0] not in WIRED_PAGES:
                    assert got.rstrip() == want.replace(REMOVED_DEMO_CONTROL, "").rstrip(), (role, entry["id"])
        assert problems == []


def test_no_demo_controls_on_customer_facing_screen(env: None, page: Page) -> None:
    with ConsoleService("demo", port=0).start() as service:
        problems = _watch(page)
        page.goto(f"http://127.0.0.1:{service.port}/")
        pages = ("ws", "txflow", "dash", "mon")  # the shell's start page and the pages the original had controls on
        for name in pages:
            page.evaluate(f"go('{name}')")
            body = page.locator("body").inner_text()
            for phrase in PRODUCT_PHRASES:
                body = body.replace(phrase, "")
            assert "模擬推進下一階段" not in body, name
            assert not [w for w in DEMO_WORDS if w in body], (name, [w for w in DEMO_WORDS if w in body])
            assert not re.search(r"adv\(", page.content()), name
            assert page.get_by_role("button", name=re.compile("模擬推進")).count() == 0, name
        assert problems == []
