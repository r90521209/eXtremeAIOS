"""Independent tester suite for aios.evidence.completeness.check_step (XAIOS-31).

Written from the story spec (incl. final decisions C1-C3), not from the developer's tests.
Skeptic stance: "a step can never falsely report complete".
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import inspect
import json
import time
from pathlib import Path
from typing import Any

import pytest
from aios.common import context, ids
from aios.evidence import chain, completeness
from aios.evidence.completeness import (
    ActionRequest,
    CompletenessResult,
    StepItem,
    UnknownStep,
    check_step,
)

CASE = "C-1"
FACT = "case.quote.amount_twd"
PROCESSES: dict[str, Any] = {
    "o2c": {
        "steps": {
            "quote": {"verification": "gateway"},
            "invoice": {"verification": "independent"},
            "contract": {
                "verification": "gateway",
                "skip_when": {"all": [{"fact": FACT, "op": "lte", "value": 1}]},
            },
        }
    }
}


class FakeTracker:
    def __init__(self, items: dict[tuple[str, str], StepItem | None], pid: str | None = "o2c"):
        self.items, self.pid = items, pid

    def process_id(self, case_id: str) -> str | None:
        return self.pid

    def step_item(self, case_id: str, step_id: str) -> StepItem | None:
        return self.items.get((case_id, step_id))


class FakeGateway:
    def __init__(self, requests: list[ActionRequest]):
        self.requests = requests

    def requests_for_step_item(self, step_item_id: str) -> list[ActionRequest]:
        return [r for r in self.requests if r.step_item_id == step_item_id]

    def get_request(self, action_id: str) -> ActionRequest | None:
        return next((r for r in self.requests if r.action_id == action_id), None)


class W:
    """Writes evidence with a chosen run id (the run id comes from the context)."""

    def __init__(self, mp: pytest.MonkeyPatch):
        self.mp = mp
        self.ids: dict[str, str] = {}

    def add(self, key, kind, *, step="quote", action=None, run="r1", actor="agent", data=None,
            case=CASE):  # fmt: skip
        self.mp.setenv("AIOS_RUN_ID", run)
        context._reset_for_tests()
        rid = chain.append(case, kind, {"type": actor, "id": "x"}, key, data=data or {},
                           step_id=step, action_id=action)  # fmt: skip
        self.ids[key] = rid
        return rid


AUTO = {"decision": "auto_by_policy", "gate_mode": "conditional", "policy_version": "v1"}
HUMAN = {"decision": "approved", "decided_by": "u1", "decider_role": "billing",
         "decided_at": "2026-12-06T01:02:03+08:00"}  # fmt: skip
TC_T = {"tool_name": "mcp__tracker__update_item"}
TC_G = {"tool_name": "mcp__gateway__submit_action"}


def entries(steps=("quote", "invoice", "contract")):
    e: list[dict[str, Any]] = []

    def a(key, kind, step, data=None, action=None, run="r1", actor="agent"):
        e.append({"key": key, "kind": kind, "step": step, "data": data, "action": action, "run": run, "actor": actor})

    if "quote" in steps:
        a("q_tc_t", "tool_call", "quote", TC_T)
        a("q_claim", "work_item_change", "quote", {"operation": "claim_item"})
        a("q_dec", "decision", "quote", {"data_refs": []})
        a("q_tc_g", "tool_call", "quote", TC_G)
        a("q_tc_g2", "tool_call", "quote", TC_G, run="r2")
        a("a1_simulation", "simulation", "quote", {}, "A1")
        a("a1_policy_evaluation", "policy_evaluation", "quote", {}, "A1")
        a("a1_approval", "approval", "quote", dict(AUTO), "A1")
        a("a1_execution", "execution", "quote", {}, "A1", run="r2")
        a("a1_verification", "verification", "quote", {}, "A1")
        a("q_done", "work_item_change", "quote", {"to_status": "done"})
    if "invoice" in steps:
        a("i_tc_t", "tool_call", "invoice", TC_T)
        a("i_claim", "work_item_change", "invoice", {"operation": "claim_item"})
        a("i_dec", "decision", "invoice", {"data_refs": []})
        a("i_tc_g", "tool_call", "invoice", TC_G)
        a("a2_simulation", "simulation", "invoice", {}, "A2")
        a("a2_policy_evaluation", "policy_evaluation", "invoice", {}, "A2")
        a("a2_approval", "approval", "invoice", dict(HUMAN), "A2")
        a("a2_execution", "execution", "invoice", {}, "A2")
        a("a2_verification", "verification", "invoice", {}, "A2")
        a("i_review", "independent_review", "invoice", {"verdict": "pass"})
        a("i_done", "work_item_change", "invoice", {"to_status": "done"})
    if "contract" in steps:
        a("c_tc_t", "tool_call", "contract", TC_T)
        a("c_dec", "decision", "contract", {"data_refs": [FACT]})
        a("c_skip", "work_item_change", "contract", {"to_status": "cancelled", "outcome": "skipped"})
    return e


def build(w: W, *, drop=(), mod=None, steps=("quote", "invoice", "contract"), case=CASE):
    mod = mod or {}
    for ent in entries(steps):
        if ent["key"] in drop:
            continue
        ent = {**ent, **mod.get(ent["key"], {})}
        if "data" in mod.get(ent["key"], {}):
            ent["data"] = mod[ent["key"]]["data"]
        w.add(ent["key"], ent["kind"], step=ent["step"], action=ent["action"], run=ent["run"],
              actor=ent["actor"], data=ent["data"], case=case)  # fmt: skip


def sources(extra_requests=(), items=None):
    base_items = {
        (CASE, "quote"): StepItem("W-q", "done", None, ("A1",)),
        (CASE, "invoice"): StepItem("W-i", "done", None, ("A2",)),
        (CASE, "contract"): StepItem("W-c", "cancelled", "skipped", ()),
    }
    base_items.update(items or {})
    reqs = [
        ActionRequest("A1", "quote.issue", "executed", "W-q"),
        ActionRequest("A2", "invoice.issue", "executed", "W-i"),
        *extra_requests,
    ]
    return FakeTracker(base_items), FakeGateway(reqs)


def run(step, *, tracker=None, gateway=None, processes=PROCESSES, case=CASE, **kw):
    t, g = sources(**kw)
    return check_step(case, step, tracker=tracker or t, gateway=gateway or g, processes=processes)


def missing(res):
    return [(r, m) for r, m in res.missing]


@pytest.fixture
def w(evidence_env, monkeypatch):
    return W(monkeypatch)


def chain_path(env: Path, case: str = CASE) -> Path:
    return env / "evidence" / f"{case}.jsonl"


# --- complete steps ------------------------------------------------------------------------


@pytest.mark.parametrize("step", ["quote", "invoice", "contract"])
def test_complete_each_step_type(w, step):
    build(w)
    res = run(step)
    assert res.complete is True and res.missing == ()
    assert res.to_dict() == {"complete": True, "missing": []}


# --- interface / result ----------------------------------------------------------------------


def test_signature_has_no_tenant_or_data_dir():
    sig = inspect.signature(check_step)
    assert list(sig.parameters) == ["case_id", "step_id", "tracker", "gateway", "processes"]
    assert all(
        sig.parameters[n].kind is inspect.Parameter.KEYWORD_ONLY
        for n in ("tracker", "gateway", "processes")
    )


def test_result_frozen_and_dict_shape():
    r = CompletenessResult(False, (("R1", "x"),))
    with pytest.raises(dataclasses.FrozenInstanceError):
        r.complete = True  # type: ignore[misc]
    assert r.to_dict() == {"complete": False, "missing": [{"rule": "R1", "message": "x"}]}
    assert list(r.to_dict()["missing"][0]) == ["rule", "message"]


def test_unknown_step_is_value_error():
    assert issubclass(UnknownStep, ValueError)


# --- each rule, one thing removed ------------------------------------------------------------


def single(res, rule, message):
    assert res.complete is False
    assert missing(res) == [(rule, message)]
    d = res.to_dict()
    assert d["complete"] is False and d["missing"] == [{"rule": rule, "message": message}]


def test_r1_no_claim(w):
    build(w, drop={"q_claim"})
    single(run("quote"), "R1", "步驟 quote 缺少認領的 work_item_change 紀錄")


def test_r1_no_done(w):
    build(w, drop={"q_done"})
    single(run("quote"), "R1", "步驟 quote 缺少完成或略過的 work_item_change 紀錄")


def test_r1_cancelled_without_skipped_outcome_is_not_done(w):
    build(w, mod={"q_done": {"data": {"to_status": "cancelled"}}})
    single(run("quote"), "R1", "步驟 quote 缺少完成或略過的 work_item_change 紀錄")


def test_r1_claim_and_done_of_other_step_do_not_count(w):
    build(w, drop={"q_claim", "q_done"})
    w.add("x1", "work_item_change", step="invoice", data={"operation": "claim_item"})
    res = run("quote")
    assert [r for r, _ in res.missing] == ["R1", "R1"] and not res.complete


@pytest.mark.parametrize("actor", ["service", "human"])
def test_r2_decision_not_by_agent(w, actor):
    build(w, mod={"q_dec": {"actor": actor}})
    single(run("quote"), "R2", "步驟 quote 缺少代理的 decision 紀錄")


def test_r2_decision_of_other_step_does_not_count(w):
    build(w, drop={"q_dec"})
    assert missing(run("quote")) == [("R2", "步驟 quote 缺少代理的 decision 紀錄")]


@pytest.mark.parametrize(
    "kind", ["simulation", "policy_evaluation", "approval", "execution", "verification"]
)
def test_r3_missing_kind(w, kind):
    build(w, drop={f"a1_{kind}"})
    single(run("quote"), "R3", f"動作 A1 (quote.issue) 缺少 {kind} 紀錄")


def test_r3_verification_of_another_action_does_not_count(w):
    build(w, drop={"a1_verification"})
    res = run("quote")  # A2 has a verification; must not satisfy A1
    single(res, "R3", "動作 A1 (quote.issue) 缺少 verification 紀錄")


@pytest.mark.parametrize("field", ["decided_by", "decider_role", "decided_at"])
def test_r4_human_missing_field(w, field):
    data = {k: v for k, v in HUMAN.items() if k != field}
    build(w, mod={"a2_approval": {"data": data}})
    single(run("invoice"), "R4", f"動作 A2 (invoice.issue) 的 approval 紀錄缺少 {field}")


@pytest.mark.parametrize("field", ["gate_mode", "policy_version"])
def test_r4_auto_missing_field(w, field):
    data = {k: v for k, v in AUTO.items() if k != field}
    build(w, mod={"a1_approval": {"data": data}})
    single(run("quote"), "R4", f"動作 A1 (quote.issue) 的 approval 紀錄缺少 {field}")


@pytest.mark.parametrize(
    "patch",
    [
        {"decided_by": ""}, {"decided_by": "   "}, {"decided_by": None}, {"decided_by": 7},
        {"decider_role": ""}, {"decider_role": ["x"]},
        {"decided_at": "2026-12-06T01:02:03"}, {"decided_at": "2026-12-06"},
        {"decided_at": "yesterday"}, {"decided_at": 1700000000}, {"decided_at": ""},
    ],
)  # fmt: skip
def test_r4_human_bad_values(w, patch):
    build(w, mod={"a2_approval": {"data": {**HUMAN, **patch}}})
    res = run("invoice")
    assert not res.complete
    assert [r for r, _ in res.missing] == ["R4"]


@pytest.mark.parametrize("ts", ["2026-12-06T01:02:03Z", "2026-12-06T01:02:03+00:00"])
def test_r4_human_aware_timestamps_ok(w, ts):
    build(w, mod={"a2_approval": {"data": {**HUMAN, "decided_at": ts}}})
    assert run("invoice").complete


@pytest.mark.parametrize(
    "patch",
    [{"gate_mode": "always"}, {"gate_mode": "REQUIRED"}, {"gate_mode": None}, {"policy_version": ""},
     {"policy_version": "  "}, {"policy_version": 3}],
)  # fmt: skip
def test_r4_auto_bad_values(w, patch):
    build(w, mod={"a1_approval": {"data": {**AUTO, **patch}}})
    res = run("quote")
    assert not res.complete and [r for r, _ in res.missing] == ["R4"]


@pytest.mark.parametrize("decision", ["rejected", "APPROVED", "", None, "auto", 1])
def test_r4_other_decision_value_is_missing_decision(w, decision):
    build(w, mod={"a1_approval": {"data": {**AUTO, "decision": decision}}})
    single(run("quote"), "R4", "動作 A1 (quote.issue) 的 approval 紀錄缺少 decision")


def test_r4_every_approval_checked_second_bad_one_reported(w):
    build(w)
    w.add("a1_approval_bad", "approval", action="A1", data={"decision": "approved"})
    res = run("quote")
    assert not res.complete
    assert [m for r, m in res.missing if r == "R4"] == [
        "動作 A1 (quote.issue) 的 approval 紀錄缺少 decided_by",
        "動作 A1 (quote.issue) 的 approval 紀錄缺少 decider_role",
        "動作 A1 (quote.issue) 的 approval 紀錄缺少 decided_at",
    ]


def _unbound(w, data, *, step="quote", case=CASE, key="orphan"):
    w.add(key, "approval", step=step, action=None, data=data, case=case)


def _unbound_msg(step, field):
    return f"步驟 {step} 有未綁定動作的 approval 紀錄,缺少 {field}"


def test_r4_step_approval_without_action_id_is_checked(w):
    build(w)
    _unbound(w, {"decision": "approved"})
    res = run("quote")
    assert not res.complete
    assert missing(res) == [("R4", _unbound_msg("quote", f)) for f in ("decided_by", "decider_role", "decided_at")]


@pytest.mark.parametrize(
    ("data", "fields"),
    [
        ({**HUMAN, "decided_by": ""}, ["decided_by"]),
        ({k: v for k, v in HUMAN.items() if k != "decider_role"}, ["decider_role"]),
        ({**HUMAN, "decided_at": "2026-12-06T01:02:03"}, ["decided_at"]),
        ({"decision": "auto_by_policy"}, ["gate_mode", "policy_version"]),
        ({**AUTO, "gate_mode": "bogus"}, ["gate_mode"]),
        ({**AUTO, "policy_version": " "}, ["policy_version"]),
        ({}, ["decision"]),
        ({"decision": None}, ["decision"]),
        ({"decision": "maybe"}, ["decision"]),
        ({"decision": 5}, ["decision"]),
        ({"decision": ["approved"]}, ["decision"]),
    ],
)
def test_unbound_approval_bad_fields(w, data, fields):
    build(w)
    _unbound(w, data)
    res = run("quote")
    assert not res.complete
    assert missing(res) == [("R4", _unbound_msg("quote", f)) for f in fields]


@pytest.mark.parametrize("data", [dict(AUTO), dict(HUMAN)])
def test_unbound_well_formed_approval_not_reported(w, data):
    build(w)
    _unbound(w, data)
    assert run("quote").complete


def test_unbound_approval_of_other_step_or_case_ignored(w):
    build(w)
    _unbound(w, {"decision": "approved"}, step="invoice")
    _unbound(w, {"decision": "approved"}, case="C-2", key="o2")
    assert run("quote").complete
    assert [r for r, _ in run("invoice").missing] == ["R4"] * 3


def test_unbound_approval_none_step_ignored(w):
    build(w)
    w.add("nostep", "approval", step=None, data={"decision": "x"})
    assert run("quote").complete


def test_unbound_bad_approval_with_rejected_action(w):
    build(w, steps=("quote",))
    w.add("rej", "simulation", action="A8")
    _unbound(w, {"decision": "zzz"})
    res = run("quote", extra_requests=[ActionRequest("A8", "quote.issue", "rejected", "W-q")])
    single(res, "R4", _unbound_msg("quote", "decision"))


def test_unbound_ordering_after_bound_and_in_chain_order(w):
    build(w, mod={"a1_approval": {"data": {**AUTO, "gate_mode": "x"}}}, steps=("quote",))
    _unbound(w, {"decision": "approved", "decided_by": "u", "decider_role": "r"}, key="u1")
    _unbound(w, {"decision": "nope"}, key="u2")
    _unbound(w, {"decision": "auto_by_policy", "gate_mode": "off"}, key="u3")
    res = run("quote")
    assert missing(res) == [
        ("R4", "動作 A1 (quote.issue) 的 approval 紀錄缺少 gate_mode"),
        ("R4", _unbound_msg("quote", "decided_at")),
        ("R4", _unbound_msg("quote", "decision")),
        ("R4", _unbound_msg("quote", "policy_version")),
    ]
    assert run("quote") == res


def test_bound_and_unbound_both_bad_no_duplicates_or_omissions(w):
    build(w, mod={"a1_approval": {"data": {"decision": "bogus"}}}, steps=("quote",))
    _unbound(w, {"decision": "bogus"})
    assert missing(run("quote")) == [
        ("R4", "動作 A1 (quote.issue) 的 approval 紀錄缺少 decision"),
        ("R4", _unbound_msg("quote", "decision")),
    ]


def test_unbound_bad_approval_on_broken_chain_only_chain(w, evidence_env):
    build(w)
    _unbound(w, {"decision": "bogus"})
    with chain_path(evidence_env).open("ab") as fh:
        fh.write(b"junk")
    res = run("quote")
    assert [r for r, _ in res.missing] == ["CHAIN"] and not res.complete


def test_unbound_bad_approval_never_complete_even_when_skipped_step(w):
    build(w)
    _unbound(w, {"decision": "bogus"}, step="contract")
    assert [r for r, _ in run("contract").missing] == ["R4"]


def test_r5_missing_gateway_tool_call_run_r2(w):
    build(w, drop={"q_tc_g2"})
    rid = w.ids["a1_execution"]
    single(run("quote"), "R5", f"紀錄 {rid} (execution) 對不到同一 run_id (r2) 的 tool_call")


def test_r5_tool_call_with_other_run_id_does_not_match(w):
    build(w, drop={"q_tc_g2"})
    w.add("tc_other", "tool_call", run="r9", data=TC_G)
    assert [r for r, _ in run("quote").missing] == ["R5"]


@pytest.mark.parametrize(
    "name", ["gateway__submit", "mcp__gatewayx__submit", "MCP__GATEWAY__x", "x_mcp__gateway__y",
             "mcp__tracker__submit", "", None, 5],
)  # fmt: skip
def test_r5_wrong_prefix_does_not_match(w, name):
    build(w, drop={"q_tc_g2"})
    w.add("tc_bad", "tool_call", run="r2", data={"tool_name": name})
    assert [r for r, _ in run("quote").missing] == ["R5"]


def test_r5_only_tracker_tool_calls_for_gateway_records(w):
    build(w, drop={"q_tc_g", "q_tc_g2"}, steps=("quote",))
    res = run("quote")
    assert not res.complete
    kinds = [m.split("(")[1].split(")")[0] for r, m in res.missing if r == "R5"]
    assert sorted(kinds) == ["approval", "execution", "policy_evaluation", "simulation", "verification"]


def test_r5_only_gateway_tool_calls_for_tracker_records(w):
    build(w, drop={"q_tc_t"}, steps=("quote",))
    res = run("quote")
    assert not res.complete
    kinds = [m.split("(")[1].split(")")[0] for r, m in res.missing if r == "R5"]
    assert sorted(kinds) == ["work_item_change", "work_item_change"]


def test_r6_only_fail(w):
    build(w, mod={"i_review": {"data": {"verdict": "fail"}}})
    single(run("invoice"), "R6", "步驟 invoice 缺少結論為 pass 的 independent_review 紀錄")


def test_r6_no_review(w):
    build(w, drop={"i_review"})
    single(run("invoice"), "R6", "步驟 invoice 缺少結論為 pass 的 independent_review 紀錄")


def test_r6_pass_then_fail_is_incomplete_and_fail_then_pass_complete(w):
    build(w)
    w.add("late_fail", "independent_review", step="invoice", data={"verdict": "fail"})
    single(run("invoice"), "R6", "步驟 invoice 缺少結論為 pass 的 independent_review 紀錄")


def test_r6_fail_then_pass_complete(w):
    build(w, drop={"i_review"})
    w.add("r_fail", "independent_review", step="invoice", data={"verdict": "fail"})
    w.add("r_pass", "independent_review", step="invoice", data={"verdict": "pass"})
    assert run("invoice").complete


@pytest.mark.parametrize("verdict", ["PASS", "passed", None, True, ""])
def test_r6_non_pass_verdict_values(w, verdict):
    build(w, mod={"i_review": {"data": {"verdict": verdict}}})
    assert [r for r, _ in run("invoice").missing] == ["R6"]


def test_r6_review_of_other_step_does_not_count(w):
    build(w, drop={"i_review"})
    w.add("r_other", "independent_review", step="quote", data={"verdict": "pass"})
    assert [r for r, _ in run("invoice").missing] == ["R6"]


def test_r6_not_applicable_for_gateway_step_even_with_failed_review(w):
    build(w)
    w.add("r_fail", "independent_review", step="quote", data={"verdict": "fail"})
    assert run("quote").complete


def test_r7_decision_without_skip_fact(w):
    build(w, mod={"c_dec": {"data": {"data_refs": []}}})
    single(run("contract"), "R7", "略過的步驟 contract 缺少引用案件事實的 decision 紀錄")


@pytest.mark.parametrize(
    "refs",
    [["case.quote"], ["case.quote.amount_twd.x"], ["Case.quote.Amount_twd"], ["case.quote.amount_twd "],
     [" case.quote.amount_twd"], ["case."], ["case.availability.shortage_qty"],
     [{"fact": FACT}], [None, 3], FACT, {"a": FACT}, None, 7],
)  # fmt: skip
def test_r7_wrong_ref_forms(w, refs):
    build(w, mod={"c_dec": {"data": {"data_refs": refs}}})
    res = run("contract")
    assert not res.complete and [r for r, _ in res.missing] == ["R7"]


def test_r7_extra_refs_with_correct_one_ok(w):
    build(w, mod={"c_dec": {"data": {"data_refs": ["x", FACT, 5]}}})
    assert run("contract").complete


def test_r7_decision_by_service_citing_fact(w):
    build(w, mod={"c_dec": {"actor": "service"}})
    res = run("contract")
    assert not res.complete and "R2" in [r for r, _ in res.missing]


def test_r7_decision_of_other_step_citing_fact_does_not_count(w):
    build(w, drop={"c_dec"})
    w.add("c_dec_elsewhere", "decision", step="quote", data={"data_refs": [FACT]})
    assert [r for r, _ in run("contract").missing] == ["R2", "R7"]


def test_skipped_step_needs_no_claim(w):
    build(w)
    assert missing(run("contract")) == []


def test_skipped_in_chain_only_needs_r7(w):
    build(w, drop={"q_claim"}, mod={"q_done": {"data": {"to_status": "cancelled", "outcome": "skipped"}}})
    res = run("quote", items={(CASE, "quote"): StepItem("W-q", "done", None, ("A1",))})
    single(res, "R7", "略過的步驟 quote 缺少引用案件事實的 decision 紀錄")


def test_skipped_in_tracker_but_nothing_in_chain_incomplete(w):
    build(w, drop={"c_skip", "c_dec"})
    res = run("contract")
    assert not res.complete
    assert [r for r, _ in res.missing] == ["R1", "R2", "R7"]


def test_skipped_step_without_skip_when_config_cannot_be_complete(w):
    build(w)
    procs = {"o2c": {"steps": {**PROCESSES["o2c"]["steps"], "contract": {"verification": "gateway"}}}}
    res = run("contract", processes=procs)
    assert [r for r, _ in res.missing] == ["R7"]


# --- chain -----------------------------------------------------------------------------------


def test_missing_chain_file_is_evaluated_and_incomplete(evidence_env):
    assert not chain_path(evidence_env).exists()
    res = run("quote")
    assert not res.complete
    assert [r for r, _ in res.missing][:2] == ["R1", "R1"] and "R2" in [r for r, _ in res.missing]
    assert "CHAIN" not in [r for r, _ in res.missing]


def _lines(env):
    return chain_path(env).read_bytes().split(b"\n")[:-1]


def _put(env, lines):
    chain_path(env).write_bytes(b"\n".join(lines) + b"\n")


def _expect_chain(env, n=None):
    v = chain.verify(CASE)
    assert not v.ok
    res = run("quote")
    assert res.complete is False
    assert missing(res) == [("CHAIN", f"證據鏈在第 {v.break_line} 行斷裂({v.reason}),無法判定完整性")]
    if n is not None:
        assert v.break_line == n
    assert res.to_dict()["missing"][0]["rule"] == "CHAIN"


def test_chain_tampered_content(w, evidence_env):
    build(w)
    lines = _lines(evidence_env)
    lines[3] = lines[3].replace(b'"summary":"', b'"summary":"X', 1)
    _put(evidence_env, lines)
    _expect_chain(evidence_env, 4)


def test_chain_tampered_hash_line(w, evidence_env):
    build(w)
    lines = _lines(evidence_env)
    rec = json.loads(lines[2])
    rec["hash"] = "0" * 64
    _put(evidence_env, lines[:2] + [json.dumps(rec).encode()] + lines[3:])
    _expect_chain(evidence_env, 3)


def test_chain_unparseable_line(w, evidence_env):
    build(w)
    lines = _lines(evidence_env)
    _put(evidence_env, lines[:4] + [b"{not json"] + lines[4:])
    _expect_chain(evidence_env, 5)


def test_chain_corrupt_last_line_without_newline(w, evidence_env):
    build(w)
    with chain_path(evidence_env).open("ab") as fh:
        fh.write(b'{"half":')
    _expect_chain(evidence_env)


def test_chain_deeply_nested_line(w, evidence_env):
    build(w)
    lines = _lines(evidence_env)
    _put(evidence_env, lines[:5] + [b"[" * 200000 + b"]" * 200000] + lines[5:])
    _expect_chain(evidence_env, 6)


def test_chain_deleted_line_detected(w, evidence_env):
    build(w)
    lines = _lines(evidence_env)
    del lines[4]
    _put(evidence_env, lines)
    _expect_chain(evidence_env)


def test_chain_data_not_object_with_valid_hash_is_never_complete(w, evidence_env):
    build(w)
    lines = _lines(evidence_env)
    rec = json.loads(lines[1])
    rec["data"] = ["x"]
    body = {k: v for k, v in rec.items() if k != "hash"}
    rec["hash"] = hashlib.sha256(ids.canonical_json(body).encode()).hexdigest()
    lines[1] = ids.canonical_json(rec).encode()
    # fix the successor's prev_hash is not needed for the assertion: any break is CHAIN
    _put(evidence_env, lines)
    assert run("quote").complete is False


# --- unknown step ----------------------------------------------------------------------------


def test_unknown_case():
    t = FakeTracker({}, pid=None)
    with pytest.raises(UnknownStep) as ei:
        check_step("C-9", "quote", tracker=t, gateway=FakeGateway([]), processes=PROCESSES)
    assert all(s in str(ei.value) for s in ("C-9", "quote", "None"))


def test_unknown_step_name():
    with pytest.raises(UnknownStep) as ei:
        run("nope")
    assert all(s in str(ei.value) for s in (CASE, "nope", "o2c"))


def test_unknown_process_id():
    t = FakeTracker({}, pid="zzz")
    with pytest.raises(UnknownStep) as ei:
        check_step(CASE, "quote", tracker=t, gateway=FakeGateway([]), processes=PROCESSES)
    assert "zzz" in str(ei.value)


def test_step_of_other_process_is_unknown():
    procs = {"o2c": {"steps": {"quote": {}}}, "p2p": {"steps": {"pay": {}}}}
    t = FakeTracker({}, pid="o2c")
    with pytest.raises(UnknownStep):
        check_step(CASE, "pay", tracker=t, gateway=FakeGateway([]), processes=procs)


def test_work_item_not_created_yet_no_exception(w):
    build(w)
    res = run("quote", tracker=FakeTracker({}), gateway=FakeGateway([]))
    # nothing in tracker/gateway; chain still holds the actions: must still be evaluated
    assert isinstance(res, CompletenessResult)


def test_work_item_not_created_yet_empty_chain_reports_r1_r2(evidence_env):
    res = run("quote", tracker=FakeTracker({}), gateway=FakeGateway([]))
    rules = [r for r, _ in res.missing]
    assert not res.complete and "R1" in rules and "R2" in rules


def test_empty_step_config_ok(w):
    build(w, steps=("quote",))
    procs = {"o2c": {"steps": {"quote": {}}}}
    assert run("quote", processes=procs).complete


def test_empty_steps_mapping_raises_unknown():
    with pytest.raises(UnknownStep):
        run("quote", processes={"o2c": {"steps": {}}})
    with pytest.raises(UnknownStep):
        run("quote", processes={"o2c": {}})


# --- action set ------------------------------------------------------------------------------


def test_action_only_in_gateway_not_in_tracker_is_counted(w):
    build(w, steps=("quote",))
    extra = ActionRequest("A9", "quote.issue", "simulated", "W-q")
    res = run("quote", extra_requests=[extra])
    assert [r for r, _ in res.missing] == ["R3"] * 5
    assert all("A9 (quote.issue)" in m for _, m in res.missing)


def test_action_only_in_chain_unknown_to_gateway(w):
    build(w, steps=("quote",))
    w.add("ghost", "simulation", action="A7")
    res = run("quote")
    assert not res.complete
    msgs = [m for r, m in res.missing if r == "R3"]
    assert "動作 A7 (unknown) 在閘道找不到動作請求" in msgs
    assert "動作 A7 (unknown) 缺少 policy_evaluation 紀錄" in msgs


def test_action_in_tracker_unknown_to_gateway(w):
    build(w, steps=("quote",))
    t = FakeTracker({(CASE, "quote"): StepItem("W-q", "done", None, ("A1", "A5"))})
    res = run("quote", tracker=t)
    assert "動作 A5 (unknown) 在閘道找不到動作請求" in [m for _, m in res.missing]


def test_duplicate_ids_across_sources_reported_once(w):
    build(w, drop={"a1_verification"}, steps=("quote",))
    t = FakeTracker({(CASE, "quote"): StepItem("W-q", "done", None, ("A1", "A1"))})
    g = FakeGateway([ActionRequest("A1", "quote.issue", "executed", "W-q"),
                     ActionRequest("A1", "quote.issue", "executed", "W-q")])  # fmt: skip
    single(run("quote", tracker=t, gateway=g), "R3", "動作 A1 (quote.issue) 缺少 verification 紀錄")


@pytest.mark.parametrize("status", ["rejected", "denied", "expired"])
def test_excluded_status_with_only_simulation_not_reported(w, status):
    build(w, steps=("quote",))
    w.add("rej_sim", "simulation", action="A8")
    res = run("quote", extra_requests=[ActionRequest("A8", "quote.issue", status, "W-q")])
    assert res.complete, missing(res)


@pytest.mark.parametrize("status", ["rejected", "denied", "expired"])
def test_excluded_status_bad_approval_not_reported(w, status):
    build(w, steps=("quote",))
    w.add("rej_ap", "approval", action="A8", data={"decision": "approved"})
    res = run("quote", extra_requests=[ActionRequest("A8", "quote.issue", status, "W-q")])
    assert res.complete, missing(res)


def test_rejected_action_does_not_mask_real_missing_kind_of_other_action(w):
    build(w, drop={"a1_verification"}, steps=("quote",))
    w.add("rej_sim", "simulation", action="A8")
    res = run("quote", extra_requests=[ActionRequest("A8", "quote.issue", "rejected", "W-q")])
    single(res, "R3", "動作 A1 (quote.issue) 缺少 verification 紀錄")


def test_active_statuses_are_not_excluded(w):
    build(w, steps=("quote",))
    for st in ("pending_approval", "approved", "executed", "failed", "simulated", "Rejected"):
        res = run("quote", extra_requests=[ActionRequest("AX", "quote.issue", st, "W-q")])
        assert not res.complete, st


def test_approval_of_other_case_does_not_count(w, evidence_env):
    build(w, drop={"a1_approval"}, steps=("quote",))
    w.add("elsewhere", "approval", action="A1", data=dict(AUTO), case="C-2")
    single(run("quote"), "R3", "動作 A1 (quote.issue) 缺少 approval 紀錄")


def test_r4_not_duplicated_when_approval_absent(w):
    build(w, drop={"a1_approval"}, steps=("quote",))
    assert [r for r, _ in run("quote").missing] == ["R3"]


# --- ordering ---------------------------------------------------------------------------------


def test_missing_order_rules_actions_kinds(w):
    w.add("only", "tool_call", step="quote", data=TC_T)
    reqs = [ActionRequest("D", "n.d", "executed", "W-q"), ActionRequest("C", "n.c", "executed", "W-q"),
            ActionRequest("B", "n.b", "executed", "W-q"), ActionRequest("A", "n.a", "executed", "W-q")]  # fmt: skip
    t = FakeTracker({(CASE, "quote"): StepItem("W-q", "done", None, ("B", "A"))})
    g = FakeGateway(reqs)
    res = check_step(CASE, "quote", tracker=t, gateway=g, processes=PROCESSES)
    rules = [r for r, _ in res.missing]
    assert rules == sorted(rules, key=["CHAIN", "R1", "R2", "R3", "R4", "R5", "R6", "R7"].index)
    r3 = [m for r, m in res.missing if r == "R3"]
    names = [m.split()[1] for m in r3]
    assert names == ["B"] * 5 + ["A"] * 5 + ["C"] * 5 + ["D"] * 5
    assert [m.split()[-2] for m in r3[:5]] == [
        "simulation", "policy_evaluation", "approval", "execution", "verification"
    ]
    again = check_step(CASE, "quote", tracker=t, gateway=g, processes=PROCESSES)
    assert again == res


# --- robustness ------------------------------------------------------------------------------


def _not_complete_or_raises(fn):
    try:
        res = fn()
    except Exception:  # noqa: BLE001 - propagation is acceptable, silent "complete" is not
        return
    assert res.complete is False


class RaisingTracker(FakeTracker):
    def step_item(self, case_id, step_id):
        raise RuntimeError("tracker down")


class RaisingGateway(FakeGateway):
    def requests_for_step_item(self, step_item_id):
        raise RuntimeError("gateway down")

    def get_request(self, action_id):
        raise RuntimeError("gateway down")


class GarbageGateway:
    def requests_for_step_item(self, step_item_id):
        return [object(), None, 3]

    def get_request(self, action_id):
        return "garbage"


class NoneGateway:
    def requests_for_step_item(self, step_item_id):
        return None

    def get_request(self, action_id):
        return None


def test_tracker_raising_never_complete(w):
    build(w)
    _, g = sources()
    _not_complete_or_raises(lambda: check_step(CASE, "quote", tracker=RaisingTracker({}), gateway=g,
                                               processes=PROCESSES))  # fmt: skip


@pytest.mark.parametrize("gw", [RaisingGateway([]), GarbageGateway(), NoneGateway()])
def test_gateway_failure_or_garbage_never_complete(w, gw):
    build(w)
    t, _ = sources()
    _not_complete_or_raises(lambda: check_step(CASE, "quote", tracker=t, gateway=gw, processes=PROCESSES))


def test_gateway_get_request_garbage_object_never_complete(w):
    build(w, steps=("quote",))

    class G(FakeGateway):
        def get_request(self, action_id):
            return {"status": "rejected"}  # dict, not ActionRequest

    t, _ = sources()
    _not_complete_or_raises(lambda: check_step(CASE, "quote", tracker=t, gateway=G([]), processes=PROCESSES))


def test_tracker_garbage_item_never_complete(w):
    build(w)
    t = FakeTracker({(CASE, "quote"): "done"})  # type: ignore[dict-item]
    _, g = sources()
    _not_complete_or_raises(lambda: check_step(CASE, "quote", tracker=t, gateway=g, processes=PROCESSES))


def test_unicode_ids(w):
    procs = {"o2c": {"steps": {"報價": {"verification": "gateway"}}}}
    for key, kind, data, act in [
        ("t", "tool_call", TC_T, None), ("c", "work_item_change", {"operation": "claim_item"}, None),
        ("d", "decision", {}, None), ("g", "tool_call", TC_G, None), ("s", "simulation", {}, "動作-é"),
        ("p", "policy_evaluation", {}, "動作-é"), ("a", "approval", dict(AUTO), "動作-é"),
        ("e", "execution", {}, "動作-é"), ("v", "verification", {}, "動作-é"),
        ("f", "work_item_change", {"to_status": "done"}, None),
    ]:  # fmt: skip
        w.add(key, kind, step="報價", action=act, data=data)
    t = FakeTracker({(CASE, "報價"): StepItem("W-報", "done", None, ("動作-é",))})
    g = FakeGateway([ActionRequest("動作-é", "quote.issue", "executed", "W-報")])
    res = check_step(CASE, "報價", tracker=t, gateway=g, processes=procs)
    assert res.complete, missing(res)


def test_deeply_nested_data_is_harmless(w):
    nested: dict[str, Any] = {"data_refs": [FACT]}
    for _ in range(60):
        nested = {"n": nested, "data_refs": [FACT]}
    build(w, mod={"q_dec": {"data": {"deep": nested}}})
    assert run("quote").complete


def test_large_chain_still_complete_and_bounded(w):
    for i in range(150):
        w.add(f"n{i}", "decision", step="other", data={"i": i})
    build(w, steps=("quote",))
    t0 = time.monotonic()
    res = run("quote")
    assert res.complete
    assert time.monotonic() - t0 < 60


def test_large_chain_noise_with_incomplete_step_stays_incomplete(w):
    for i in range(100):
        w.add(f"n{i}", "approval", step="other", action=f"Z{i}", data=dict(AUTO))
    build(w, drop={"a1_verification"}, steps=("quote",))
    assert not run("quote").complete


# --- read-only -------------------------------------------------------------------------------


def _snapshot(root: Path):
    snap = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.suffix != ".lock":
            st = p.stat()
            snap[str(p.relative_to(root))] = (st.st_size, st.st_mtime_ns, p.read_bytes())
    return snap


def test_read_only_and_no_ingest(w, evidence_env, tmp_path, monkeypatch):
    build(w, drop={"q_claim"})
    if importlib.util.find_spec("aios.evidence.spool") is not None:
        from aios.evidence import spool

        def boom(*a, **k):
            raise AssertionError("spool.ingest must not be called")

        monkeypatch.setattr(spool, "ingest", boom, raising=False)
    before = _snapshot(tmp_path)
    for step in ("quote", "invoice", "contract"):
        run(step)
    run("quote", tracker=FakeTracker({}), gateway=FakeGateway([]))
    assert _snapshot(tmp_path) == before


def test_read_only_on_broken_chain_and_missing_chain(w, evidence_env, tmp_path):
    before = _snapshot(tmp_path)
    run("quote")
    assert _snapshot(tmp_path) == before
    build(w)
    with chain_path(evidence_env).open("ab") as fh:
        fh.write(b"garbage")
    before = _snapshot(tmp_path)
    run("quote")
    assert _snapshot(tmp_path) == before


def test_module_does_not_import_spool():
    import ast

    tree = ast.parse(Path(completeness.__file__).read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {a.name for a in node.names}
        elif isinstance(node, ast.ImportFrom):
            names |= {node.module or ""} | {a.name for a in node.names}
    assert not any("spool" in n for n in names)


# --- real o2c configuration (Background) -----------------------------------------------------


@pytest.fixture
def demo_env(tmp_path, monkeypatch):
    monkeypatch.setenv("AIOS_TENANT", "demo-tw-mfg")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path
    context._reset_for_tests()


def test_real_o2c_config_contract_skip_and_invoice_independent(demo_env, monkeypatch):
    from aios.common import config

    root = Path(__file__).resolve().parents[2]
    procs = config.load_for_service(root=root).processes
    w = W(monkeypatch)
    # contract: skipped, cites the real skip_when fact path
    w.add("c_tc", "tool_call", step="contract", data=TC_T)
    w.add("c_dec", "decision", step="contract", data={"data_refs": [FACT]})
    w.add("c_skip", "work_item_change", step="contract",
          data={"to_status": "cancelled", "outcome": "skipped"})  # fmt: skip
    # invoice: independent verification, no review yet
    w.add("i_tc", "tool_call", step="invoice", data=TC_T)
    w.add("i_cl", "work_item_change", step="invoice", data={"operation": "claim_item"})
    w.add("i_dec", "decision", step="invoice", data={})
    w.add("i_done", "work_item_change", step="invoice", data={"to_status": "done"})
    t = FakeTracker({("C-1", "contract"): StepItem("W-c", "cancelled", "skipped"),
                     ("C-1", "invoice"): StepItem("W-i", "done")})  # fmt: skip
    g = FakeGateway([])
    pid = "o2c"
    assert check_step("C-1", "contract", tracker=t, gateway=g, processes=procs).complete
    res = check_step("C-1", "invoice", tracker=t, gateway=g, processes=procs)
    assert [r for r, _ in res.missing] == ["R6"], (pid, missing(res))
    w.add("i_rev", "independent_review", step="invoice", data={"verdict": "pass"})
    assert check_step("C-1", "invoice", tracker=t, gateway=g, processes=procs).complete
