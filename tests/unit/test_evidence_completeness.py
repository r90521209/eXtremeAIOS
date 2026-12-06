"""Step evidence completeness (XAIOS-31): rules R1..R7, CHAIN, interface and read-only."""

from __future__ import annotations

import dataclasses
import inspect
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from aios.common import context
from aios.common.config import load_for_service
from aios.evidence import chain, completeness
from aios.evidence.completeness import ActionRequest, StepItem, UnknownStep, check_step
from completeness_fakes import (
    AGENT,
    CASE,
    FakeGateway,
    FakeTracker,
    Writer,
    change,
    complete_gateway,
    complete_records,
    complete_tracker,
    drop,
    rec,
)

AUTO = {"decision": "auto_by_policy", "gate_mode": "off", "policy_version": "p"}
OK_AT = "2026-12-06T08:00:00+00:00"
R6_MESSAGE ="步驟 invoice 缺少結論為 pass 的 independent_review 紀錄"


@pytest.fixture(scope="module")
def processes():
    old = {k: os.environ.get(k) for k in ("AIOS_TENANT", "AIOS_DATA_DIR")}
    os.environ["AIOS_TENANT"] = "demo-tw-mfg"
    os.environ.pop("AIOS_DATA_DIR", None)
    context._reset_for_tests()
    try:
        return load_for_service().processes
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        context._reset_for_tests()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Writer]:
    monkeypatch.setenv("AIOS_TENANT", "demo-tw-mfg")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_RUN_ID", "r1")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield Writer(monkeypatch)
    context._reset_for_tests()


def run(processes, step, tracker=None, gateway=None):
    return check_step(
        CASE,
        step,
        tracker=tracker or complete_tracker(),
        gateway=gateway or complete_gateway(),
        processes=processes,
    )


def only(result, rule, message):
    assert result.to_dict() == {"complete": False, "missing": [{"rule": rule, "message": message}]}


def test_interface(env, processes):
    env.write(complete_records())
    result = run(processes, "quote")
    assert result.to_dict() == {"complete": True, "missing": []}
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.complete = False  # type: ignore[misc]
    assert set(inspect.signature(check_step).parameters) == {
        "case_id",
        "step_id",
        "tracker",
        "gateway",
        "processes",
    }
    assert completeness.RULES == ("CHAIN", "R1", "R2", "R3", "R4", "R5", "R6", "R7")


@pytest.mark.parametrize("step", ["quote", "invoice", "contract"])
def test_complete_steps(env, processes, step):
    env.write(complete_records())
    assert run(processes, step).to_dict() == {"complete": True, "missing": []}


def test_missing_chain_file_is_incomplete(env, processes):
    result = run(processes, "quote")
    assert not result.complete
    assert result.missing[0][0] == "R1"


def _decision_not_agent(records):
    return change(records, "q.decision", lambda r: r.update(actor={"type": "service", "id": "x"}))


def _review_fail(records):
    return change(records, "i.review", lambda r: r["data"].update(verdict="fail"))


def _no_fact_ref(records):
    return change(records, "c.decision", lambda r: r["data"].update(data_refs=["case.other.x"]))


A1 = "動作 A1 (quote.issue)"
SINGLE: list[Any] = [
    ("r1-claim", lambda r: drop(r, "q.claim"), "quote", "R1", "步驟 quote 缺少認領的 work_item_change 紀錄"),
    ("r1-done", lambda r: drop(r, "q.done"), "quote", "R1", "步驟 quote 缺少完成或略過的 work_item_change 紀錄"),
    ("r2", _decision_not_agent, "quote", "R2", "步驟 quote 缺少代理的 decision 紀錄"),
    ("r3-sim", lambda r: drop(r, "A1.simulation"), "quote", "R3", f"{A1} 缺少 simulation 紀錄"),
    ("r3-pol", lambda r: drop(r, "A1.policy_evaluation"), "quote", "R3", f"{A1} 缺少 policy_evaluation 紀錄"),
    ("r3-app", lambda r: drop(r, "A1.approval"), "quote", "R3", f"{A1} 缺少 approval 紀錄"),
    ("r3-exe", lambda r: drop(r, "A1.execution"), "quote", "R3", f"{A1} 缺少 execution 紀錄"),
    ("r3-ver", lambda r: drop(r, "A1.verification"), "quote", "R3", f"{A1} 缺少 verification 紀錄"),
    ("r6-none", lambda r: drop(r, "i.review"), "invoice", "R6", R6_MESSAGE),
    ("r6-fail", _review_fail, "invoice", "R6", R6_MESSAGE),
    ("r7", _no_fact_ref, "contract", "R7", "略過的步驟 contract 缺少引用案件事實的 decision 紀錄"),
]


@pytest.mark.parametrize(("name", "mutate", "step", "rule", "message"), SINGLE, ids=[c[0] for c in SINGLE])
def test_single_rule_missing(env, processes, name, mutate, step, rule, message):
    env.write(mutate(complete_records()))
    only(run(processes, step), rule, message)


