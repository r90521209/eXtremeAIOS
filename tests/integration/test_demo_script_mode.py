"""XAIOS-316: the O2C demo script mode stops at every approval point (D4-4a, docs/specs/ops-console.md 5.6, 5.8).

Four scripted cases run one after the other in ONE data directory (the ERP is never reset, so the cases accumulate).
At every approval point the case must stand still while the approval item is pending (the runner's polling and
``nudge()`` change nothing, and a decision of someone who does not hold the required role does not move it either);
a role holder decides with ``aios.tools.approve.record_decision`` and only then does the case go on.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common.config import load_for_service
from aios.console.mcp_agent import REPO, TENANT, McpAgent
from aios.console.script_mode import POLL_SECONDS, CaseStatus, ScriptRunner
from aios.console.scripts import SCRIPTS
from aios.tools.approve import record_decision

STAGE_TIMEOUT = 420  # seconds a case may need to reach its next approval point or its end
HUMAN_USERS = REPO / "config" / "tenants" / TENANT / "adapters" / "work-tracker.local.yaml"
# How many people the policy asks in each case (the order of the specification table).
APPROVALS = {"S01": 3, "S01C": 4, "S03": 3, "S04": 1}


def holder_of(role: str) -> str:
    """The simulated user that holds ``role`` (work-tracker adapter ``human_users``)."""
    users = yaml.safe_load(HUMAN_USERS.read_text(encoding="utf-8"))["identities"]["human_users"]
    return next(user["id"] for user in users if role in user["roles"])


def non_holder_of(role: str) -> str:
    """A simulated user that does NOT hold ``role``."""
    users = yaml.safe_load(HUMAN_USERS.read_text(encoding="utf-8"))["identities"]["human_users"]
    return next(user["id"] for user in users if role not in user["roles"])


def erp_rows(agent: McpAgent) -> dict[str, list[str]]:
    """Every row of every ERP table (read-only)."""
    database = agent.data_root / TENANT / "erp.sqlite"
    dump: dict[str, list[str]] = {}
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as con:
        for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name").fetchall():
            dump[table] = sorted(repr(row) for row in con.execute(f'SELECT * FROM "{table}"').fetchall())
    return dump


def erp_query(agent: McpAgent, query: str, *args: Any) -> list[tuple[Any, ...]]:
    database = agent.data_root / TENANT / "erp.sqlite"
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as con:
        return con.execute(query, args).fetchall()


def until(runner: ScriptRunner, case_id: str, states: tuple[str, ...]) -> CaseStatus:
    """Wait until the case is in one of ``states``; a failed case fails the test with its error."""
    deadline = time.monotonic() + STAGE_TIMEOUT
    while time.monotonic() < deadline:
        status = runner.status(case_id)
        assert status.state != "failed", status.error
        if status.state in states:
            return status
        time.sleep(0.2)
    raise AssertionError(f"{case_id} did not reach {states}: {runner.status(case_id)}")


def test_o2c_script_cases_wait_at_every_approval_and_reach_their_end(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    runner = ScriptRunner(tmp_path / "data", tmp_path / "logs", SCRIPTS)
    request.addfinalizer(runner.close)  # also when an assertion fails: no server process is left behind
    agent = McpAgent(tmp_path / "observer", data_root=tmp_path / "data")
    (tmp_path / "observer").mkdir()
    runner.prepare()

    def item(item_id: str) -> dict[str, Any]:
        """The tracker item as stored (a decision is shown as the store holds it)."""
        with agent.in_context():
            return LocalTrackerAdapter().get(item_id)

    def decide(approval_id: str, decider: str) -> None:
        """A person decides: ``record_decision``, the code of ``python -m aios.tools.approve``."""
        with agent.in_context():
            record_decision(LocalTrackerAdapter(), approval_id, decider, "approved", "核准（測試）",
                            roster=frozenset(load_for_service().roster))

    def required_role(approval_id: str) -> str:
        return str(item(approval_id)["approver_role"])

    # A decision of someone who does not hold the required role (an agent that wrote the store itself) does not move a
    # case. It leaves that approval item undecidable, so a separate S04 case carries it and stays at its approval point.
    decoy = runner.start("S04")
    decoy_wait = until(runner, decoy, ("waiting",))
    assert decoy_wait.approval_id is not None
    decide(decoy_wait.approval_id, non_holder_of(required_role(decoy_wait.approval_id)))
    before_decoy = erp_rows(agent)
    runner.nudge()
    time.sleep(POLL_SECONDS * 4)
    assert runner.status(decoy).state == "waiting", "a decision without the required role moved the case"
    assert erp_rows(agent) == before_decoy

    [(decoy_order,)] = erp_query(agent, "SELECT id FROM sales_orders WHERE case_id = ?", decoy)
    orders: dict[str, str] = {"decoy": decoy_order}
    for key in ("S01", "S01C", "S03", "S04"):
        case_id = runner.start(key)
        asked: list[str] = []
        while True:
            status = until(runner, case_id, ("waiting", "done"))
            if status.state == "done":
                break
            approval_id = status.approval_id
            assert approval_id is not None
            if approval_id in asked:  # decided a moment ago; the runner has not started the next stage yet
                time.sleep(0.2)
                continue
            asked.append(approval_id)
            # The case stands still: the approval is pending, nothing is written to the ERP, a nudge decides nothing.
            assert item(approval_id)["status"] == "pending"
            assert item(case_id)["facts"]["handler"] == "script"
            standing = erp_rows(agent)
            runner.nudge()
            time.sleep(POLL_SECONDS * 4)
            assert runner.status(case_id).state == "waiting" and runner.status(case_id).approval_id == approval_id
            assert erp_rows(agent) == standing
            decide(approval_id, holder_of(required_role(approval_id)))
            runner.nudge()
        assert len(asked) == APPROVALS[key], (key, asked)
        [(order_id,)] = erp_query(agent, "SELECT id FROM sales_orders WHERE case_id = ?", case_id)
        orders[key] = order_id
        finished = item(case_id)
        assert finished["facts"]["handler"] == "script"
        if key == "S04":
            assert erp_query(agent, "SELECT credit_status FROM sales_orders WHERE id = ?", order_id) == [("released",)]
            assert erp_query(agent, "SELECT count(*) FROM shipments WHERE order_id = ?", order_id) == [(1,)]
        else:
            assert finished["status"] == "closed", (key, finished["status"])

    # The cases accumulated: every order is still in the ERP after the later cases ran.
    assert sorted(r[0] for r in erp_query(agent, "SELECT id FROM sales_orders")) == sorted(orders.values())
