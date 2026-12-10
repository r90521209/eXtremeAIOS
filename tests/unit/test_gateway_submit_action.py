"""``Gateway.submit_action``: re-validation, expiry and the auto-approval path (XAIOS-116, gateway.md section 3).

Records come from the real ``simulate_action`` (test-double action module and ERP of
``test_gateway_simulate``); the tracker is the local adapter with the real ``TrackerRules`` behind
``link_action``. Configuration is the repository's; tracker, evidence and store live in ``tmp_path``.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
import test_gateway_simulate as _sim
from aios.common import context
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.evidence.completeness import ActionRequest, StepItem, check_step
from aios.gateway.actions import InvariantResult
from aios.tracker.rules import TrackerRules
from test_gateway_simulate import ACTION, INVARIANTS, SALES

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

    def await_approval(self, step_item_id: str, action_id: str, run_id: str) -> Any:
        self.hold_calls.append((step_item_id, action_id, run_id))
        if self.hold_failure is not None:
            raise self.hold_failure
        return self.rules.await_approval(step_item_id, action_id, run_id)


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

    def fails(self, action_id: str, code: str, **changes: Any) -> ToolError:
        with pytest.raises(ToolError) as caught:
            self.submit(action_id, **changes)
        assert caught.value.code == code, caught.value
        return caught.value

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

    def downgrade(self, level: int) -> None:
        state = self.data_dir / "gateway"
        state.mkdir(parents=True, exist_ok=True)
        (state / "autonomy_state.json").write_text(json.dumps({ACTION: level}), encoding="utf-8", newline="")

    def unchanged_after_failure(self, action_id: str, code: str, **changes: Any) -> None:
        before = self.snapshot()
        self.fails(action_id, code, **changes)
        after = self.snapshot()
        assert after[0] == before[0] and after[2] == before[2]  # records, history, step
        return after[1][len(before[1]):]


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


def test_the_gate_of_the_record_is_not_rewritten(sub):
    action_id = sub.simulate()
    gate = sub.record(action_id)["gate"]
    sub.submit(action_id)
    assert sub.record(action_id)["gate"] == gate


def test_the_link_gets_the_callers_run_id_unchanged(sub):
    action_id = sub.simulate()
    sub.submit(action_id, run_id="run-agent-7")
    assert sub.tracker.link_calls == [(sub.step_id, action_id, "run-agent-7")]
    (evidence,) = sub.evidence("approval")
    assert evidence["data"]["run_id"] == "run-agent-7"


# --- pre-check refusals pass unchanged --------------------------------------------------------
def test_a_precheck_refusal_comes_through_and_changes_nothing_else(sub):
    action_id = sub.simulate()
    sub.downgrade(1)
    new = sub.unchanged_after_failure(action_id, "AUTONOMY_LEVEL")
    assert [r["kind"] for r in new] == ["guard_denial"]


def test_another_actor_is_refused_even_for_an_approved_record(sub):
    action_id = sub.simulate()
    sub.submit(action_id)
    sub.fails(action_id, "ACTOR_MISMATCH", actor="o2c-sales-other")
    assert sub.history(action_id) == [(None, "simulated"), ("simulated", "approved")]


def test_a_record_without_simulation_evidence_is_not_simulated_and_not_revalidated(sub):
    record = {
        "action_id": "A-1", "tenant_id": "demo-tw-mfg", "case_id": sub.case_id, "step_item_id": sub.step_id,
        "action_type": ACTION, "actor": SALES, "run_id": "run-sim", "state": "simulated", "payload": {"k": 1},
        "payload_hash": "h" * 64, "policy_version": "v1", "created_at": _sim.NOW.isoformat(),
    }
    sub.gateway.store.create(record)
    sub.fails("A-1", "NOT_SIMULATED")
    assert sub.double.calls == []  # no re-validation
    assert sub.record("A-1")["state"] == "expired"  # the pre-check expires it in place (XAIOS-109)


def test_an_approved_record_of_another_source_stays_not_simulated(sub):
    action_id = sub.simulate()
    db = sqlite3.connect(sub.data_dir / "gateway" / "actions.sqlite")
    try:
        body = json.loads(db.execute("SELECT record FROM action_requests").fetchone()[0])
        body.update(state="approved", approval={"decision": "approved", "decided_by": "m", "decided_at": "x"})
        db.execute("UPDATE action_requests SET state='approved', record=?", (json.dumps(body),))
        db.commit()
    finally:
        db.close()
    sub.fails(action_id, "NOT_SIMULATED")
    assert sub.evidence("approval") == []


# --- re-validation: what changed ----------------------------------------------------------------
def _expired(sub: S, action_id: str, reason: str) -> None:
    err = sub.fails(action_id, "SIMULATION_EXPIRED")
    assert "simulate again" in str(err)
    assert sub.record(action_id)["state"] == "expired"
    assert sub.history(action_id) == [(None, "simulated"), ("simulated", "expired")]
    assert sub.evidence("approval") == []
    assert sub.linked() == []
    (expiry,) = [r for r in sub.evidence("simulation") if r["data"]["state"] == "expired"]
    assert reason in expiry["data"]["reason"]


def test_an_invariant_that_fails_now_expires_the_request(sub):
    action_id = sub.simulate()
    sub.double.results = [InvariantResult(n, n != "customer_active", "blocked") for n in INVARIANTS]
    _expired(sub, action_id, "invariant no longer holds at submit: customer_active")


def test_a_derived_value_that_changed_expires_the_request(sub):
    action_id = sub.simulate()
    sub.double.derived = {**_sim.SMALL, "amount_twd": Decimal(500001)}  # still below every threshold
    _expired(sub, action_id, "derived values changed")


def test_the_derived_comparison_is_exact_not_numeric_rounding(sub):
    sub.double.derived = {**_sim.SMALL, "margin_pct": Decimal("30.000")}
    action_id = sub.simulate()
    sub.double.derived = {**_sim.SMALL, "margin_pct": Decimal(30)}
    _expired(sub, action_id, "derived values changed")


def test_a_gate_result_that_changed_expires_the_request(sub):
    sub.base.gate(mode="conditional", approver_role="sales_manager",
                  when={"any": [{"fact": "case.risk", "op": "eq", "value": "high"}]})
    sub.facts(risk="low")
    action_id = sub.simulate()
    sub.facts(risk="high")
    _expired(sub, action_id, "approval point result changed")
    assert sub.record(action_id).get("approval") is None


def test_a_gate_that_differs_only_in_its_summary_expires_the_request(sub):
    sub.base.gate(mode="conditional", approver_role="sales_manager",
                  when={"any": [{"fact": "case.risk", "op": "eq", "value": "high"}]})
    action_id = sub.simulate()
    sub.base.gate(mode="conditional", approver_role="finance_manager",  # approval_required still false
                  when={"any": [{"fact": "case.risk", "op": "eq", "value": "high"}]})
    _expired(sub, action_id, "approval point result changed")


def test_a_runtime_downgrade_that_changes_the_gate_expires_the_request(sub, monkeypatch):
    grants = sub.gateway.autonomy["grants"]
    monkeypatch.setitem(grants, ACTION, {**grants[ACTION], "level": 4})
    sub.base.gate(mode="off", approver_role="sales_manager")
    action_id = sub.simulate()
    assert sub.record(action_id)["gate"]["mode"] == "off"
    sub.downgrade(2)
    _expired(sub, action_id, "approval point result changed")
    assert sub.record(action_id)["state"] != "approved"


def _at_level_4(sub, monkeypatch, **gate: Any) -> None:
    grants = sub.gateway.autonomy["grants"]
    monkeypatch.setitem(grants, ACTION, {**grants[ACTION], "level": 4})
    sub.base.gate(approver_role="sales_manager", **gate)


def test_a_changed_gate_mode_alone_expires_the_request(sub, monkeypatch):
    when = {"any": [{"fact": "case.risk", "op": "eq", "value": "high"}]}
    _at_level_4(sub, monkeypatch, mode="conditional", when=when)
    action_id = sub.simulate()
    sub.base.gate(mode="off", approver_role="sales_manager")  # still no approval needed, same level
    _expired(sub, action_id, "approval point result changed")


def test_a_changed_autonomy_level_alone_expires_the_request(sub, monkeypatch):
    when = {"any": [{"fact": "case.risk", "op": "eq", "value": "high"}]}
    _at_level_4(sub, monkeypatch, mode="conditional", when=when)
    action_id = sub.simulate()
    sub.downgrade(3)  # conditional is still allowed at level 3 and still needs nobody
    _expired(sub, action_id, "approval point result changed")


def test_other_matched_clauses_alone_expire_the_request_even_though_approval_stays_required(sub):
    sub.base.gate(mode="conditional", approver_role="sales_manager", when={"any": [
        {"fact": "case.risk", "op": "eq", "value": "high"}, {"fact": "case.flag", "op": "eq", "value": 1}]})
    sub.facts(risk="high", flag=1)
    action_id = sub.simulate()
    assert len(sub.record(action_id)["gate"]["matched_clauses"]) == 2
    sub.facts(risk="high", flag=0)
    _expired(sub, action_id, "approval point result changed")


def test_a_downgrade_to_level_1_is_autonomy_level_and_changes_nothing(sub):
    action_id = sub.simulate()
    sub.downgrade(1)
    sub.unchanged_after_failure(action_id, "AUTONOMY_LEVEL")
    assert sub.record(action_id)["state"] == "simulated"


def test_revalidation_does_not_run_preview_again(sub):
    action_id = sub.simulate()
    sub.submit(action_id)
    assert len(sub.erp.previews) == 1


# --- policy and external failures ---------------------------------------------------------------
def test_a_policy_that_cannot_be_evaluated_is_internal_error_and_changes_nothing(sub):
    sub.base.gate(mode="conditional", approver_role="sales_manager",
                  when={"any": [{"fact": "derived.amount_twd", "op": "gt", "value": 1}]})
    action_id = sub.simulate()
    sub.base.gate(mode="conditional", approver_role="sales_manager",
                  when={"any": [{"fact": "derived.amount_twd", "op": "gt", "value": "not a number"}]})
    new = sub.unchanged_after_failure(action_id, "INTERNAL_ERROR")
    assert [r["kind"] for r in new] == ["exception"]
    assert sub.record(action_id)["state"] == "simulated"
    assert sub.evidence("approval") == []


@pytest.mark.parametrize(
    ("where", "code"), [("derive", "ERP_UNAVAILABLE"), ("check", "TIMEOUT"), ("facts", "TRACKER_UNAVAILABLE")]
)
def test_an_external_failure_is_passed_on_and_the_record_stays_simulated(sub, where, code):
    action_id = sub.simulate()
    error = ToolError(code, "down")
    if where == "derive":
        sub.double.derive_error = error
    elif where == "check":
        sub.double.check_error = error
    else:
        original = sub.tracker.get_item
        calls = {"n": 0}

        def flaky(item_id: str) -> Any:
            calls["n"] += 1
            if item_id == sub.case_id:  # the case facts; the step reads of the pre-check go through
                raise error
            return original(item_id)

        sub.tracker.get_item = flaky  # type: ignore[method-assign]
    new = sub.unchanged_after_failure(action_id, code)
    assert new == []
    assert sub.record(action_id)["state"] == "simulated"


def test_an_unexpected_failure_is_internal_error_without_details(sub):
    action_id = sub.simulate()
    sub.double.derive_error = RuntimeError("secret /var/path")
    new = sub.unchanged_after_failure(action_id, "INTERNAL_ERROR")
    assert [r["kind"] for r in new] == ["exception"]
    err = sub.fails(action_id, "INTERNAL_ERROR")
    assert "secret" not in str(err)


# --- needs a person (flipped by XAIOS-117: it used to expect the fail-closed INTERNAL_ERROR of T06-4c) -----
def test_an_action_that_needs_approval_fails_closed_until_t06_4d(sub):
    """Name kept on purpose. T06-4d is here: the same record now becomes a pending approval, not INTERNAL_ERROR."""
    sub.double.derived = dict(_sim.BIG)
    result = sub.base.simulate()
    action_id = result["action_id"]
    assert result["approval_required"] is True
    answer = sub.submit(action_id)
    assert answer["state"] == "pending_approval" and answer["action_id"] == action_id
    record = sub.record(action_id)
    assert record["state"] == "pending_approval" and record["approval"] == {"item_id": answer["approval_item_id"]}
    assert sub.linked() == [action_id] and sub.adapter.get(sub.step_id)["status"] == "awaiting_approval"
    assert sub.evidence("approval") == []  # only a person's decision is an approval record


# --- retry windows ---------------------------------------------------------------------------------
def test_a_failed_link_changes_nothing_and_a_repeat_completes(sub):
    action_id = sub.simulate()
    sub.tracker.link_failure = ToolError("TRACKER_UNAVAILABLE", "down")
    sub.unchanged_after_failure(action_id, "TRACKER_UNAVAILABLE")
    assert sub.record(action_id)["state"] == "simulated"
    sub.tracker.link_failure = None
    assert sub.submit(action_id)["state"] == "approved"
    assert sub.linked() == [action_id]


def test_a_link_that_is_refused_is_internal_error_and_the_record_stays_simulated(sub):
    action_id = sub.simulate()
    sub.tracker.link_failure = ToolError("CONFLICT", "the step keeps changing")
    sub.fails(action_id, "INTERNAL_ERROR")
    assert sub.record(action_id)["state"] == "simulated" and sub.evidence("approval") == []


def test_a_failed_transition_leaves_a_linked_step_and_a_repeat_completes(sub, monkeypatch):
    action_id = sub.simulate()
    real = sub.gateway.store.transition

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(sub.gateway.store, "transition", broken)
    sub.fails(action_id, "INTERNAL_ERROR")
    assert sub.linked() == [action_id] and sub.record(action_id)["state"] == "simulated"
    monkeypatch.setattr(sub.gateway.store, "transition", real)
    assert sub.submit(action_id)["state"] == "approved"
    assert sub.linked() == [action_id] and len(sub.evidence("approval")) == 1


def test_evidence_failure_after_the_transition_returns_the_error_and_a_resubmit_completes(sub, monkeypatch):
    action_id = sub.simulate()
    real = chain.append

    def failing(case_id: str, kind: str, *args: Any, **kwargs: Any) -> str:
        if kind == "approval":
            raise ToolError("INTERNAL_ERROR", "evidence store is full")
        return real(case_id, kind, *args, **kwargs)

    monkeypatch.setattr(chain, "append", failing)
    err = sub.fails(action_id, "INTERNAL_ERROR")
    assert "evidence store is full" in str(err)
    assert sub.record(action_id)["state"] == "approved"
    assert sub.evidence("approval") == []
    monkeypatch.setattr(chain, "append", real)
    assert sub.submit(action_id) == {"action_id": action_id, "state": "approved"}
    (evidence,) = sub.evidence("approval")
    assert evidence["data"]["decision"] == "auto_by_policy"
    assert sub.history(action_id) == [(None, "simulated"), ("simulated", "approved")]


def test_a_non_tool_evidence_failure_is_internal_error_and_a_resubmit_completes(sub, monkeypatch):
    action_id = sub.simulate()
    real = chain.append

    def failing(case_id: str, kind: str, *args: Any, **kwargs: Any) -> str:
        if kind == "approval":
            raise OSError("disk full")
        return real(case_id, kind, *args, **kwargs)

    monkeypatch.setattr(chain, "append", failing)
    sub.fails(action_id, "INTERNAL_ERROR")
    monkeypatch.setattr(chain, "append", real)
    sub.submit(action_id)
    assert len(sub.evidence("approval")) == 1


# --- idempotent resubmit -----------------------------------------------------------------------------
def test_a_repeat_changes_and_writes_nothing(sub):
    action_id = sub.simulate()
    sub.submit(action_id)
    before = sub.snapshot()
    calls = len(sub.double.calls)
    sub.erp.previews.clear()
    assert sub.submit(action_id) == {"action_id": action_id, "state": "approved"}
    assert sub.snapshot() == before
    assert len(sub.double.calls) == calls  # not re-validated
    assert sub.linked() == [action_id] and len(sub.evidence("approval")) == 1


def test_a_repeat_after_a_long_time_is_still_idempotent(sub):
    action_id = sub.simulate()
    sub.submit(action_id)
    sub.base.clock.advance(timedelta(hours=3))
    assert sub.submit(action_id)["state"] == "approved"
    assert len(sub.evidence("approval")) == 1


def test_a_repeat_links_the_step_when_the_link_is_missing(sub):
    action_id = sub.simulate()
    sub.submit(action_id)
    version = sub.adapter.get(sub.step_id)["version"]
    sub.adapter.update(sub.step_id, {"action_ids": []}, version)
    assert sub.submit(action_id)["state"] == "approved"
    assert sub.linked() == [action_id]


# --- concurrency --------------------------------------------------------------------------------------
def test_two_concurrent_submits_leave_one_transition_and_one_evidence(sub):
    action_id = sub.simulate()
    barrier = threading.Barrier(2, timeout=30)
    original = sub.double.derive

    def meeting(payload: Any, erp: Any, rules: Any) -> Any:
        barrier.wait()  # both calls are past the pre-check and re-validating before either transitions
        return original(payload, erp, rules)

    sub.double.derive = meeting  # type: ignore[method-assign]
    sub.base.install(sub.double)
    results: list[Any] = []

    def run() -> None:
        try:
            results.append(sub.submit(action_id))
        except BaseException as exc:  # noqa: BLE001
            results.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert results == [{"action_id": action_id, "state": "approved"}] * 2
    assert sub.history(action_id) == [(None, "simulated"), ("simulated", "approved")]
    assert len(sub.evidence("approval")) == 1
    assert sub.linked() == [action_id]


def test_losing_the_race_to_an_expiry_is_reported_as_expired(sub, monkeypatch):
    action_id = sub.simulate()
    sub.double.results = [InvariantResult(n, False, "x") for n in INVARIANTS]
    real = sub.gateway.store.transition

    def raced(aid: str, from_state: str, to_state: str, changes: Any = None) -> Any:
        real(aid, "simulated", "expired")  # someone else expired it first
        return real(aid, from_state, to_state, changes)

    monkeypatch.setattr(sub.gateway.store, "transition", raced)
    sub.fails(action_id, "SIMULATION_EXPIRED")
    assert sub.evidence("approval") == []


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


def _whole_chain(s: S, *, link_run: str | None = None) -> str:
    """Everything an agent run leaves for one auto-approved action; returns the action id.

    The agent's tool calls carry the run context (``AIOS_RUN_ID``), as the MCP server of that run does.
    """
    _tool_call(s, "mcp__tracker__claim_item")
    chain.append(s.case_id, "work_item_change", {"type": "agent", "id": SALES}, "claim",
                 data={"operation": "claim_item", "to_status": "in_progress", "run_id": AGENT_RUN}, step_id="quote")
    _tool_call(s, "mcp__gateway__simulate_action")
    action_id = s.simulate(run_id=AGENT_RUN)
    _tool_call(s, "mcp__gateway__submit_action")
    s.tracker.link_run_override = link_run
    s.submit(action_id)
    chain.append(s.case_id, "execution", {"type": "service", "id": "gateway"}, "executed", step_id="quote",
                 action_id=action_id, data={"run_id": AGENT_RUN})
    chain.append(s.case_id, "verification", {"type": "service", "id": "gateway"}, "verified", step_id="quote",
                 action_id=action_id, data={"run_id": AGENT_RUN})
    chain.append(s.case_id, "decision", {"type": "agent", "id": SALES}, "decided", step_id="quote", data={})
    _tool_call(s, "mcp__tracker__transition_item")
    chain.append(s.case_id, "work_item_change", {"type": "agent", "id": SALES}, "done",
                 data={"operation": "transition_item", "to_status": "done", "run_id": AGENT_RUN}, step_id="quote")
    return action_id


def _gaps(s: S) -> list[tuple[str, str]]:
    """``check_step`` gaps plus the run ids the records name in ``data`` that no tool call of the same run backs."""
    result = check_step(s.case_id, "quote", tracker=_Steps(s), gateway=_Actions(s),
                        processes=s.gateway.config.processes)
    records = [r for r in chain.read(s.case_id) if r.get("step_id") == "quote"]
    gateway_runs = {r["run_id"] for r in chain.read(s.case_id, kinds=["tool_call"])
                    if r["data"]["tool_name"].startswith("mcp__gateway__")}
    tracker_runs = {r["run_id"] for r in chain.read(s.case_id, kinds=["tool_call"])
                    if r["data"]["tool_name"].startswith("mcp__tracker__")}
    extra = []
    for r in records:
        named = r["data"].get("run_id") if isinstance(r.get("data"), dict) else None
        runs = tracker_runs if r["kind"] in ("work_item_change", "exception") else gateway_runs
        if named is not None and named not in runs:
            extra.append(("R5", f"{r['kind']} {r['record_id']} names run {named} that has no tool_call"))
    return [*result.missing, *extra]


def test_the_whole_chain_of_an_auto_approved_action_has_no_r4_and_no_r5_gap(sub):
    _whole_chain(sub)
    assert _gaps(sub) == []


def test_this_files_gaps_helper_names_a_synthetic_link_run_id(sub):
    # Checks the `_gaps` helper of THIS file only: it compares data.run_id with the tool_call runs. The real
    # check_step R5 reads the record's own run_id (the run context), so it cannot see the link argument.
    _whole_chain(sub, link_run="run-gw")
    gaps = _gaps(sub)
    assert [rule for rule, _ in gaps] == ["R5"] and "run-gw" in gaps[0][1]