def test_r5_one_record_without_tool_call(env, processes):
    ids = env.write(drop(complete_records(), "tc.gateway.r2"))
    only(
        run(processes, "quote"),
        "R5",
        f"紀錄 {ids['A1.execution']} (execution) 對不到同一 run_id (r2) 的 tool_call",
    )


def test_r5_prefix_must_match(env, processes):
    records = change(complete_records(), "tc.tracker", lambda r: r["data"].update(tool_name="x__claim"))
    env.write(records)
    result = run(processes, "quote")
    assert [r for r, _ in result.missing] == ["R5", "R5"]  # the two work_item_change records of quote


def test_r6_later_fail_overrides_earlier_pass(env, processes):
    records = complete_records()
    at = next(i for i, r in enumerate(records) if r["key"] == "i.review")
    records.insert(at + 1, rec("i.review2", "independent_review", "invoice", actor=AGENT, verdict="fail"))
    env.write(records)
    only(run(processes, "invoice"), "R6", R6_MESSAGE)


def test_r6_not_applicable_for_gateway_verification(env, processes):
    # a review is not required for quote (verification: gateway in the process config)
    env.write(complete_records())
    assert run(processes, "quote").complete


def test_applicability_comes_from_config(env, processes):
    env.write(drop(complete_records(), "i.review"))
    cfg = {"o2c": {"steps": {**processes["o2c"]["steps"], "invoice": {"verification": "gateway"}}}}
    result = check_step(
        CASE, "invoice", tracker=complete_tracker(), gateway=complete_gateway(), processes=cfg
    )
    assert result.complete


@pytest.mark.parametrize("field", ["decided_by", "decider_role", "decided_at"])
def test_r4_human_approval_fields(env, processes, field):
    env.write(change(complete_records(), "A2.approval", lambda r: r["data"].pop(field)))
    only(run(processes, "invoice"), "R4", f"動作 A2 (invoice.issue) 的 approval 紀錄缺少 {field}")


@pytest.mark.parametrize("field", ["gate_mode", "policy_version"])
def test_r4_auto_approval_fields(env, processes, field):
    env.write(change(complete_records(), "A1.approval", lambda r: r["data"].pop(field)))
    only(run(processes, "quote"), "R4", f"{A1} 的 approval 紀錄缺少 {field}")


@pytest.mark.parametrize(
    ("key", "mutation", "field"),
    [
        ("A2.approval", {"decided_at": "2026-12-06T08:00:00"}, "decided_at"),
        ("A2.approval", {"decided_at": "not a date"}, "decided_at"),
        ("A2.approval", {"decided_by": "  "}, "decided_by"),
        ("A2.approval", {"decision": "maybe"}, "decision"),
        ("A1.approval", {"gate_mode": "sometimes"}, "gate_mode"),
    ],
)
def test_r4_invalid_values(env, processes, key, mutation, field):
    env.write(change(complete_records(), key, lambda r: r["data"].update(mutation)))
    step = "quote" if key.startswith("A1") else "invoice"
    result = run(processes, step)
    assert [rule for rule, _ in result.missing] == ["R4"]
    assert result.missing[0][1].endswith(f"缺少 {field}")


def test_r4_not_repeated_when_approval_missing(env, processes):
    env.write(drop(complete_records(), "A1.approval"))
    assert [r for r, _ in run(processes, "quote").missing] == ["R3"]


def test_chain_broken(env, processes, tmp_path):
    env.write(complete_records())
    path = tmp_path / "demo-tw-mfg" / "evidence" / f"{CASE}.jsonl"
    path.write_bytes(path.read_bytes().replace(b'"summary":"tc.tracker"', b'"summary":"tc.trackeX"', 1))
    broken = chain.verify(CASE)
    assert (broken.break_line, broken.reason) == (1, "hash_mismatch")
    only(
        run(processes, "quote"),
        "CHAIN",
        f"證據鏈在第 {broken.break_line} 行斷裂({broken.reason}),無法判定完整性",
    )


def test_unknown_step_and_case(env, processes):
    with pytest.raises(UnknownStep) as err:
        run(processes, "nope")
    assert isinstance(err.value, ValueError)
    for text in (CASE, "nope", "o2c"):
        assert text in str(err.value)
    with pytest.raises(UnknownStep, match=CASE):
        run(processes, "quote", tracker=FakeTracker(process_id=None))
    with pytest.raises(UnknownStep, match="ghost"):
        run(processes, "quote", tracker=FakeTracker(process_id="ghost"))


def test_item_not_created_yet(env, processes):
    result = run(processes, "quote", tracker=FakeTracker(), gateway=FakeGateway())
    assert {"R1", "R2"} <= {r for r, _ in result.missing}


def test_unknown_action_in_gateway(env, processes):
    tracker = complete_tracker()
    tracker.items["quote"] = StepItem("W-q", "done", None, ("A1", "A9"))
    env.write(complete_records())
    result = run(processes, "quote", tracker=tracker)
    assert ("R3", "動作 A9 (unknown) 在閘道找不到動作請求") in result.missing


