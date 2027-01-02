"""XAIOS-354: several script cases at once reach their ends; a protected approval queues the case it would invalidate.

Spec: docs/specs/ops-console.md sections 5.6 and 5.9. Real HTTP with the demo token, port 0, a temporary data directory,
no browser. One test per acceptance criterion (D45).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import closing
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import db as erp_db
from aios.adapters.erp.mock import sim_clock
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.console import ConsoleService
from aios.console.mcp_agent import McpAgent
from aios.console.sources import gateway_actions
from test_demo_operator_console import (
    STAGE_TIMEOUT,
    _request,
    _start,
    data_dir,  # noqa: F401  (fixture)
)

CASES = ("S01", "S01C", "S03", "S04", "P01", "P02", "P12")  # the order of the table in section 5.6
CLOSED = ("S01", "S01C", "S03", "P01", "P02")
APPROVALS = {"S01": 3, "S01C": 4, "S03": 3, "S04": 1, "P01": 1, "P02": 4, "P12": 0}


@pytest.fixture
def later_data(data_dir: Path, tmp_path: Path) -> Path:  # noqa: F811
    """A new demo data directory 21 days after the seed's start date. The console did not create it, so its start leaves
    the simulated clock alone (spec section 5.17)."""
    logs = tmp_path / "setup"
    logs.mkdir()
    agent = McpAgent(logs, data_root=data_dir.parent)
    agent.reset_erp()
    agent.advance_clock(21)
    return data_dir


def _cases(service: ConsoleService) -> dict[str, dict[str, Any]]:
    """The opened cases by catalog key; none may have ended badly, except by the rejection a test makes."""
    status, state = _request(service, "GET", "/demo/state")
    assert status == 200, state
    for case in state["cases"]:
        assert case["state"] not in ("failed", "expired", "stopped"), case
    return {case["case"]: case for case in state["cases"]}


def _until(service: ConsoleService, key: str, reached: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    deadline = time.monotonic() + STAGE_TIMEOUT
    while time.monotonic() < deadline:
        case = _cases(service)[key]
        if reached(case):
            return case
        time.sleep(0.2)
    raise AssertionError(f"{key} did not get there: {_cases(service)[key]}")


def _opened(service: ConsoleService, key: str) -> str:
    status, answer = _start(service, key)
    assert status == 200, (key, answer)
    return answer["case_id"]


def _decide(service: ConsoleService, approval_id: str, decision: str = "approved") -> None:
    status, answer = _request(service, "POST", f"/demo/approvals/{approval_id}/decision",
                              {"decision": decision, "pressed_by": "CFO"})
    assert status == 200, answer


def _approve_until_done(service: ConsoleService, keys: tuple[str, ...], waiting_to_start: list[str]) -> None:
    """Approve whatever any case waits for and open the cases still to be opened as soon as they are accepted."""
    approved: set[str] = set()
    seen, changed = None, time.monotonic()
    while True:
        if waiting_to_start:
            status, answer = _start(service, waiting_to_start[0])
            assert status in (200, 409), (waiting_to_start[0], answer)
            if status == 200:
                waiting_to_start.pop(0)
            else:  # the only refusal expected: the purchase before it has not passed its budget step
                assert "預算步驟還沒完成" in answer["reason"], answer
        cases = _cases(service)
        assert not [c for c in cases.values() if c["state"] == "rejected" and c["case"] in keys], cases
        if not waiting_to_start and all(cases[key]["state"] == "done" for key in keys):
            return
        for case in cases.values():
            if case["case"] in keys and case["state"] == "waiting" and case["approval_id"] not in approved:
                _decide(service, case["approval_id"])
                approved.add(case["approval_id"])
        progress = [(c["case"], c["state"], c["stage"]) for c in cases.values()]
        if progress != seen:
            seen, changed = progress, time.monotonic()
        assert time.monotonic() - changed < STAGE_TIMEOUT, cases
        time.sleep(0.2)


def _rows(query: str, *args: str) -> list[tuple[Any, ...]]:
    with closing(erp_db.connect_readonly()) as connection:
        return [tuple(row) for row in connection.execute(query, args).fetchall()]


def _assert_end(key: str, case_id: str) -> None:
    """The end of the case (spec section 5.6) as the tracker, the ERP and the gateway hold it."""
    tracker = LocalTrackerAdapter()
    case = tracker.get(case_id)
    exceptions = [(e["exception_type"], e["status"]) for e in tracker.search(type="exception", case_id=case_id)]
    actions = [(a["action_type"], a["state"]) for a in gateway_actions(case_id)]
    assert (case["status"] == "closed") == (key in CLOSED), (key, case["status"])
    assert exceptions == ([("suspected_fraud", "open")] if key == "P12" else []), (key, exceptions)
    assert not [a for a in actions if a[1] == "expired"], (key, actions)
    approvals = [i["status"] for i in tracker.search(type="approval", case_id=case_id)]
    assert approvals == ["approved"] * APPROVALS[key], (key, approvals)
    if key == "S04":
        [(order_id, credit)] = _rows("SELECT id, credit_status FROM sales_orders WHERE case_id = ?", case_id)
        assert credit == "released" and _rows("SELECT count(*) FROM shipments WHERE order_id = ?", order_id) == [(1,)]
    elif key.startswith("S"):
        assert ("report.publish", "verified") in actions, (key, actions)
    elif key == "P12":
        assert _rows("SELECT status FROM bank_payments WHERE case_id = ?", case_id) == []
    else:
        assert _rows("SELECT status FROM bank_payments WHERE case_id = ?", case_id) == [("confirmed",)], key


def test_seven_cases_started_together_reach_their_ends(later_data: Path) -> None:
    with ConsoleService("demo", port=0).start() as service:
        for key in ("S01", "S01C", "S03", "S04", "P01"):
            _opened(service, key)
        _approve_until_done(service, CASES, ["P02", "P12"])
        started = {key: case["case_id"] for key, case in _cases(service).items()}
        assert sorted(started) == sorted(CASES)
        for key, case_id in started.items():
            _assert_end(key, case_id)


def test_a_protected_approval_queues_the_other_case(later_data: Path) -> None:
    with ConsoleService("demo", port=0).start() as service:
        tracker = LocalTrackerAdapter()
        purchase = _opened(service, "P02")
        budget = _until(service, "P02", lambda c: c["state"] == "waiting")
        before = sim_clock.ErpClock().now()

        order = _opened(service, "S01")
        queued = _until(service, "S01", lambda c: c["state"] in ("queued", "waiting"))
        assert queued["state"] == "queued", queued
        assert "P02" in queued["note"] and "預算核准" in queued["note"] and purchase in queued["note"], queued
        assert queued["approval_id"] is None and sim_clock.ErpClock().now() == before
        assert tracker.search(type="approval", case_id=order) == []
        session = service._demo_session
        with session.outside.clock_turn() as turn:  # the clock step of a real-agent case waits for the same approval
            assert turn == (False, queued["note"])

        _decide(service, budget["approval_id"], "rejected")
        invoice = _until(service, "S01", lambda c: c["state"] == "waiting")
        assert "開立發票" in invoice["note"], invoice

        _opened(service, "S01C")
        contract = _until(service, "S01C", lambda c: c["state"] == "waiting")
        assert "合約" in contract["note"], contract
        _decide(service, contract["approval_id"])
        queued = _until(service, "S01C", lambda c: c["state"] == "queued"
                        or (c["state"] == "waiting" and c["approval_id"] != contract["approval_id"]))
        assert queued["state"] == "queued", queued
        assert "S01" in queued["note"] and "開立發票" in queued["note"] and order in queued["note"], queued

        _approve_until_done(service, ("S01", "S01C"), [])
        months = []
        for key in ("S01", "S01C"):
            case_id = _cases(service)[key]["case_id"]
            assert tracker.get(case_id)["status"] == "closed", key
            [(issued_at,)] = _rows("SELECT issued_at FROM invoices WHERE case_id = ?", case_id)
            months.append(date.fromisoformat(issued_at[:10]).strftime("%Y-%m"))
        assert months[0] < months[1], months
        with session.outside.clock_turn() as turn:
            assert turn == (True, None)
