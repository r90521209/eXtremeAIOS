"""``Gateway.submit_action``: re-validation, expiry and the auto-approval path (XAIOS-116, gateway.md section 3).

Records come from the real ``simulate_action`` (test-double action module and ERP of
``test_gateway_simulate``); the tracker is the local adapter with the real ``TrackerRules`` behind
``link_action``. Configuration is the repository's; tracker, evidence and store live in ``tmp_path``.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Sequence
from typing import Any

import pytest
import test_gateway_simulate as _sim
from aios.common import context
from aios.common.errors import ToolError
from aios.evidence import chain, completeness
from aios.evidence.completeness import ActionRequest, StepItem
from aios.tracker.rules import TrackerRules
from test_gateway_simulate import ACTION, SALES

env = _sim.env  # fixture of the simulate tests, re-exported
RATIONALE = "the customer asked for it"
AGENT_RUN = "run-ctx"  # the run of the calling agent; also the run context of the evidence


class SubmitTracker:
    """The tracker as the gateway sees it: ``get_item`` and the real ``link_action``."""

    def __init__(self, adapter: Any, rules: TrackerRules) -> None:
        self.adapter = adapter
        self.rules = rules
        self.failure: Exception | None = None
        self.link_failure: Exception | None = None
        self.link_run_override: str | None = None
        self.link_calls: list[tuple[str, str, str]] = []
        self.approval_calls: list[tuple[Any, ...]] = []
        self.hold_calls: list[tuple[str, str, str]] = []
        self.approval_failure: Exception | None = None
        self.hold_failure: Exception | None = None
        self.approval_delay = 0.0  # seconds a create takes: widens a race window
        self.after_approval: Any = None  # called after create_approval returned
        self.after_link: Any = None  # called after the link returned

    def get_item(self, item_id: str) -> dict[str, Any]:
        if self.failure is not None:
            raise self.failure
        return {"item": self.adapter.get(item_id), "comments": []}

    def link_action(self, step_item_id: str, action_id: str, run_id: str) -> Any:
        self.link_calls.append((step_item_id, action_id, run_id))
        if self.link_failure is not None:
            raise self.link_failure
        result = self.rules.link_action(step_item_id, action_id, self.link_run_override or run_id)
        if self.after_link is not None:
            self.after_link()
        return result

    def create_approval(self, *args: Any) -> Any:
        self.approval_calls.append(args)
        if self.approval_failure is not None:
            raise self.approval_failure
        if self.approval_delay:
            time.sleep(self.approval_delay)
        result = self.rules.create_approval(*args)
        if self.after_approval is not None:
            self.after_approval()
        return result

    def decider_holds_role(self, decider: Any, role: Any) -> bool:
        return self.rules.decider_holds_role(decider, role)

    def await_approval(self, step_item_id: str, action_id: str, run_id: str) -> Any:
        self.hold_calls.append((step_item_id, action_id, run_id))
        if self.hold_failure is not None:
            raise self.hold_failure
        return self.rules.await_approval(step_item_id, action_id, run_id)

    def expire_approval(self, action_id: str, run_id: str) -> Any:
        return self.rules.expire_approval(action_id, run_id)


class S:
    """The simulate environment plus helpers for submitting."""

    def __init__(self, base: _sim.Env) -> None:
        self.base = base
        self.gateway = base.gateway
        self.double, self.erp, self.adapter = base.double, base.erp, base.adapter
        self.tracker = SubmitTracker(
            base.adapter, TrackerRules(base.adapter, roster=base.gateway.roster, processes=base.gateway.config.processes)
        )
        self.gateway.tracker = self.tracker
        self.case_id, self.step_id = base.case_id, base.step_id
        self.data_dir = base.data_dir

    def simulate(self, **changes: Any) -> str:
        result = self.base.simulate(**changes)
        assert result["state"] == "simulated", result
        return result["action_id"]

    def args(self, action_id: str, **changes: Any) -> dict[str, Any]:
        return {"actor": SALES, "run_id": AGENT_RUN, "action_id": action_id, "rationale": RATIONALE, **changes}

    def submit(self, action_id: str, **changes: Any) -> dict[str, Any]:
        return self.gateway.submit_action(**self.args(action_id, **changes))


    def history(self, action_id: str) -> list[tuple[str | None, str]]:
        return [(h["from_state"], h["to_state"]) for h in self.gateway.store.history(action_id)]

    def record(self, action_id: str) -> dict[str, Any]:
        return self.gateway.store.get(action_id)

    def linked(self) -> list[str]:
        return list(self.adapter.get(self.step_id)["action_ids"] or [])

    def evidence(self, *kinds: str) -> list[dict[str, Any]]:
        return chain.read(self.case_id, kinds=list(kinds) or None)

    def snapshot(self) -> Any:
        db = sqlite3.connect(self.data_dir / "gateway" / "actions.sqlite")
        try:
            tables = (db.execute("SELECT * FROM action_requests ORDER BY rowid").fetchall(),
                      db.execute("SELECT * FROM state_history ORDER BY seq").fetchall())
        finally:
            db.close()
        return tables, chain.read(self.case_id), self.adapter.get(self.step_id)

    def facts(self, **facts: Any) -> None:
        self.adapter.set_facts(self.case_id, facts, self.adapter.get(self.case_id)["version"])

    def fails(self, action_id: str, code: str, **changes: Any) -> ToolError:
        with pytest.raises(ToolError) as caught:
            self.submit(action_id, **changes)
        assert caught.value.code == code, caught.value
        return caught.value

    def downgrade(self, level: int) -> None:
        state = self.data_dir / "gateway"
        state.mkdir(parents=True, exist_ok=True)
        (state / "autonomy_state.json").write_text(json.dumps({ACTION: level}), encoding="utf-8", newline="")


@pytest.fixture
def sub(env: _sim.Env) -> S:
    return S(env)


# --- the legal path -------------------------------------------------------------------------
def test_auto_approval(sub):
    action_id = sub.simulate()
    assert sub.submit(action_id) == {"action_id": action_id, "state": "approved"}
    record = sub.record(action_id)
    version = sub.gateway.approvals["policy_version"]
    assert record["state"] == "approved"
    approval = record["approval"]
    assert approval["decision"] == "auto_by_policy" and approval["item_id"] is None
    assert approval["decided_by"] == f"policy:{version}"
    assert context.get_context().tenant and approval["decided_at"].endswith("+00:00")
    assert sub.linked() == [action_id]
    assert sub.history(action_id) == [(None, "simulated"), ("simulated", "approved")]
    (evidence,) = sub.evidence("approval")
    assert evidence["action_id"] == action_id and evidence["step_id"] == "quote"
    assert evidence["data"] == {
        "decision": "auto_by_policy", "gate_mode": "conditional", "policy_version": version, "autonomy_level": 3,
        "action_type": ACTION, "run_id": AGENT_RUN, "rationale": RATIONALE}
    assert sub.erp.previews and len(sub.erp.previews) == 1  # preview ran at simulation only
    assert chain.verify(sub.case_id).ok


def test_d74_ac2_a_closed_case_cannot_submit_but_an_on_hold_case_can(sub):
    from test_gateway_submit_action_human import (  # late: that module imports this one
        approvals,
        needs_person,
    )

    auto = sub.simulate()
    action_id = needs_person(sub)  # the gate asks for a person: a pass here would create an approval item
    version = sub.adapter.get(sub.case_id)["version"]
    sub.adapter.transition(sub.case_id, "closed", version)
    before = sub.snapshot()
    error = sub.fails(action_id, "INVALID_STATUS")
    assert approvals(sub) == [] and sub.tracker.approval_calls == [] and sub.record(action_id)["state"] == "simulated"
    (denial,) = sub.evidence("guard_denial")
    assert (denial["data"]["rule"], denial["data"]["case_status"]) == ("case_status", "closed") and error.code
    assert sub.snapshot()[0] == before[0] and sub.snapshot()[2] == before[2]
    sub.adapter.transition(sub.case_id, "on_hold", sub.adapter.get(sub.case_id)["version"])
    sub.double.derived = dict(_sim.SMALL)  # the person-needing facts no longer apply to the auto action
    assert sub.submit(auto)["state"] == "approved"


# --- completeness -------------------------------------------------------------------------------------
class _Steps:
    def __init__(self, s: S) -> None:
        self.s = s

    def process_id(self, case_id: str) -> str | None:
        return "o2c"

    def step_item(self, case_id: str, step_id: str) -> StepItem | None:
        item = self.s.adapter.get(self.s.step_id)
        return StepItem(item["id"], item["status"], item.get("outcome"), tuple(item["action_ids"] or ()))


class _Actions:
    def __init__(self, s: S) -> None:
        self.s = s

    def requests_for_step_item(self, step_item_id: str) -> Sequence[ActionRequest]:
        return [
            ActionRequest(r["action_id"], r["action_type"], r["state"], r["step_item_id"])
            for r in self.s.gateway.store.list_for_case(self.s.case_id, [ACTION])
            if r["step_item_id"] == step_item_id
        ]

    def get_request(self, action_id: str) -> ActionRequest | None:
        r = self.s.record(action_id)
        return ActionRequest(r["action_id"], r["action_type"], r["state"], r["step_item_id"])


def _tool_call(s: S, name: str) -> None:
    chain.append(s.case_id, "tool_call", {"type": "agent", "id": SALES}, name, data={"tool_name": name})


# --- records stored as blobs (XAIOS-297) --------------------------------------------------------------
LONG = "x" * (chain.BLOB_THRESHOLD_BYTES + 1)


def _blob_of(s: S, record: dict[str, Any]) -> Any:
    """The blob file of a record; fails if the record was stored inline."""
    return s.data_dir / "evidence" / "blobs" / record["data"]["_blob"]["sha256"]


def test_a_long_rationale_is_still_read_as_an_approval(sub, monkeypatch):
    action_id = sub.simulate()
    answer = sub.submit(action_id, rationale=LONG)
    keys = {"step_item_id": sub.step_id, "action_type": ACTION}
    for tool, args, response in (("simulate_action", keys, {"action_id": action_id}),
                                 ("submit_action", {"action_id": action_id}, {})):
        data = {"tool_name": f"mcp__gateway__{tool}", "keys": args, "response_keys": response}
        chain.append(sub.case_id, "tool_call", {"type": "agent", "id": SALES}, tool, data)
    (approval,) = sub.evidence("approval")
    blob = _blob_of(sub, approval)

    def check() -> Any:
        return completeness.check_step(
            sub.case_id, "quote", tracker=_Steps(sub), gateway=_Actions(sub), processes=sub.gateway.config.processes
        )

    assert not {"CHAIN", "R4", "R5"} & {rule for rule, _ in check().missing}
    assert sub.submit(action_id, rationale=LONG) == answer
    assert len(sub.evidence("approval")) == 1

    verify = chain.verify

    def removed_after_verification(case_id: str) -> Any:
        result = verify(case_id)
        blob.unlink()
        return result

    content = blob.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(chain, "verify", removed_after_verification)
        assert [rule for rule, _ in check().missing] == ["CHAIN"]
    altered = content.replace(b"auto_by_policy", b"auto_by_nobody")  # valid JSON of the same size
    assert altered != content
    for damage in (lambda: blob.write_bytes(altered), blob.unlink):
        damage()
        assert [rule for rule, _ in check().missing] == ["CHAIN"]
        sub.fails(action_id, "CHAIN_BROKEN", rationale=LONG)
        assert len(sub.evidence("approval")) == 1


def test_a_long_simulation_is_still_evidence_at_submit(sub, monkeypatch):
    action = sub.gateway.actions[ACTION]
    monkeypatch.setitem(action, "derived", [*action["derived"], "detail"])  # a derived value of any length
    sub.double.derived = {**sub.double.derived, "detail": LONG}
    action_id = sub.simulate()
    (simulation,) = sub.evidence("simulation")
    assert "_blob" in simulation["data"]
    assert sub.submit(action_id) == {"action_id": action_id, "state": "approved"}

    lost = sub.simulate(payload={**_sim.PAYLOAD, "valid_until": "2027-01-31"})
    _blob_of(sub, sub.evidence("simulation")[-1]).unlink()
    sub.fails(lost, "NOT_SIMULATED")
    assert sub.record(lost)["state"] == "expired"
    assert [r["action_id"] for r in sub.evidence("approval")] == [action_id]