def test_action_sets_are_merged_and_ordered(env, processes):
    # A3 only as a gateway request of the work item; A4 only in the chain.
    env.write([*complete_records(), rec("A4.simulation", "simulation", "quote", action="A4")])
    gateway = complete_gateway()
    gateway.requests.append(ActionRequest("A3", "message.send", "verified", "W-q"))
    r3 = [m for r, m in run(processes, "quote", gateway=gateway).missing if r == "R3"]
    assert r3 == [
        "動作 A3 (message.send) 缺少 simulation 紀錄",
        "動作 A3 (message.send) 缺少 policy_evaluation 紀錄",
        "動作 A3 (message.send) 缺少 approval 紀錄",
        "動作 A3 (message.send) 缺少 execution 紀錄",
        "動作 A3 (message.send) 缺少 verification 紀錄",
        "動作 A4 (unknown) 在閘道找不到動作請求",
        "動作 A4 (unknown) 缺少 policy_evaluation 紀錄",
        "動作 A4 (unknown) 缺少 approval 紀錄",
        "動作 A4 (unknown) 缺少 execution 紀錄",
        "動作 A4 (unknown) 缺少 verification 紀錄",
    ]


@pytest.mark.parametrize("status", ["rejected", "denied", "expired"])
def test_rejected_action_with_only_simulation_is_not_reported(env, processes, status):
    records = [r for r in complete_records() if not r["key"].startswith("A1.")]
    records.append(rec("A1.simulation", "simulation", "quote", action="A1"))
    env.write(records)
    gateway = FakeGateway([ActionRequest("A1", "quote.issue", status, "W-q")])
    assert run(processes, "quote", gateway=gateway).to_dict() == {"complete": True, "missing": []}


def test_same_action_still_checked_when_not_rejected(env, processes):
    records = [r for r in complete_records() if not r["key"].startswith("A1.")]
    records.append(rec("A1.simulation", "simulation", "quote", action="A1"))
    env.write(records)
    result = run(processes, "quote")
    assert [r for r, _ in result.missing] == ["R3"] * 4


def test_missing_sorted_by_rule(env, processes):
    env.write(drop(complete_records(), "A1.verification", "q.decision", "q.claim"))
    rules = [r for r, _ in run(processes, "quote").missing]
    assert rules == ["R1", "R2", "R3"]


def test_skip_recorded_only_in_chain(env, processes):
    tracker = complete_tracker()
    tracker.items["contract"] = StepItem("W-c", "in_progress", None, ())
    env.write(_no_fact_ref(complete_records()))
    only(
        run(processes, "contract", tracker=tracker),
        "R7",
        "略過的步驟 contract 缺少引用案件事實的 decision 紀錄",
    )


def test_read_only(env, processes, tmp_path, monkeypatch):
    env.write(complete_records())

    def snapshot():
        # The lock file's timestamp is rewritten by chain.verify/read (FileLock); evidence is not.
        return {
            p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and p.suffix != ".lock"
        }

    before = snapshot()
    monkeypatch.setattr(chain, "append", lambda *a, **k: pytest.fail("append called"))
    for step in ("quote", "invoice", "contract"):
        run(processes, step)
    assert before
    assert snapshot() == before


def _unbound(step="quote", **data):
    return rec("U.approval", "approval", step, **data)


@pytest.mark.parametrize(
    ("data", "field"),
    [
        ({"decision": "approved", "decided_by": "a", "decided_at": OK_AT}, "decider_role"),
        ({"decision": "approved", "decider_role": "r", "decided_at": OK_AT}, "decided_by"),
        ({"decision": "approved", "decided_by": "a", "decider_role": "r"}, "decided_at"),
        (
            {"decision": "approved", "decided_by": "a", "decider_role": "r", "decided_at": "2026-12-06T08:00:00"},
            "decided_at",
        ),
        ({"decision": "auto_by_policy", "policy_version": "p"}, "gate_mode"),
        ({"decision": "auto_by_policy", "gate_mode": "off"}, "policy_version"),
        ({"decision": "maybe"}, "decision"),
        ({}, "decision"),
    ],
)
def test_r4_unbound_approval_is_checked(env, processes, data, field):
    env.write([*complete_records(), _unbound(**data)])
    only(run(processes, "quote"), "R4", f"步驟 quote 有未綁定動作的 approval 紀錄,缺少 {field}")


def test_r4_unbound_approval_well_formed_not_reported(env, processes):
    env.write([*complete_records(), _unbound(**AUTO)])
    assert run(processes, "quote").complete


def test_r4_unbound_approval_of_other_step_ignored(env, processes):
    env.write([*complete_records(), _unbound(step="invoice", decision="approved")])
    assert run(processes, "quote").complete


def test_r4_unbound_after_bound_items(env, processes):
    records = change(complete_records(), "A1.approval", lambda r: r["data"].pop("policy_version"))
    env.write([*records, _unbound(decision="maybe")])
    assert [m for _, m in run(processes, "quote").missing] == [
        f"{A1} 的 approval 紀錄缺少 policy_version",
        "步驟 quote 有未綁定動作的 approval 紀錄,缺少 decision",
    ]
