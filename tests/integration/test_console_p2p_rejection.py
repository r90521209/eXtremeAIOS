"""XAIOS-348: a rejected approval stops a scripted P2P case (docs/specs/ops-console.md section 5.9).

Real MCP servers and gateway, a temporary data directory, decisions through ``record_decision``. One test per
acceptance criterion; both cases run in one data directory.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common.config import load_for_service
from aios.console.mcp_agent import TENANT, McpAgent
from aios.console.script_mode import CaseStatus, ScriptRunner
from aios.console.scripts import SCRIPTS
from aios.tools.approve import record_decision

STAGE_TIMEOUT = 420  # seconds a case may need to reach its next approval point or its end


def _until(runner: ScriptRunner, case_id: str, states: tuple[str, ...]) -> CaseStatus:
    deadline = time.monotonic() + STAGE_TIMEOUT
    while time.monotonic() < deadline:
        status = runner.status(case_id)
        assert status.state != "failed", status.error
        if status.state in states:
            return status
        time.sleep(0.2)
    raise AssertionError(f"{case_id} did not reach {states}: {runner.status(case_id)}")


class Demo:
    def __init__(self, root: Path) -> None:
        self.data_root = root / "data"
        self.runner = ScriptRunner(self.data_root, root / "logs", SCRIPTS)
        (root / "reader").mkdir()
        self.reader = McpAgent(root / "reader", data_root=self.data_root)
        self.runner.prepare()

    def reject(self, case_id: str, decider: str, reason: str) -> str:
        """Wait for the case's approval point, reject it and wait for the case to end; the approval id."""
        approval_id = _until(self.runner, case_id, ("waiting",)).approval_id
        assert approval_id is not None
        with self.reader.in_context():
            record_decision(LocalTrackerAdapter(), approval_id, decider, "rejected", reason,
                            roster=frozenset(load_for_service().roster))
        self.runner.nudge()
        _until(self.runner, case_id, ("rejected",))
        return approval_id

    def read(self, case_id: str, step_id: str, approval_id: str) -> dict[str, Any]:
        """What the tracker, the gateway and the evidence hold about the rejected step."""

        async def body(a: McpAgent) -> dict[str, Any]:
            case = await a.ok("tracker", "get_case", {"case_id": case_id})
            [step] = [s for s in case["steps"] if s["step_id"] == step_id]
            approval = (await a.ok("tracker", "get_item", {"item_id": approval_id}))["item"]
            records, chain = await a.evidence(case_id)
            return {
                "case_status": case["case"]["status"],
                "step": step,
                "notes": (await a.ok("tracker", "get_item", {"item_id": step["id"]}))["comments"],
                "exceptions": [e["exception_type"] for e in case["open_exceptions"]],
                "action": (await a.ok("gateway", "get_action", {"action_id": approval["action_id"]}))["action"],
                "decisions": [r["summary"] for r in records if r["kind"] == "decision" and r["step_id"] == step_id],
                "chain": chain,
            }

        return self.reader.run(body)

    def erp(self, query: str, *args: Any) -> list[tuple[Any, ...]]:
        database = self.data_root / TENANT / "erp.sqlite"
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as con:
            return con.execute(query, args).fetchall()


@pytest.fixture(scope="module")
def demo(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Demo]:
    shared = Demo(tmp_path_factory.mktemp("p2p-rejection"))
    yield shared
    shared.runner.close()


def _assert_stopped(seen: dict[str, Any], reason: str) -> None:
    assert seen["action"]["state"] == "denied", seen["action"]
    assert (seen["step"]["status"], seen["step"]["outcome"]) == ("blocked", "rejected")
    assert reason in seen["notes"][-1]["body"]  # the full text, however long
    assert seen["case_status"] == "on_hold"
    assert seen["chain"]["ok"], seen["chain"]


@pytest.mark.xdist_group("p2p_rejection")
def test_rejected_payment_authorization_holds_the_case(demo: Demo) -> None:
    reason = "付款對象需要再確認"
    case_id = demo.runner.start("P01")
    approval_id = demo.reject(case_id, "human:fin.mgr", reason)
    seen = demo.read(case_id, "payment_approval", approval_id)
    _assert_stopped(seen, reason)
    assert seen["exceptions"] == ["approval_rejected"]
    assert f"核准人退回，原因：{reason}" in seen["decisions"]
    # The reasons the script gave for the authorization are Traditional Chinese.
    given = [s for s in seen["decisions"] if not s.startswith("核准人退回")]
    assert given and all(any("\u4e00" <= c <= "\u9fff" for c in s) for s in given), given
    assert demo.erp("SELECT authorized_by, authorized_at FROM payment_proposals WHERE case_id = ?",
                    case_id) == [(None, None)]
    assert demo.erp("SELECT count(*) FROM bank_payments WHERE case_id = ?", case_id) == [(0,)]


@pytest.mark.xdist_group("p2p_rejection")
def test_rejected_budget_opens_an_exception_and_commits_nothing(demo: Demo) -> None:
    reason = "本季預算已凍結" * 80  # longer than an evidence summary may be
    case_id = demo.runner.start("P02")
    approval_id = demo.reject(case_id, "human:budget.owner", reason)
    seen = demo.read(case_id, "budget_check", approval_id)
    [cut] = [s for s in seen["decisions"] if s.startswith("核准人退回")]
    assert len(cut) == 500 and cut.endswith("…（已截短，全文見核准單）")
    _assert_stopped(seen, reason)
    assert seen["exceptions"] == ["budget_exceeded"]
    assert demo.erp("SELECT count(*) FROM budget_commitments WHERE case_id = ?", case_id) == [(0,)]
