"""Case close checks every step's evidence completeness (XAIOS-251, D64).

The process is the real o2c reduced to two steps, ``inquiry`` and ``contract`` (which may be
skipped), so the evidence to build stays small; the rules, the completeness check and the chain
are the real ones. Data lives in ``tmp_path``; the gateway has no action requests.
"""

from __future__ import annotations

import json

import pytest
from aios.common.config import load_for_service
from aios.common.context import get_context
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.evidence.sources import StepSource
from aios.tracker.rules import TrackerRules
from test_tracker_rules import (
    BOSS,
    TENANT,
    env,  # noqa: F401 - fixture
)

AGENT = {"type": "agent", "id": "o2c-sales"}
SKIP_FACT = "case.quote.amount_twd"


class NoActions:
    """A gateway that knows no action request."""

    def requests_for_step_item(self, step_item_id):
        return []

    def get_request(self, action_id):
        return None


class UnreadableActions(NoActions):
    def requests_for_step_item(self, step_item_id):
        raise OSError("gateway store unreadable")


@pytest.fixture
def t(env):  # noqa: F811
    config = load_for_service()
    o2c = config.processes["o2c"]
    reduced = {**config.processes, "o2c": {**o2c, "steps": {k: o2c["steps"][k] for k in ("inquiry", "contract")}}}

    def rules(sources="wired"):
        wired = (StepSource(env.adapter), NoActions()) if sources == "wired" else sources
        return TrackerRules(env.adapter, roster=config.roster, processes=reduced, evidence_sources=wired)

    env.rules_for = rules
    env.rules = rules()
    return env


def put_step(t, step_id, skipped=False, call=True):
    """A finished step and its records; returns the ``tool_call`` data of those records (R5)."""
    fields = {"status": "cancelled", "outcome": "skipped"} if skipped else {"status": "done"}
    item_id = t.step(step_id, **fields)
    done = {"to_status": "cancelled", "outcome": "skipped"} if skipped else {"to_status": "done"}
    changes = [] if skipped else [("claim_item", "claim", {})]
    changes.append(("transition_item", "finish", done))
    calls = []
    for operation, summary, data in changes:
        data = {**data, "operation": operation, "item_id": item_id}
        chain.append(t.case_id, "work_item_change", AGENT, summary, data, step_id=step_id)
        calls.append({"tool_name": f"mcp__tracker__{operation}", "keys": {"item_id": item_id}})
    if call:
        for data in calls:
            chain.append(t.case_id, "tool_call", AGENT, "call", data, step_id=step_id)
    return calls


def decide(t, step_id, refs=None):
    chain.append(t.case_id, "decision", AGENT, "decided", {"data_refs": refs or []}, step_id=step_id)


def close(t, rules=None):
    version = t.adapter.get(t.case_id)["version"]
    return (rules or t.rules).set_case_status(BOSS, "run-arg", t.case_id, "closed", version, note="done")


def refuse(t, rules=None, *needles):
    version = t.adapter.get(t.case_id)["version"]
    with pytest.raises(ToolError) as caught:
        close(t, rules)
    assert caught.value.code == "OPEN_ITEMS_REMAIN"
    assert t.adapter.get(t.case_id)["status"] == "open" and t.adapter.get(t.case_id)["version"] == version
    for needle in needles:
        assert needle in str(caught.value)


def complete_case(t, calls=True):
    made = put_step(t, "inquiry", call=calls)
    decide(t, "inquiry")
    made += put_step(t, "contract", skipped=True, call=calls)
    decide(t, "contract", [SKIP_FACT])
    return made


def test_close_refused_when_a_step_lacks_evidence(t):
    put_step(t, "inquiry")  # no decision record: R2
    put_step(t, "contract", skipped=True)
    decide(t, "contract", [SKIP_FACT])
    refuse(t, None, "step inquiry", "R2")


def test_close_succeeds_when_all_steps_complete(t):
    complete_case(t)
    assert close(t)["case"]["status"] == "closed"


def test_close_counts_unflushed_spool_tool_calls(t):
    calls = complete_case(t, calls=False)  # no tool_call on the chain yet: the tracker-written records have no R5 match
    refuse(t, None, "R5")
    # The tool_calls are still in the current run's spool; closing folds them into the chain first.
    spooled = [
        {
            "ts": "2026-01-01T00:00:00+00:00", "tenant_id": TENANT, "case_id": t.case_id, "run_id": "run-ctx",
            "actor": {"type": "agent", "id": "o2c-sales", "session_id": None}, "kind": "tool_call",
            "summary": "call", "data": data,
        }
        for data in calls
    ]
    spool_dir = get_context().data_dir / "spool"
    spool_dir.mkdir(parents=True)
    (spool_dir / "run-ctx.jsonl").write_text("".join(json.dumps(line) + "\n" for line in spooled), encoding="utf-8")
    assert close(t)["case"]["status"] == "closed"


def test_close_refused_when_skipped_step_has_no_fact_decision(t):
    put_step(t, "inquiry")
    decide(t, "inquiry")
    put_step(t, "contract", skipped=True)
    decide(t, "contract")  # a decision, but it cites no skip_when fact
    refuse(t, None, "step contract", "R7")


def test_close_fails_closed_when_check_cannot_run(t):
    complete_case(t)
    refuse(t, t.rules_for(None))  # sources not wired
    refuse(t, t.rules_for((StepSource(t.adapter), UnreadableActions())), "OSError")  # source cannot be read
    path = chain._chain_path(t.case_id)
    path.write_text(path.read_text(encoding="utf-8").replace('"finish"', '"tampered"', 1), encoding="utf-8")
    refuse(t, None, "CHAIN")  # chain broken
