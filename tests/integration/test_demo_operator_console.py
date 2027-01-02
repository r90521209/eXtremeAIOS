"""XAIOS-317: the operator console of the live demo lists the demo cases and starts the scripted ones.

Spec: docs/specs/ops-console.md sections 5.6 and 5.14. Real HTTP with the demo token, port 0, temporary data
directories. One test per acceptance criterion (D45).
"""

from __future__ import annotations

import http.client
import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import context
from aios.console import ConsoleService
from aios.console.mcp_agent import TENANT
from playwright.sync_api import Page, expect
from test_console_portal import _in_browser, _watch

STAGE_TIMEOUT = 420  # seconds a case may need to reach its next approval point


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The process runs on its own data directory, as the demo console does; the tenant's directory."""
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AIOS_MODE", "build")
    context._reset_for_tests()
    yield tmp_path / "data" / TENANT
    context._reset_for_tests()


def _request(service: ConsoleService, method: str, path: str, body: Any = None, token: bool = True) -> tuple[int, Any]:
    headers = {"X-Demo-Token": service.demo_token} if token and service.demo_token else {}
    connection = http.client.HTTPConnection("127.0.0.1", service.port, timeout=STAGE_TIMEOUT)
    try:
        connection.request(method, path, body=None if body is None else json.dumps(body).encode("utf-8"), headers=headers)
        response = connection.getresponse()
        raw = response.read()
        return response.status, json.loads(raw) if response.headers.get_content_type() == "application/json" else raw
    finally:
        connection.close()


def _start(service: ConsoleService, case: str) -> tuple[int, Any]:
    return _request(service, "POST", "/demo/cases", {"case": case, "mode": "script"})


def _waiting(service: ConsoleService, case_id: str) -> None:
    deadline = time.monotonic() + STAGE_TIMEOUT
    while time.monotonic() < deadline:
        status, state = _request(service, "GET", "/demo/state")
        assert status == 200
        [case] = [c for c in state["cases"] if c["case_id"] == case_id]
        assert case["state"] != "failed", case["error"]
        if case["state"] == "waiting":
            return
        time.sleep(0.2)
    raise AssertionError(f"{case_id} never waited for an approval")


def _snapshot(data_dir: Path) -> dict[str, list[str]]:
    """Every row of every ERP table and every tracker item (read only)."""
    rows: dict[str, list[str]] = {}
    for name in ("erp.sqlite", "tracker.sqlite"):
        with closing(sqlite3.connect(f"{(data_dir / name).as_uri()}?mode=ro", uri=True)) as db:
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                rows[f"{name}:{table}"] = sorted(repr(row) for row in db.execute(f'SELECT * FROM "{table}"').fetchall())
    return rows


def test_operator_page_lists_nine_cases_and_starts_one(data_dir: Path) -> None:
    with ConsoleService("demo", port=0).start() as service:
        base, token = f"http://127.0.0.1:{service.port}", service.demo_token

        def body(operator: Page) -> None:
            product = operator.context.new_page()
            problems = _watch(operator) + _watch(product)
            operator.goto(f"{base}/console#demo={token}")
            product.goto(f"{base}/#demo={token}")

            expect(operator.locator("article.card")).to_have_count(9)
            offered = {mode: operator.locator(f"button[data-mode={mode}]").evaluate_all(
                "buttons => buttons.map(b => b.dataset.case)") for mode in ("script", "agent")}
            assert offered["script"] == ["S01", "S01C", "S03", "S04", "P01", "P02", "P12"]
            assert offered["agent"] == ["S01", "S04", "S08", "P01", "P12", "P14"]
            for button in operator.locator("button[data-mode=agent]").all():
                expect(button).to_be_disabled()
                expect(button).to_contain_text("尚未提供")

            operator.click("button[data-case=S04][data-mode=script]")
            run = operator.locator("#opened article")
            expect(run).to_contain_text("等待信用主管核准超額放行", timeout=STAGE_TIMEOUT * 1000)

            case_id = run.get_attribute("data-id")
            product.evaluate("go('txflow')")
            main = product.locator("#main")
            name = product.locator(f".tabs button[data-args*='{case_id}']")  # the case's name on the product page
            expect(name).to_contain_text("禾川電子：板對板連接器 10,000 個", timeout=30_000)
            assert "S04" not in name.inner_text()  # no case code there (spec 5.4)
            # The page reads the data every 10 s (spec 5.10); the first reading may show the case before it waits.
            expect(main).to_contain_text("待人類核准", timeout=30_000)
            expect(main).to_contain_text("信用審核")

            for page in (operator, product):
                assert token not in page.url and "demo=" not in page.url
            assert "操控台" not in product.content() and product.locator("a[href*=console]").count() == 0
            assert not problems, problems

        _in_browser(body)


def test_case_start_is_refused_when_it_could_not_finish(data_dir: Path) -> None:
    with ConsoleService("demo", port=0).start() as service:
        status, started = _start(service, "P02")
        assert status == 200, started
        _waiting(service, started["case_id"])  # it stands at the budget approval: nothing committed yet
        with closing(sqlite3.connect(data_dir / "erp.sqlite")) as db, db:
            # 200,000 TWD of budget left (enough for P01, not for P02) and 5,000 pieces of free stock.
            db.execute("UPDATE cost_centers SET committed_twd = budget_twd - spent_twd - 200000 WHERE id = 'CC-PRD'")
            db.execute("UPDATE inventory SET reserved = on_hand - 5000 WHERE product_id = 'P-CN-0401'")
        before = _snapshot(data_dir)

        answers = {key: _start(service, key) for key in ("P01", "P02", "S01")}
        assert {key: status for key, (status, _) in answers.items()} == {"P01": 409, "P02": 409, "S01": 409}, answers
        reasons = {key: answer["reason"] for key, (_, answer) in answers.items()}
        assert started["case_id"] in reasons["P01"] and "預算步驟還沒完成" in reasons["P01"]
        assert "剩餘預算不足" in reasons["P02"] and "請按重來" in reasons["P02"]
        assert "可用庫存不足" in reasons["S01"] and "請按重來" in reasons["S01"]
        assert len(_request(service, "GET", "/demo/state")[1]["cases"]) == 1
        assert _snapshot(data_dir) == before


def test_operator_console_exists_only_in_demo_mode(data_dir: Path) -> None:
    asked = {"case": "S04", "mode": "script"}
    with ConsoleService("normal", port=0, readonly_selfcheck=False).start() as normal:
        for path in ("/console", "/portal/console.html", "/portal/console.js", "/portal/console.css", "/demo/state"):
            assert _request(normal, "GET", path)[0] == 404, path
        assert _request(normal, "POST", "/demo/cases", asked)[0] == 404
    before = context.get_context()
    assert not data_dir.exists()  # normal mode writes nothing at all
    with ConsoleService("demo", port=0).start() as demo:
        made = _snapshot(data_dir)  # the start of a demo makes the data of its round (XAIOS-346)
        assert _request(demo, "GET", "/console", token=False)[0] == 200  # the page; its data needs the token
        assert _request(demo, "GET", "/demo/state", token=False)[0] == 401
        assert _request(demo, "POST", "/demo/cases", asked, token=False)[0] == 401
        assert _snapshot(data_dir) == made and not (data_dir / "demo").exists()  # no case, nothing written
        status, started = _request(demo, "POST", "/demo/cases", asked)
        assert status == 200, started
        _waiting(demo, started["case_id"])
        assert context.get_context() is before
        assert LocalTrackerAdapter().get(started["case_id"])["facts"]["handler"] == "script"
