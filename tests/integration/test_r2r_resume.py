"""XAIOS-370 (D89): a period close held by a failed independent review goes on after a person resumed it.

The real dispatcher and MCP servers run; ``claude`` is the scripted agent of :mod:`r2r_flows`. It shows that the
dispatcher, the tracker and the gateway let the close go through, not that a real agent follows its prompt.
"""

from __future__ import annotations

from pathlib import Path

from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.evidence import chain
from fake_agent import tool
from r2r_agent import R2rAgent
from r2r_flows import (
    MAX_ROUNDS,
    _human_side,
    approval_items,
    dispatch_once,
    run_records,
)

HELD_STEP, NEXT_STEP = "gl_posting", "account_reconciliation"


def _case(agent: R2rAgent, case_id: str) -> dict:
    with agent.in_context():
        return LocalTrackerAdapter().get(case_id)


def _dispatch_until(work: Path, agent: R2rAgent, case_id: str, status: str) -> None:
    """Dispatcher rounds, with a person approving what appears, until the case has ``status``."""
    for _ in range(MAX_ROUNDS):
        dispatch_once(work)
        if _case(agent, case_id)["status"] == status:
            return
        for item in approval_items(agent, case_id):
            if item["status"] == "pending":
                agent.approve(item["id"], f"human:{item['approver_role']}")
    raise AssertionError(f"the case did not become {status}")


def test_a_resumed_close_is_verified_again_before_the_next_step(tmp_path: Path) -> None:
    """XAIOS-370 AC4."""
    agent = _human_side(tmp_path)
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()
    (tmp_path / f"fail_review_{HELD_STEP}").touch()
    _dispatch_until(tmp_path, agent, case_id, "on_hold")
    with agent.in_context():
        adapter = LocalTrackerAdapter()
        [held] = adapter.search(type="exception", case_id=case_id, status=["open"])
        assert held["exception_type"] == "verification_failed"
        assert NEXT_STEP not in {s["step_id"] for s in adapter.search(type="step", case_id=case_id)}
    assert not dispatch_once(tmp_path)

    for command in (("resolve-exception", held["id"], "--resolution", "the figures were checked"),
                    ("resume", case_id, "--reason", "review again")):  # fmt: skip
        done = tool(agent.env, "case", *command, "--as", "human:fin.mgr")
        assert done.returncode == 0, done.stderr
    before = len(run_records(tmp_path))
    _dispatch_until(tmp_path, agent, case_id, "closed")

    assert run_records(tmp_path)[before]["wake_reason"] == "case_resumed"
    with agent.in_context():
        records = chain.read(case_id)
        steps = LocalTrackerAdapter().search(type="step", case_id=case_id)
        [next_step] = [s for s in steps if s["step_id"] == NEXT_STEP]
    reviews = [(i, r["data"]["verdict"]) for i, r in enumerate(records)
               if r["kind"] == "independent_review" and r["step_id"] == HELD_STEP]  # fmt: skip
    assert [verdict for _, verdict in reviews] == ["fail", "pass"]
    opened = next(i for i, r in enumerate(records) if any(ref.get("id") == next_step["id"] for ref in r["refs"]))
    assert reviews[-1][0] < opened
