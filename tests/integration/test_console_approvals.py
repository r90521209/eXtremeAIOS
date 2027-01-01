"""XAIOS-344: the "核准" and "退回" buttons of the product screen.

Spec: docs/specs/ops-console.md section 5.13. A headless Chromium on a demo-mode console with its own data directory
and a dynamic port. One test per acceptance criterion (D45). AC1 and AC4 share one prepared data directory (copied);
AC2 and AC3 need a live script runner each.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import context
from aios.console import ConsoleService
from aios.console.mcp_agent import TENANT
from aios.console.script_mode import ScriptRunner
from aios.console.scripts import SCRIPTS
from fake_agent import CUSTOMER, FakeAgent
from playwright.sync_api import Page, Route
from test_console_demo_approval import _until
from test_console_portal import _in_browser, _watch

FINANCE = "human:fin.mgr"  # the user of ``human_users`` with the role finance_manager
REASON = "金額有誤<script>window.__pwned=1</script>"
INVOICE_STEP = 8  # index of "開票" in the 14 O2C steps
DECIDE_URL = "**/demo/approvals/*/decision"


def _use(monkeypatch: pytest.MonkeyPatch, data_root: Path) -> None:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(data_root))
    monkeypatch.setenv("AIOS_MODE", "build")
    context._reset_for_tests()


@pytest.fixture
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    _use(monkeypatch, tmp_path / "data")
    yield tmp_path / "data"
    context._reset_for_tests()


def _agent(work: Path) -> FakeAgent:
    """A test agent on the data directory ``work/data``, which already exists."""
    return FakeAgent(work, data_root=work / "data")


def _invoice_waiting(runner: ScriptRunner) -> tuple[str, str]:
    """A scripted S01 case stopped at the finance manager's approval of the invoice: case id and approval id."""
    runner.prepare()
    case_id = runner.start("S01")
    approval_id = _until(runner, case_id, ("waiting",)).approval_id
    assert approval_id is not None
    return case_id, approval_id


@pytest.fixture(scope="module")
def prepared(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str, str]:
    """An invoice waiting for ``finance_manager`` and a quote waiting for ``sales_manager``; nothing runs afterwards."""
    work = tmp_path_factory.mktemp("approvals")
    with pytest.MonkeyPatch.context() as patch:
        _use(patch, work / "data")
        runner = ScriptRunner(work / "data", work / "logs", SCRIPTS)
        try:
            invoiced, _ = _invoice_waiting(runner)
        finally:
            runner.close()
        agent = _agent(work)
        quoted = agent.create_case("報價待核准案件")

        async def script(a: FakeAgent) -> None:
            await a.pending_quote(quoted, 10.2)

        agent.run(script)
    context._reset_for_tests()
    return work / "data", invoiced, quoted


def _open(service: ConsoleService, page: Page) -> None:
    page.goto(f"http://127.0.0.1:{service.port}/#demo={service.demo_token}")
    page.wait_for_selector("#real-ws")


def _with_buttons(page: Page) -> list[str]:
    """The cases whose worklist row has the two buttons."""
    rows = page.eval_on_selector_all(
        "#real-ws [data-case]",
        "rs=>rs.filter(r=>r.querySelector('button')).map(r=>[r.dataset.case,[...r.querySelectorAll('button')].map(b=>b.textContent)])",
    )
    assert all(names == ["核准", "退回"] for _, names in rows), rows
    return [case_id for case_id, _ in rows]


def _row_button(page: Page, case_id: str, name: str) -> None:
    page.locator(f"#real-ws [data-case='{case_id}'] button", has_text=name).click()


def _say(page: Page, text: str) -> None:
    page.wait_for_selector(f"#modal [role=status]:has-text('{text}')")


