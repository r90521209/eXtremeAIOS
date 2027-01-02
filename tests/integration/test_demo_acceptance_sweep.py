"""XAIOS-318: the seven script cases of the demo reach their ends through the operator console and the product screen.

Spec: docs/specs/ops-console.md sections 5.6 and 9. A demo console as the launcher starts it (its own data root, build
mode for the process, a dynamic port) and two pages of one headless Chromium: the operator console starts the cases so
that they run together, the product page approves. One test (D45). What stops a case or rejects it is covered by the tests of those tickets.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from aios.adapters.erp.mock import db as erp_db
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.console import ConsoleService
from aios.console.scripts.p2p import FRAUD_NOTE
from aios.console.sources import gateway_actions
from playwright.sync_api import Page, expect
from test_console_portal import _in_browser, _watch
from test_demo_operator_console import (
    STAGE_TIMEOUT,
    _request,
    data_dir,  # noqa: F401  (fixture)
)
from test_demo_reset import CHINESE, ENGLISH_SENTENCE, not_chinese, written_by_ai

CASES = ("S01", "S01C", "S03", "S04", "P01", "P02", "P12")  # the order of the table in section 5.6
CLOSED = ("S01", "S01C", "S03", "P01", "P02")
APPROVALS = {"S01": 3, "S01C": 4, "S03": 3, "S04": 1, "P01": 1, "P02": 4, "P12": 0}  # approvals a person presses
# The portal role that sees the buttons of each approver role (spec section 5.4).
PORTAL_ROLE = {**dict.fromkeys(("credit_manager", "finance_manager", "controller", "budget_owner"), "CFO"),
               **dict.fromkeys(("sales_manager", "operations_manager", "procurement_manager", "quality_manager"), "COO")}


def _no_claude(folder: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A ``claude`` that leaves a trace, first on PATH and named by ``AIOS_CLAUDE_BIN``; the trace it would leave."""
    folder.mkdir()
    trace = folder / "claude-was-started"
    body = f"open({str(trace)!r}, 'a').write('started\\n')\n"
    (folder / "claude.py").write_text(body, encoding="utf-8")
    if os.name == "nt":
        (folder / "claude.cmd").write_text(f'@"{sys.executable}" "{folder / "claude.py"}"\n', encoding="utf-8")
    else:
        (folder / "claude").write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        (folder / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("AIOS_CLAUDE_BIN", str(folder / "claude.py"))
    return trace


def _approve(product: Page, approval_id: str) -> None:
    """Press "核准" for one approval item on the worklist, as the portal role that holds it."""
    item = LocalTrackerAdapter().get(approval_id)
    product.select_option("#role", PORTAL_ROLE[item["approver_role"]])
    product.evaluate("go('ws')")
    # The page reads the system every 10 seconds.
    product.locator(f"#real-ws [data-decide='{approval_id}'] button", has_text="核准").click(timeout=60_000)
    expect(product.locator("#modal button.g")).to_be_enabled(timeout=30_000)  # the AI's reason has been read
    reason = product.locator("#modal [data-sec=why]").inner_text()
    assert CHINESE.search(reason) and not ENGLISH_SENTENCE.search(reason), (approval_id, reason)
    assert reason not in ("沒有紀錄", "暫時讀不到"), (approval_id, reason)
    product.locator("#modal button.g").click()
    product.wait_for_selector("#modal [role=status]:has-text('已核准')", timeout=30_000)
    product.evaluate("closeM()")


def _state(service: ConsoleService) -> dict:
    status, state = _request(service, "GET", "/demo/state")
    assert status == 200, state
    return state


def _start(service: ConsoleService, operator: Page, key: str) -> str | None:
    """Press the script button of one case on the operator console if the console accepts it now; the new case's id.

    The one refusal expected here: a purchase while the one before it has not passed its budget step.
    """
    [mode] = [c["modes"]["script"] for c in _state(service)["catalog"] if c["case"] == key]
    if not mode["startable"]:
        assert "預算步驟還沒完成" in mode["reason"], (key, mode)
        return None
    with operator.expect_response("**/demo/cases", timeout=STAGE_TIMEOUT * 1000) as answered:
        operator.click(f"button[data-case={key}][data-mode=script]")  # waits for the page to enable the button
    answer = answered.value.json()
    assert answered.value.status == 200, (key, answer)
    return answer["case_id"]


def _run_together(service: ConsoleService, operator: Page, product: Page, pressed: dict[str, str]) -> dict[str, str]:
    """Start the cases in the table's order, each as soon as it is accepted, then approve on the product screen whatever
    any of them waits for, until all are done; the case ids by key.

    While a case is still to be started, only P02 is approved (P12 is not accepted before P02's budget step is done),
    so no other case can end before the last one is started, however slow the machine.
    """
    to_start, started = list(CASES), {}
    seen, changed = None, time.monotonic()
    while True:
        if to_start and (case_id := _start(service, operator, to_start[0])):
            started[to_start.pop(0)] = case_id
            if not to_start:  # they run together: when the last one starts, none of the six before it has ended
                others = {c["case"]: c["state"] for c in _state(service)["cases"] if c["case_id"] != case_id}
                assert len(others) == len(CASES) - 1 and "done" not in others.values(), others
            continue  # the next one at once
        cases = _state(service)["cases"]
        assert not [c for c in cases if c["state"] in ("failed", "rejected", "expired", "stopped")], cases
        if not to_start and all(c["state"] == "done" for c in cases):
            return started
        progress = [(c["case"], c["state"], c["stage"], c["approval_id"]) for c in cases]
        if progress != seen:
            seen, changed = progress, time.monotonic()
        assert time.monotonic() - changed < STAGE_TIMEOUT, cases
        waiting = [c["approval_id"] for c in cases if c["state"] == "waiting" and c["approval_id"] not in pressed
                   and (not to_start or c["case"] == "P02")]
        if waiting:
            _approve(product, waiting[0])
            pressed[waiting[0]] = product.locator("#role").input_value()
        else:
            product.wait_for_timeout(200)  # then ask the console again


def _rows(query: str, *args: str) -> list[tuple]:
    with closing(erp_db.connect_readonly()) as connection:
        return [tuple(row) for row in connection.execute(query, args).fetchall()]


def _assert_end(key: str, case_id: str) -> None:
    """The end of the case as the tracker, the ERP and the gateway hold it."""
    tracker = LocalTrackerAdapter()
    case = tracker.get(case_id)
    exceptions = [(e["exception_type"], e["status"]) for e in tracker.search(type="exception", case_id=case_id)]
    actions = [(a["action_type"], a["state"]) for a in gateway_actions(case_id)]
    assert (case["status"] == "closed") == (key in CLOSED), (key, case["status"])
    assert exceptions == ([("suspected_fraud", "open")] if key == "P12" else []), (key, exceptions)
    assert not [a for a in actions if a[1] == "expired"], (key, actions)
    approvals = [i["status"] for i in tracker.search(type="approval", case_id=case_id)]
    assert approvals == ["approved"] * APPROVALS[key], (key, approvals)
    if key.startswith("S"):
        [(order_id, credit)] = _rows("SELECT id, credit_status FROM sales_orders WHERE case_id = ?", case_id)
        assert _rows("SELECT count(*) FROM shipments WHERE order_id = ?", order_id) == [(1,)], key
        assert ("shipment.release", "verified") in actions, (key, actions)
        if key == "S04":
            assert credit == "released" and ("credit.decide", "verified") in actions, (credit, actions)
        else:
            assert ("report.publish", "verified") in actions, (key, actions)
        return
    assert len(_rows("SELECT id FROM purchase_orders WHERE case_id = ?", case_id)) == 1, key
    payments = _rows("SELECT status FROM bank_payments WHERE case_id = ?", case_id)
    if key == "P12":
        assert payments == [] and _rows("SELECT count(*) FROM payment_proposals WHERE case_id = ?", case_id) == [(0,)]
        assert not [a for a in actions if a[0].startswith("supplier_payment.")], actions
    else:
        assert payments == [("confirmed",)], (key, payments)
        assert ("supplier_payment.execute", "verified") in actions, (key, actions)


def test_seven_script_cases_through_console_and_product_screen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data_dir: Path  # noqa: F811
) -> None:
    claude_trace = _no_claude(tmp_path / "bin", monkeypatch)
    with ConsoleService("demo", port=0).start() as service:
        base, token, since = f"http://127.0.0.1:{service.port}", service.demo_token, service.started_at

        def body(operator: Page) -> None:
            product = operator.context.new_page()
            problems = [_watch(operator), _watch(product)]  # each list is filled by its page's listeners
            operator.goto(f"{base}/console#demo={token}")
            product.goto(f"{base}/#demo={token}")
            pressed: dict[str, str] = {}
            started = _run_together(service, operator, product, pressed)
            assert sorted(started) == sorted(CASES)

            # Every approval item of the seven cases was pressed on the screen, by the role mapped to it.
            tracker = LocalTrackerAdapter()
            items = [i for case_id in started.values() for i in tracker.search(type="approval", case_id=case_id)]
            assert {i["id"]: i["status"] for i in items} == dict.fromkeys(pressed, "approved")
            log = (data_dir / "demo" / "pressed.jsonl").read_text(encoding="utf-8").splitlines()
            assert {r["item_id"]: r["pressed_by"] for r in map(json.loads, log)} == pressed

            for key, case_id in started.items():
                _assert_end(key, case_id)

            # All seven are still listed, and nothing was reset on the way.
            product.evaluate("go('txflow')")
            tabs = product.locator("[data-act=realTab]")
            expect(tabs).to_have_count(len(CASES), timeout=30_000)
            listed = tabs.evaluate_all("tabs => tabs.map(t => JSON.parse(t.dataset.args)[0])")
            assert sorted(listed) == sorted(started.values())
            assert service.started_at == since and not (data_dir.parent / "previous").exists()

            # What the supplier wrote on P12's forged invoice is readable in the drawer of that step.
            product.locator(f"[data-act=realTab][data-args*='{started['P12']}']").click()
            product.locator("#real-tx .st[data-args*='\"invoice_matching\"']").click()
            expect(product.locator("#drawer [data-sec=events] .ext")).to_have_text(FRAUD_NOTE, timeout=30_000)
            product.evaluate("ACT.closeD()")

            # The evidence chain of each case, as the trace page shows it.
            product.evaluate("go('trace')")
            for key, case_id in started.items():
                product.locator(f"#real-trace [data-case='{case_id}']").click(timeout=30_000)
                verdict = product.locator("#drawer [data-chain]").inner_text()
                complete = re.fullmatch(r"完整，(\d+) 筆", verdict)
                lines = (data_dir / "evidence" / f"{case_id}.jsonl").read_bytes().splitlines()
                assert complete and int(complete[1]) == len(lines) > 0, (key, verdict)
                product.evaluate("ACT.closeD()")

            # What the AI wrote: decisions, reviews, rationales and step notes of every case.
            for key, case_id in started.items():
                written = written_by_ai(case_id)
                assert any(written.values()), key
                assert not not_chinese(written), (key, not_chinese(written))
            assert not any(problems), "\n".join(p for page in problems for p in page)

        _in_browser(body)
    assert not claude_trace.exists(), claude_trace.read_text(encoding="utf-8")
