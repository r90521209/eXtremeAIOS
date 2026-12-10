"""Independent tests of ``Gateway.submit_action`` (XAIOS-116), written from the ticket text.

Fixtures and helpers are imported from the developer's test module; every test here is new. The
areas: what R5 really guards, the five gate keys one at a time, the idempotent resubmit
(including tampered records and concurrency), failure windows and the order of effects.
"""

# ruff: noqa: F811  (the fixtures `sub` and `env` are imported and used as arguments)
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import test_gateway_simulate as _sim
from aios.common import context
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.evidence.completeness import check_step
from aios.gateway import submit as submit_module
from aios.gateway.policy import AutonomyStateError
from aios.gateway.store import InvalidRecord
from test_gateway_simulate import ACTION, INVARIANTS, SALES
from test_gateway_submit_action import (  # noqa: F401  (fixtures)
    AGENT_RUN,
    RATIONALE,
    S,
    _Actions,
    _Steps,
    env,
    sub,
)

GATE_KEYS = ("mode", "approval_required", "approver_role", "matched_clauses", "autonomy_level")


def _tamper(sub: S, action_id: str, change: Any) -> None:
    """Edit the stored record behind the store's back (a corrupted or hand-edited database)."""
    db = sqlite3.connect(sub.data_dir / "gateway" / "actions.sqlite")
    try:
        row = db.execute("SELECT record FROM action_requests WHERE action_id=?", (action_id,)).fetchone()
        body = json.loads(row[0])
        change(body)
        db.execute(
            "UPDATE action_requests SET state=?, record=? WHERE action_id=?", (body["state"], json.dumps(body), action_id)
        )
        db.commit()
    finally:
        db.close()


def _as_run(monkeypatch: pytest.MonkeyPatch, run_id: str) -> None:
    """Make this process's run context (AIOS_RUN_ID) ``run_id``; evidence takes its run_id from there."""
    monkeypatch.setenv("AIOS_RUN_ID", run_id)
    context._reset_for_tests()