def test_only_the_mapped_role_sees_decision_buttons(
    prepared: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, invoiced, quoted = prepared
    _use(monkeypatch, Path(shutil.copytree(source, tmp_path / "data")))

    def check(service: ConsoleService, page: Page) -> None:
        problems = _watch(page)
        _open(service, page)
        for role, expected in (("CFO", [invoiced]), ("COO", [quoted]), ("CEO", [])):
            page.select_option("#role", role)
            page.wait_for_selector("#real-ws")
            assert _with_buttons(page) == expected, role
            assert page.locator("#main button", has_text="核准").count() == len(expected), role

        def as_cfo_role(route: Route) -> None:
            overview = route.fetch().json()
            for item in overview["attention"]:
                if item["kind"] == "approval":
                    item["role"] = "cfo"
            route.fulfill(json=overview)

        page.route("**/api/overview", as_cfo_role)
        page.reload()
        page.wait_for_selector("#real-ws")
        for role in ("CFO", "COO"):
            page.select_option("#role", role)
            assert "財務長" in page.locator("#real-ws [data-kind=approval]").inner_text()
            assert _with_buttons(page) == [], role

        bare = page.context.new_page()  # its own tab: no token in its session storage
        bare.goto(f"http://127.0.0.1:{service.port}/")
        bare.wait_for_selector("#real-ws")
        for role in ("CFO", "COO"):
            bare.select_option("#role", role)
            assert _with_buttons(bare) == [], role
        bare.locator(f"#real-ws [data-case='{invoiced}'] b").click()  # the row itself opens the case
        bare.wait_for_selector("#real-tx .banner.r")
        assert bare.locator("#real-tx button").count() == 0
        assert problems == []

    with ConsoleService("demo", port=0).start() as service:
        _in_browser(lambda page: check(service, page))


def test_approve_on_the_worklist_resumes_the_case(tmp_path: Path, data_root: Path) -> None:
    runner = ScriptRunner(data_root, tmp_path / "logs", SCRIPTS)

    def check(service: ConsoleService, page: Page, case_id: str, approval_id: str) -> None:
        problems = _watch(page)
        _open(service, page)
        assert "demo" not in page.url and service.demo_token not in page.url
        page.reload()
        page.wait_for_selector("#real-ws button")
        _row_button(page, case_id, "核准")
        modal = page.locator("#modal")
        page.wait_for_selector("#modal.on [data-sec=why]")
        assert page.locator("#real-ws").count() == 1  # the button did not also open the case of its row
        page.wait_for_selector("#modal button.g:enabled")
        shown = modal.inner_text()
        overview = page.evaluate("fetch('/api/overview').then(r=>r.json())")
        [row] = [r for p in overview["processes"] for r in p["cases"] if r["case_id"] == case_id]
        [action] = [a for a in page.evaluate(f"fetch('/api/cases/{case_id}').then(r=>r.json())")["actions"]
                    if a["action_type"] == "invoice.issue"]
        for expected in (CUSTOMER, f"{row['amount_twd']:,.0f}", "開立發票", approval_id, action["action_id"], "財務主管",
                         "系統查核資料", "金額（新台幣）", "AI 的理由（AI 建議，未經查證）", "貨品已出貨，依訂單單價開立發票。"):
            assert expected in shown, (expected, shown)
        assert service.demo_token not in page.content()
        modal.locator("button.g").click()
        _say(page, "已核准")
        page.wait_for_selector(f"#real-ws [data-decide='{approval_id}']", state="detached")
        assert LocalTrackerAdapter().get(approval_id)["status"] == "approved"
        assert problems == []

    try:
        with ConsoleService("demo", port=0).start() as service:
            case_id, approval_id = _invoice_waiting(runner)
            _in_browser(lambda page: check(service, page, case_id, approval_id))
            status = runner.status(case_id)
            while status.approval_id == approval_id:
                status = _until(runner, case_id, ("running", "waiting"))
            assert _until(runner, case_id, ("waiting",)).approval_id != approval_id  # the next approval point
    finally:
        runner.close()


def test_reject_with_reason_stops_the_case_and_shows_the_reason(tmp_path: Path, data_root: Path) -> None:
    runner = ScriptRunner(data_root, tmp_path / "logs", SCRIPTS)

    def check(service: ConsoleService, page: Page, case_id: str) -> None:
        problems = _watch(page)
        _open(service, page)
        page.locator(f"#real-ws [data-case='{case_id}'] b").click()
        page.locator("#real-tx .banner.r button", has_text="退回").click()
        box = page.locator("#modal textarea")
        box.fill(REASON)
        later = _agent(tmp_path).create_case("重讀用的另一個案件")  # the next reread redraws the page
        page.wait_for_selector(f".tabs button[data-args*='{later}']", state="attached")
        assert box.input_value() == REASON
        page.locator("#modal button.r").click()
        _say(page, "已退回")
        _until(runner, case_id, ("rejected",))
        page.evaluate("closeM();go('ws')")
        page.wait_for_selector(f"#real-ws [data-kind=exception] [data-case='{case_id}']:has-text('核准遭退回')")
        page.evaluate("go('txflow')")
        page.locator(f".tabs button[data-args*='{case_id}']").click()
        page.locator("#real-tx .st").nth(INVOICE_STEP).click()
        page.wait_for_selector("#drawer [data-sec=evidence] [data-ev]")
        assert f"核准人退回，原因：{REASON}" in page.locator("#drawer [data-sec=evidence]").inner_text()
        assert page.evaluate("window.__pwned === undefined")
        assert problems == []

    try:
        with ConsoleService("demo", port=0).start() as service:
            case_id, _ = _invoice_waiting(runner)
            invoices = _agent(tmp_path).snapshot()["erp.invoices"]
            _in_browser(lambda page: check(service, page, case_id))
        assert _agent(tmp_path).snapshot()["erp.invoices"] == invoices  # the ERP issued no invoice
    finally:
        runner.close()


def test_failed_decision_shows_chinese_message_and_sends_once(
    prepared: tuple[Path, str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, invoiced, _ = prepared
    _use(monkeypatch, Path(shutil.copytree(source, tmp_path / "data")))

    def check(service: ConsoleService, page: Page) -> None:
        problems = _watch(page)
        sent: list[Route] = []
        reasons: list[str] = []

        def intercept(route: Route) -> None:
            sent.append(route)
            if len(sent) == 1:
                route.abort("connectionreset")  # later requests are held until the test lets them go

        page.route(DECIDE_URL, intercept)
        page.on("response", lambda r: reasons.append(r.json()["reason"]) if r.status == 409 else None)
        _open(service, page)
        page.select_option("#role", "CFO")
        _row_button(page, invoiced, "核准")
        approval_id = page.locator(f"#real-ws [data-case='{invoiced}'] [data-decide]").get_attribute("data-decide")
        page.wait_for_selector("#modal button.g:enabled")
        page.locator("#modal button.g").click()
        _say(page, "無法確認是否已送出")
        assert LocalTrackerAdapter().get(approval_id)["status"] == "pending"

        _agent(tmp_path).approve(approval_id, FINANCE)  # decided elsewhere while the window is open
        decided = LocalTrackerAdapter().get(approval_id)
        page.locator("#modal button.g").dblclick()
        page.wait_for_timeout(1000)  # time for a second request, if the screen sent one
        assert len(sent) == 2
        assert page.locator("#modal button.g").is_disabled() and page.locator("#modal button.r").is_disabled()
        assert page.locator(f"#real-ws [data-decide='{approval_id}']").count() == 1  # nothing removed before the answer
        sent[1].continue_()
        _say(page, "這筆核准沒有被接受")
        page.wait_for_selector(f"#real-ws [data-decide='{approval_id}']", state="detached")
        assert reasons and reasons[0] not in page.locator("body").inner_text()
        assert LocalTrackerAdapter().get(approval_id) == decided
        assert not [p for p in problems if "Failed to load resource" not in p]

    with ConsoleService("demo", port=0).start() as service:
        _in_browser(lambda page: check(service, page))