def _tool_call(sub: S, name: str, run_id: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A tool_call record of ``run_id`` (the hook of that agent run writes it under its own AIOS_RUN_ID)."""
    _as_run(monkeypatch, run_id)
    chain.append(sub.case_id, "tool_call", {"type": "agent", "id": SALES}, name, data={"tool_name": name})
    _as_run(monkeypatch, "run-ctx")


def _r5(sub: S) -> list[str]:
    result = check_step(
        sub.case_id, "quote", tracker=_Steps(sub), gateway=_Actions(sub), processes=sub.gateway.config.processes
    )
    return [text for rule, text in result.missing if rule == "R5"]


# --- 1. R5 and run_id -------------------------------------------------------------------------------------
@pytest.mark.parametrize("argument", ["run-ctx", "run-something-else", "x"])
def test_every_record_the_submit_writes_carries_the_run_context_not_the_argument(sub, argument):
    action_id = sub.simulate()
    before = len(chain.read(sub.case_id))
    sub.submit(action_id, run_id=argument)
    new = chain.read(sub.case_id)[before:]
    assert {r["kind"] for r in new} == {"work_item_change", "approval"}  # link evidence and approval
    assert {r["run_id"] for r in new} == {"run-ctx"}  # AIOS_RUN_ID of the process, whatever the caller sent
    assert {r["data"]["run_id"] for r in new} == {argument}  # the argument is only data


def test_r5_is_satisfied_by_the_process_run_even_if_the_argument_names_another_run(sub, monkeypatch):
    """The argument never decides R5: a tool_call of the process run backs the gateway records."""
    for name in ("mcp__tracker__claim_item", "mcp__tracker__transition_item"):
        _tool_call(sub, name, "run-ctx", monkeypatch)
    action_id = sub.simulate()
    _tool_call(sub, "mcp__gateway__simulate_action", "run-ctx", monkeypatch)
    _tool_call(sub, "mcp__gateway__submit_action", "run-ctx", monkeypatch)
    sub.submit(action_id, run_id="run-argument-has-no-tool-call")
    assert _r5(sub) == []


def test_r5_catches_a_gateway_process_whose_run_context_differs_from_the_agents_tool_calls(sub, monkeypatch):
    """The gateway process is started with another AIOS_RUN_ID than the one the tool calls were logged under."""
    action_id = sub.simulate()
    for name in ("mcp__gateway__simulate_action", "mcp__gateway__submit_action", "mcp__tracker__link_action"):
        _tool_call(sub, name, "run-agent", monkeypatch)
    assert any("simulation" == r["kind"] for r in chain.read(sub.case_id))
    # the simulation above ran under run-ctx and has no tool_call of run-ctx: it is the control case
    assert len(_r5(sub)) >= 1
    # the submit, run in a process whose context is run-agent, is fine: the run matches the tool calls
    monkeypatch.setenv("AIOS_RUN_ID", "run-agent")
    context._reset_for_tests()
    before = len(chain.read(sub.case_id))
    sub.submit(action_id, run_id="run-agent")
    new = chain.read(sub.case_id)[before:]
    assert {r["run_id"] for r in new} == {"run-agent"}
    stale = " ".join(_r5(sub))
    assert not any(r["record_id"] in stale for r in new)


def test_r5_flags_the_submit_records_when_the_process_run_has_no_tool_call(sub, monkeypatch):
    """Whole chain: tool calls under run-agent, gateway process under run-ctx. R5 reports the gateway records."""
    action_id = sub.simulate()
    for name in ("mcp__gateway__simulate_action", "mcp__gateway__submit_action", "mcp__tracker__link_action"):
        _tool_call(sub, name, "run-agent", monkeypatch)
    before = len(chain.read(sub.case_id))
    sub.submit(action_id, run_id="run-agent")  # the argument names the agent's run; the context does not
    new = chain.read(sub.case_id)[before:]
    reported = " ".join(_r5(sub))
    assert all(r["record_id"] in reported for r in new)  # approval and link evidence both flagged
    assert "run-ctx" in reported


def test_the_gateway_cannot_write_gateway_or_tracker_evidence_under_a_run_id_of_its_choosing(sub):
    """Whatever the gateway passes to the tracker internals, the evidence run_id is the context's."""
    action_id = sub.simulate()
    sub.tracker.link_run_override = "run-gw-synthetic"
    sub.submit(action_id)
    for record in chain.read(sub.case_id, kinds=["work_item_change", "approval"]):
        assert record["run_id"] == "run-ctx"


# --- 2. gate comparison keys ---------------------------------------------------------------------------------
def test_the_comparison_uses_exactly_the_five_gate_keys():
    assert submit_module._GATE_KEYS == GATE_KEYS


@pytest.mark.parametrize("key", GATE_KEYS)
def test_a_difference_in_only_one_gate_key_of_the_record_expires_the_request(sub, key):
    """The stored gate is edited so that exactly one key differs from what the policy says now."""
    action_id = sub.simulate()
    gate = sub.record(action_id)["gate"]

    def flip(body: dict[str, Any]) -> None:
        old = body["gate"][key]
        if key == "approval_required":
            body["gate"][key] = not old
        elif key == "matched_clauses":
            body["gate"][key] = [{"source": "when", "fact": "x", "op": "eq", "threshold": 1, "actual": 1, "result": True}]
        elif key == "autonomy_level":
            body["gate"][key] = old + 1
        elif key == "mode":
            body["gate"][key] = "required" if old != "required" else "off"
        else:
            body["gate"][key] = old + "-other"

    _tamper(sub, action_id, flip)
    assert sub.record(action_id)["gate"] != gate
    err = sub.fails(action_id, "SIMULATION_EXPIRED")
    assert "simulate again" in str(err)
    assert sub.record(action_id)["state"] == "expired"
    assert sub.evidence("approval") == [] and sub.linked() == []


def test_approval_required_cannot_differ_alone_in_a_real_policy_but_mode_can(sub, monkeypatch):
    """Evaluation facts: approval_required is a function of (effective mode, matched clauses); mode is not of
    (approval_required, ...): `off` and a conditional gate that does not fire both need no one."""
    grants = sub.gateway.autonomy["grants"]
    monkeypatch.setitem(grants, ACTION, {**grants[ACTION], "level": 4})
    when = {"any": [{"fact": "case.risk", "op": "eq", "value": "high"}]}
    sub.base.gate(mode="conditional", approver_role="sales_manager", when=when)
    sub.facts(risk="low")
    action_id = sub.simulate()
    old = sub.record(action_id)["gate"]
    sub.base.gate(mode="off", approver_role="sales_manager")
    case = {"risk": "low"}
    new = sub.gateway.evaluate_gate(ACTION, payload=_sim.PAYLOAD, derived=_sim.SMALL, case=case)
    assert new.approval_required is False and old["approval_required"] is False
    assert new.data["effective_mode"] != old["mode"]
    assert new.approver_role == old["approver_role"] and old["matched_clauses"] == []
    sub.fails(action_id, "SIMULATION_EXPIRED")


# --- 3. idempotent resubmit --------------------------------------------------------------------------------------
def _approved(sub: S) -> str:
    action_id = sub.simulate()
    sub.submit(action_id)
    return action_id


def test_resubmit_by_another_actor_is_refused_and_writes_only_a_denial(sub):
    action_id = _approved(sub)
    before = sub.snapshot()
    sub.fails(action_id, "ACTOR_MISMATCH", actor="o2c-sales-other")
    after = sub.snapshot()
    assert after[0] == before[0] and after[2] == before[2]
    assert [r["kind"] for r in after[1][len(before[1]) :]] == ["guard_denial"]


def test_resubmit_never_creates_a_second_approval_or_transition_even_when_the_world_changed(sub):
    action_id = _approved(sub)
    sub.double.results = [_sim.InvariantResult(n, False, "x") for n in INVARIANTS]  # ERP changed since
    sub.double.derived = {**_sim.SMALL, "amount_twd": Decimal(1)}
    for _ in range(3):
        assert sub.submit(action_id) == {"action_id": action_id, "state": "approved"}
    assert sub.history(action_id) == [(None, "simulated"), ("simulated", "approved")]
    assert len(sub.evidence("approval")) == 1 and sub.linked() == [action_id]
    assert sub.record(action_id)["state"] == "approved"


def test_resubmit_of_a_record_with_a_human_decision_is_not_simulated(sub):
    action_id = _approved(sub)
    _tamper(sub, action_id, lambda b: b["approval"].update(decision="approved", item_id="I-1"))
    sub.fails(action_id, "NOT_SIMULATED")
    assert len(sub.evidence("approval")) == 1


def test_resubmit_of_an_approved_record_whose_approval_is_gone_is_not_simulated(sub):
    action_id = _approved(sub)
    _tamper(sub, action_id, lambda b: b.pop("approval"))
    sub.fails(action_id, "NOT_SIMULATED")
    _tamper(sub, action_id, lambda b: b.update(approval=None))
    sub.fails(action_id, "NOT_SIMULATED")


def test_resubmit_of_an_expired_or_denied_record_is_never_revived(sub):
    action_id = sub.simulate()
    sub.double.results = [_sim.InvariantResult(n, False, "x") for n in INVARIANTS]
    sub.fails(action_id, "SIMULATION_EXPIRED")
    sub.double.results = [_sim.InvariantResult(n, True, "ok") for n in INVARIANTS]
    sub.fails(action_id, "SIMULATION_EXPIRED")
    assert sub.record(action_id)["state"] == "expired" and sub.evidence("approval") == []


def test_auto_approved_with_a_foreign_decider_is_still_accepted_only_through_the_decision_field(sub):
    """Observation, not a requirement: rule 5 keys on approval.decision alone (decided_by is not checked)."""
    action_id = _approved(sub)
    _tamper(sub, action_id, lambda b: b["approval"].update(decided_by="somebody"))
    assert sub.submit(action_id)["state"] == "approved"
    assert len(sub.evidence("approval")) == 1  # evidence exists, so nothing new is written


def test_a_resubmit_backfills_a_missing_link_and_a_missing_evidence_together(sub, monkeypatch):
    action_id = sub.simulate()
    real = chain.append

    def failing(case_id: str, kind: str, *a: Any, **k: Any) -> str:
        if kind == "approval":
            raise OSError("disk")
        return real(case_id, kind, *a, **k)

    monkeypatch.setattr(chain, "append", failing)
    sub.fails(action_id, "INTERNAL_ERROR")
    monkeypatch.setattr(chain, "append", real)
    version = sub.adapter.get(sub.step_id)["version"]
    sub.adapter.update(sub.step_id, {"action_ids": []}, version)
    assert sub.linked() == [] and sub.evidence("approval") == []
    assert sub.submit(action_id)["state"] == "approved"
    assert sub.linked() == [action_id] and len(sub.evidence("approval")) == 1
    assert sub.submit(action_id)["state"] == "approved"
    assert sub.linked() == [action_id] and len(sub.evidence("approval")) == 1


def test_a_backfilled_evidence_names_the_original_approval_not_the_resubmit_time(sub, monkeypatch):
    action_id = sub.simulate()
    real = chain.append
    monkeypatch.setattr(chain, "append", lambda c, k, *a, **kw: (_ for _ in ()).throw(OSError("x")) if k == "approval" else real(c, k, *a, **kw))
    sub.fails(action_id, "INTERNAL_ERROR")
    monkeypatch.setattr(chain, "append", real)
    sub.base.clock.advance(timedelta(hours=5))
    sub.submit(action_id)
    (evidence,) = sub.evidence("approval")
    approval = sub.record(action_id)["approval"]
    assert evidence["data"]["policy_version"] == approval["decided_by"].removeprefix("policy:")
    assert evidence["data"]["decision"] == "auto_by_policy"


def test_concurrent_backfill_of_missing_evidence_is_measured(sub, monkeypatch, capsys):
    """The ticket admits a rare duplicate approval evidence on a concurrent back-fill. Measure it honestly."""
    rounds, threads_per_round, duplicates = 12, 6, []
    real = chain.append
    for _ in range(rounds):
        action_id = sub.simulate()
        monkeypatch.setattr(
            chain, "append", lambda c, k, *a, **kw: (_ for _ in ()).throw(OSError("x")) if k == "approval" else real(c, k, *a, **kw)
        )
        sub.fails(action_id, "INTERNAL_ERROR")
        monkeypatch.setattr(chain, "append", real)
        barrier = threading.Barrier(threads_per_round, timeout=30)
        results: list[Any] = []

        def go(action_id: str = action_id, barrier: threading.Barrier = barrier, results: list[Any] = results) -> None:
            barrier.wait()
            try:
                results.append(sub.submit(action_id))
            except BaseException as exc:  # noqa: BLE001
                results.append(exc)

        workers = [threading.Thread(target=go) for _ in range(threads_per_round)]
        for w in workers:
            w.start()
        for w in workers:
            w.join(60)
        assert results == [{"action_id": action_id, "state": "approved"}] * threads_per_round, results
        count = len([r for r in sub.evidence("approval") if r["action_id"] == action_id])
        assert count >= 1  # never zero
        duplicates.append(count)
        assert sub.history(action_id) == [(None, "simulated"), ("simulated", "approved")]
    with capsys.disabled():
        print(f"\n[XAIOS-116 tester] concurrent back-fill: approval evidence counts per round = {duplicates}")


def test_concurrent_first_submits_of_six_threads_write_one_approval_and_one_transition(sub):
    action_id = sub.simulate()
    barrier = threading.Barrier(6, timeout=30)
    original = sub.double.derive

    def meeting(payload: Any, erp: Any, rules: Any) -> Any:
        barrier.wait()
        return original(payload, erp, rules)

    sub.double.derive = meeting  # type: ignore[method-assign]
    sub.base.install(sub.double)
    results: list[Any] = []

    def go() -> None:
        try:
            results.append(sub.submit(action_id))
        except BaseException as exc:  # noqa: BLE001
            results.append(exc)

    workers = [threading.Thread(target=go) for _ in range(6)]
    for w in workers:
        w.start()
    for w in workers:
        w.join(60)
    assert results == [{"action_id": action_id, "state": "approved"}] * 6
    assert sub.history(action_id) == [(None, "simulated"), ("simulated", "approved")]
    assert len(sub.evidence("approval")) == 1 and sub.linked() == [action_id]


# --- 4. re-validation ---------------------------------------------------------------------------------------------
def test_a_decimal_that_prints_differently_is_a_different_derived_value(sub):
    sub.double.derived = {**_sim.SMALL, "amount_twd": Decimal("100.50")}
    action_id = sub.simulate()
    sub.double.derived = {**_sim.SMALL, "amount_twd": Decimal("100.5")}
    sub.fails(action_id, "SIMULATION_EXPIRED")


def test_the_same_derived_values_again_do_not_expire(sub):
    sub.double.derived = {**_sim.SMALL, "amount_twd": Decimal("100.50")}
    action_id = sub.simulate()
    sub.double.derived = {**_sim.SMALL, "amount_twd": Decimal("100.50")}
    assert sub.submit(action_id)["state"] == "approved"


def test_a_derive_that_returns_an_undeclared_field_is_internal_error_and_changes_nothing(sub):
    action_id = sub.simulate()
    sub.double.derived = {**_sim.SMALL, "extra": Decimal(1)}
    sub.unchanged_after_failure(action_id, "INTERNAL_ERROR")
    assert sub.record(action_id)["state"] == "simulated"


def test_an_autonomy_state_error_at_revalidation_is_internal_error_and_changes_nothing(sub, monkeypatch):
    action_id = sub.simulate()
    real = sub.gateway.effective_level
    calls = {"n": 0}

    def flaky(action_type: str) -> int:
        calls["n"] += 1
        if calls["n"] > 1:  # the pre-check read it fine; the re-evaluation cannot
            raise AutonomyStateError("autonomy_state.json is unreadable")
        return real(action_type)

    monkeypatch.setattr(sub.gateway, "effective_level", flaky)
    new = sub.unchanged_after_failure(action_id, "INTERNAL_ERROR")
    assert sub.record(action_id)["state"] == "simulated"
    assert [r["kind"] for r in new] == ["exception"]
    assert sub.evidence("approval") == [] and sub.linked() == []


def test_an_error_in_the_invariant_check_other_than_erp_is_internal_error(sub):
    action_id = sub.simulate()
    sub.double.check_error = ValueError("boom")
    new = sub.unchanged_after_failure(action_id, "INTERNAL_ERROR")
    assert [r["kind"] for r in new] == ["exception"]


@pytest.mark.parametrize("code", ["ERP_UNAVAILABLE", "TIMEOUT", "TRACKER_UNAVAILABLE"])
def test_each_pass_through_code_is_not_turned_into_expiry_or_internal_error(sub, code):
    action_id = sub.simulate()
    sub.double.derive_error = ToolError(code, "down")
    sub.unchanged_after_failure(action_id, code)
    assert sub.record(action_id)["state"] == "simulated" and sub.history(action_id) == [(None, "simulated")]
    sub.double.derive_error = None
    assert sub.submit(action_id)["state"] == "approved"  # nothing was lost: a retry works


def test_a_simulation_older_than_an_hour_expires_before_any_revalidation(sub):
    action_id = sub.simulate()
    calls = len(sub.double.calls)
    sub.base.clock.advance(timedelta(minutes=61))
    sub.fails(action_id, "SIMULATION_EXPIRED")
    assert len(sub.double.calls) == calls and sub.record(action_id)["state"] == "expired"


def test_needs_a_person_with_changed_world_still_expires_not_internal_error(sub):
    """Order inside the call: 'changed' is decided before the approval_required branch."""
    action_id = sub.simulate()
    sub.double.derived = dict(_sim.BIG)  # now needs a person, and the derived values differ
    sub.fails(action_id, "SIMULATION_EXPIRED")


def test_needs_a_person_with_only_the_gate_changed_expires(sub):
    sub.base.gate(mode="conditional", approver_role="sales_manager",
                  when={"any": [{"fact": "case.risk", "op": "eq", "value": "high"}]})
    sub.facts(risk="low")
    action_id = sub.simulate()
    sub.facts(risk="high")
    sub.fails(action_id, "SIMULATION_EXPIRED")


def test_the_needs_a_person_path_writes_nothing_and_links_nothing(sub):
    """Flipped by XAIOS-117 (name kept): this was the fail-closed INTERNAL_ERROR of T06-4c.

    The real path now parks the action for a person. What stays true: the gateway writes no ``approval``
    evidence (only a person's decision is one) and the agent's step is not approved by anything.
    """
    sub.double.derived = dict(_sim.BIG)
    action_id = sub.base.simulate()["action_id"]
    answer = sub.submit(action_id)
    assert answer["state"] == "pending_approval"
    assert sub.evidence("approval") == [] and sub.linked() == [action_id]
    assert sub.history(action_id) == [(None, "simulated"), ("simulated", "pending_approval")]
    record = sub.record(action_id)
    assert record.get("execution") is None and record["approval"] == {"item_id": answer["approval_item_id"]}


# --- 5. order of effects and store rules -----------------------------------------------------------------------------
def test_the_order_is_link_then_transition_then_evidence(sub, monkeypatch):
    action_id = sub.simulate()
    order: list[str] = []
    real_link, real_transition, real_append = sub.tracker.rules.link_action, sub.gateway.store.transition, chain.append
    monkeypatch.setattr(sub.tracker.rules, "link_action", lambda *a: (order.append("link"), real_link(*a))[1])
    monkeypatch.setattr(
        sub.gateway.store, "transition", lambda *a, **k: (order.append(f"transition:{a[2]}"), real_transition(*a, **k))[1]
    )
    monkeypatch.setattr(
        chain, "append", lambda c, kind, *a, **k: (order.append(f"evidence:{kind}"), real_append(c, kind, *a, **k))[1]
    )
    sub.submit(action_id)
    wanted = ["link", "transition:approved", "evidence:approval"]
    assert [o for o in order if o in wanted or o.startswith("evidence:approval")] == wanted
    assert order.index("link") < order.index("transition:approved") < order.index("evidence:approval")


def test_the_loser_of_the_transition_race_returns_current_state_and_writes_no_evidence(sub, monkeypatch):
    action_id = sub.simulate()
    real = sub.gateway.store.transition
    won = {}

    def racing(aid: str, from_state: str, to_state: str, changes: Any = None) -> Any:
        if not won:
            won["record"] = real(aid, from_state, to_state, changes)  # the other call wins first
        return real(aid, from_state, to_state, changes)  # ... and this one hits IllegalTransition

    monkeypatch.setattr(sub.gateway.store, "transition", racing)
    assert sub.submit(action_id) == {"action_id": action_id, "state": "approved"}
    assert sub.evidence("approval") == []  # the winner (not simulated here) is the only writer
    assert sub.history(action_id) == [(None, "simulated"), ("simulated", "approved")]


def test_the_stored_approval_follows_the_store_rules(sub):
    action_id = _approved(sub)
    approval = sub.record(action_id)["approval"]
    assert set(approval) == {"decision", "decided_by", "decided_at", "item_id"}
    assert approval["decision"] == "auto_by_policy" and approval["item_id"] is None
    assert approval["decided_by"] == f"policy:{sub.gateway.approvals['policy_version']}"
    decided = datetime.fromisoformat(approval["decided_at"])
    assert decided.tzinfo is not None and decided == _sim.NOW
    assert sub.record(action_id)["gate"]["approval_required"] is False


def test_the_store_still_refuses_an_auto_approval_the_gate_does_not_allow(sub):
    sub.double.derived = dict(_sim.BIG)
    action_id = sub.base.simulate()["action_id"]
    approval = {"decision": "auto_by_policy", "decided_by": "policy:v", "decided_at": _sim.NOW.isoformat(), "item_id": None}
    with pytest.raises(InvalidRecord):
        sub.gateway.store.transition(action_id, "simulated", "approved", {"approval": approval})
    approval = {"decision": "auto_by_policy", "decided_by": "policy:v", "decided_at": "2026-01-01T00:00:00", "item_id": None}
    sub.double.derived = dict(_sim.SMALL)
    ok = sub.simulate()
    with pytest.raises(InvalidRecord):
        sub.gateway.store.transition(ok, "simulated", "approved", {"approval": approval})  # naive time


def test_the_approval_evidence_has_the_fields_completeness_r4_requires(sub):
    action_id = _approved(sub)
    (evidence,) = sub.evidence("approval")
    assert evidence["actor"] == {"type": "service", "id": "gateway"}
    assert evidence["action_id"] == action_id
    data = evidence["data"]
    assert data["gate_mode"] == sub.record(action_id)["gate"]["mode"]
    assert data["autonomy_level"] == sub.record(action_id)["gate"]["autonomy_level"]
    assert data["rationale"] == RATIONALE and data["action_type"] == ACTION


def test_suspended_gateway_refuses_before_anything_is_done(sub):
    action_id = sub.simulate()
    flag = sub.data_dir / "gateway"
    flag.mkdir(parents=True, exist_ok=True)
    from aios.gateway import engine

    (flag / engine.SUSPEND_FLAG_NAME).write_text("x", encoding="utf-8")
    sub.fails(action_id, "SUSPENDED")
    assert sub.record(action_id)["state"] == "simulated" and sub.linked() == []
