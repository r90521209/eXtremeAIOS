"""``simulate_action`` after the pre-checks (XAIOS-92, gateway.md section 2 steps 3 to 9).

The engine is exercised with a test-double action module for ``quote.issue`` (installed in
``sys.modules``) and a double ERP adapter; the configuration is the repository's, the tracker,
evidence and store live in ``tmp_path``. ``tests/unit/test_gateway_simulate_erp.py`` runs the real
``create_quotation`` preview once against the mock ERP.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
import types
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.gateway import engine, simulate
from aios.gateway.actions import InvariantResult
from aios.gateway.simulate import PreviewRejected

TENANT = "demo-tw-mfg"
SALES = "o2c-sales"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
ACTION = "quote.issue"
MODULE = "aios.gateway.actions.quote_issue"
INVARIANTS = ["customer_active", "products_exist", "list_price_basis", "payment_terms_allowed", "validity_window"]
PAYLOAD = {
    "customer_id": "C-1001",
    "lines": [{"product_id": "P-CN-0401", "qty": 100}],
    "payment_terms": "eom30",
    "valid_until": "2026-12-31",
}
SMALL = {"amount_twd": Decimal(500000), "discount_pct": Decimal(5), "margin_pct": Decimal(30)}
BIG = {"amount_twd": Decimal(2000000), "discount_pct": Decimal(5), "margin_pct": Decimal(30)}


class Double:
    """The test-double action module of quote.issue; every call is recorded."""

    def __init__(self) -> None:
        self.derived: Any = dict(SMALL)
        self.results: Any = [InvariantResult(name, True) for name in INVARIANTS]
        self.derive_error: Exception | None = None
        self.check_error: Exception | None = None
        self.calls: list[tuple[str, Any]] = []
        self.mutate = False

    def derive(self, payload: dict[str, Any], erp: Any, rules: Any) -> Any:
        self.calls.append(("derive", payload))
        if self.mutate:
            payload["customer_id"] = "C-HACKED"
        if self.derive_error:
            raise self.derive_error
        return self.derived

    def check_invariants(self, payload: Any, derived: Any, erp: Any, rules: Any) -> Any:
        self.calls.append(("check_invariants", derived))
        if self.check_error:
            raise self.check_error
        return self.results


class FakeErp:
    """The ERP adapter double: records previews; ``outcome`` may raise."""

    def __init__(self) -> None:
        self.previews: list[dict[str, Any]] = []
        self.outcome: Callable[[], Any] | None = None

    def preview(self, erp_op: str, payload: Any, derived: Any, *, case_id: str) -> dict[str, Any]:
        self.previews.append({"erp_op": erp_op, "payload": payload, "derived": derived, "case_id": case_id})
        if self.outcome is not None:
            return self.outcome()
        return {"document_type": "quotation", "document_id": "PREVIEW"}


class Tracker:
    def __init__(self, adapter: LocalTrackerAdapter) -> None:
        self.adapter = adapter

    def get_item(self, item_id: str) -> dict[str, Any]:
        return {"item": self.adapter.get(item_id), "comments": []}


class Env:
    def __init__(self, data_dir: Path, ticking: clock.FixedClock, monkeypatch: pytest.MonkeyPatch) -> None:
        self.data_dir = data_dir
        self.clock = ticking
        self.monkeypatch = monkeypatch
        self.adapter = LocalTrackerAdapter()
        self.erp = FakeErp()
        self.double = Double()
        self.install(self.double)
        self.gateway = engine.start(erp=self.erp, tracker=Tracker(self.adapter))
        self.case_id = self.adapter.create("case", {"process_id": "o2c", "title": "case-1"}, "case-1").item["id"]
        lease = {"holder": SALES, "run_id": "run-claim", "expires_at": (NOW + timedelta(minutes=20)).isoformat()}
        self.step_id = self.adapter.create(
            "step",
            {"case_id": self.case_id, "process_id": "o2c", "step_id": "quote", "role": "sales",
             "status": "in_progress", "lease": lease},
            "s",
        ).item["id"]

    def install(self, double: Double | None) -> None:
        if double is None:
            self.monkeypatch.delitem(sys.modules, MODULE, raising=False)
            self.monkeypatch.setitem(sys.modules, MODULE, None)  # import raises ModuleNotFoundError
            return
        module = types.ModuleType(MODULE)
        module.derive = double.derive
        module.check_invariants = double.check_invariants
        module.verify = lambda *a: None
        self.monkeypatch.setitem(sys.modules, MODULE, module)

    def args(self, **changes: Any) -> dict[str, Any]:
        return {
            "actor": SALES,
            "run_id": "run-arg",
            "case_id": self.case_id,
            "step_item_id": self.step_id,
            "action_type": ACTION,
            "payload": json.loads(json.dumps(PAYLOAD)),
            **changes,
        }

    def simulate(self, **changes: Any) -> dict[str, Any]:
        return self.gateway.simulate_action(**self.args(**changes))

    def records(self) -> list[dict[str, Any]]:
        db = sqlite3.connect(self.data_dir / "gateway" / "actions.sqlite")
        try:
            return [json.loads(r[0]) for r in db.execute("SELECT record FROM action_requests ORDER BY rowid")]
        finally:
            db.close()

    def evidence(self, *kinds: str) -> list[dict[str, Any]]:
        return chain.read(self.case_id, kinds=list(kinds) or None)

    def gate(self, **gate: Any) -> None:
        self.monkeypatch.setitem(self.gateway.approvals["gates"], ACTION, gate)

    def nothing_created(self) -> None:
        assert self.records() == []
        assert self.evidence("simulation", "policy_evaluation") == []


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    with clock.use_clock(clock.FixedClock(NOW)) as ticking:
        yield Env(tmp_path / TENANT, ticking, monkeypatch)
    context._reset_for_tests()


# --- all checks pass ----------------------------------------------------------------------
def test_everything_passes_creates_a_simulated_record(env):
    result = env.simulate()
    assert set(result) == {"action_id", "state", "payload_hash", "derived", "invariant_results",
                           "approval_required", "approval_reason", "effect_preview"}
    assert result["state"] == "simulated"
    assert result["derived"] == {"amount_twd": "500000", "discount_pct": "5", "margin_pct": "30"}
    assert [r["id"] for r in result["invariant_results"]] == INVARIANTS
    assert all(r["passed"] for r in result["invariant_results"])
    assert result["approval_required"] is False and result["approval_reason"] == []
    assert result["effect_preview"] == {"document_type": "quotation", "document_id": "PREVIEW"}
    (record,) = env.records()
    assert record["action_id"] == result["action_id"]
    assert record["state"] == "simulated"
    assert (record["actor"], record["run_id"], record["case_id"], record["step_item_id"]) == (
        SALES, "run-arg", env.case_id, env.step_id)
    assert record["policy_version"] == env.gateway.approvals["policy_version"]
    assert record["gate"]["mode"] == "conditional" and record["gate"]["approval_required"] is False
    assert record["gate"]["autonomy_level"] == 3
    for field in ("approval", "execution", "verification"):
        assert field not in record
    assert record["derived"] == result["derived"] and record["invariant_results"] == result["invariant_results"]


def test_the_module_gets_copies_and_cannot_change_what_is_stored(env):
    env.double.mutate = True
    result = env.simulate()
    (record,) = env.records()
    assert record["payload"]["customer_id"] == "C-1001"
    assert result["payload_hash"] == record["payload_hash"]
    assert env.erp.previews[0]["payload"]["customer_id"] == "C-1001"


# --- derived facts come from the gateway --------------------------------------------------
def test_a_wrong_amount_from_the_agent_does_not_replace_the_derived_one(env):
    env.double.derived = dict(BIG)
    payload = {**PAYLOAD, "amount_twd": 10, "total_twd": 10}
    result = env.simulate(payload=payload)
    assert Decimal(result["derived"]["amount_twd"]) == Decimal(2000000)
    assert env.records()[0]["derived"]["amount_twd"] == "2000000"
    assert result["approval_required"] is True
    assert any("derived.amount_twd" in reason for reason in result["approval_reason"])
    assert env.erp.previews[0]["derived"]["amount_twd"] == Decimal(2000000)


def test_a_payload_cannot_inject_derived_or_case_facts(env):
    env.double.derived = dict(BIG)
    payload = {**PAYLOAD, "derived": {"amount_twd": 1, "discount_pct": 0, "margin_pct": 99},
               "case": {"risk": "low"}}
    result = env.simulate(payload=payload)
    assert result["approval_required"] is True  # evaluated on the gateway's amount, not payload.derived
    assert result["derived"]["amount_twd"] == "2000000"


def test_case_facts_come_from_the_tracker_only(env):
    env.gate(mode="conditional", approver_role="sales_manager",
             when={"any": [{"fact": "case.risk", "op": "eq", "value": "high"}]})
    version = env.adapter.get(env.case_id)["version"]
    env.adapter.set_facts(env.case_id, {"risk": "high"}, version)
    payload = {**PAYLOAD, "case": {"risk": "low"}, "risk": "low"}
    assert env.simulate(payload=payload)["approval_required"] is True
    env.adapter.set_facts(env.case_id, {"risk": "low"}, env.adapter.get(env.case_id)["version"])
    payload = {**PAYLOAD, "case": {"risk": "high"}}
    assert env.simulate(payload=payload)["approval_required"] is False


def test_derived_decimals_keep_every_digit_in_response_record_and_evidence(env):
    exact = Decimal("1234567.8912345678912345678")
    env.double.derived = {**SMALL, "amount_twd": exact}
    result = env.simulate()
    assert Decimal(result["derived"]["amount_twd"]) == exact
    assert Decimal(env.records()[0]["derived"]["amount_twd"]) == exact
    (simulation,) = env.evidence("simulation")
    assert Decimal(simulation["data"]["derived"]["amount_twd"]) == exact
    (policy,) = env.evidence("policy_evaluation")
    amount = next(c for c in policy["data"]["when"]["clauses"] if c["fact"] == "derived.amount_twd")
    assert Decimal(amount["actual"]) == exact


@pytest.mark.parametrize(
    "derived",
    [
        {"amount_twd": Decimal(1), "discount_pct": Decimal(1)},  # missing a declared field
        {**SMALL, "extra": 1},  # a field nobody declared
        [1, 2],
        {**SMALL, "amount_twd": object()},
        {**SMALL, "amount_twd": float("nan")},
    ],
)
def test_a_derive_result_that_is_not_exactly_the_declared_facts_is_an_internal_error(env, derived):
    env.double.derived = derived
    with pytest.raises(ToolError) as caught:
        env.simulate()
    assert caught.value.code == "INTERNAL_ERROR"
    env.nothing_created()
    assert [e["data"]["code"] for e in env.evidence("exception")] == ["INTERNAL_ERROR"]


# --- invariants ---------------------------------------------------------------------------
def test_failed_invariants_reject_with_a_sentence_each_and_still_leave_evidence(env):
    env.double.results = [
        InvariantResult("customer_active", False, "Customer C-1001 is blocked."),
        InvariantResult("products_exist", True),
        {"id": "list_price_basis", "passed": False},  # no sentence given: the gateway writes one
        InvariantResult("payment_terms_allowed", True),
        InvariantResult("validity_window", True),
    ]
    result = env.simulate()
    assert result["state"] == "rejected"
    failed = {r["id"]: r["detail"] for r in result["invariant_results"] if not r["passed"]}
    assert set(failed) == {"customer_active", "list_price_basis"}
    assert failed["customer_active"] == "Customer C-1001 is blocked."
    assert "list_price_basis" in failed["list_price_basis"] and failed["list_price_basis"].strip()
    assert result["effect_preview"] == {}
    assert env.erp.previews == []
    (record,) = env.records()
    assert record["state"] == "rejected" and record["invariant_results"] == result["invariant_results"]
    assert len(env.evidence("simulation")) == 1 and len(env.evidence("policy_evaluation")) == 1
    assert env.evidence("simulation")[0]["data"]["state"] == "rejected"


def test_a_declared_invariant_without_a_result_counts_as_failed(env):
    env.double.results = [InvariantResult(name, True) for name in INVARIANTS if name != "validity_window"]
    result = env.simulate()
    assert result["state"] == "rejected"
    missing = [r for r in result["invariant_results"] if r["id"] == "validity_window"]
    assert len(missing) == 1 and missing[0]["passed"] is False and missing[0]["detail"].strip()
    assert [r["id"] for r in result["invariant_results"]] == INVARIANTS


@pytest.mark.parametrize(
    "results",
    [
        [InvariantResult("not_declared", True)],
        [InvariantResult("customer_active", True), InvariantResult("customer_active", True)],
        [{"id": "customer_active", "passed": "yes"}],
        [{"id": "customer_active", "passed": 1}],
        "customer_active",
        None,
    ],
)
def test_a_malformed_invariant_report_is_an_internal_error(env, results):
    env.double.results = results
    with pytest.raises(ToolError) as caught:
        env.simulate()
    assert caught.value.code == "INTERNAL_ERROR"
    env.nothing_created()


# --- modules and faults -------------------------------------------------------------------
def test_an_action_without_a_module_fails_and_leaves_evidence(env):
    env.install(None)
    with pytest.raises(ToolError) as caught:
        env.simulate()
    assert caught.value.code == "INTERNAL_ERROR"
    env.nothing_created()
    (record,) = env.evidence("exception")
    assert record["data"]["tool"] == "simulate_action" and record["data"]["action_type"] == ACTION
    assert env.erp.previews == []


@pytest.mark.parametrize("where", ["derive", "check", "preview"])
def test_erp_unavailable_is_returned_and_nothing_is_created(env, where):
    boom = ToolError("ERP_UNAVAILABLE", "ERP database cannot be read; retry later")
    if where == "derive":
        env.double.derive_error = boom
    elif where == "check":
        env.double.check_error = boom
    else:
        env.erp.outcome = lambda: (_ for _ in ()).throw(boom)
    with pytest.raises(ToolError) as caught:
        env.simulate()
    assert caught.value.code == "ERP_UNAVAILABLE" and caught.value.retryable
    env.nothing_created()


@pytest.mark.parametrize("where", ["derive", "check", "preview"])
@pytest.mark.parametrize("error", [RuntimeError("boom"), ToolError("SUSPENDED", "not my code"), KeyError("k")])
def test_an_unexpected_error_is_an_internal_error_with_evidence(env, where, error):
    if where == "derive":
        env.double.derive_error = error
    elif where == "check":
        env.double.check_error = error
    else:
        env.erp.outcome = lambda: (_ for _ in ()).throw(error)
    with pytest.raises(ToolError) as caught:
        env.simulate()
    assert caught.value.code == "INTERNAL_ERROR"
    env.nothing_created()
    assert len(env.evidence("exception")) == 1


# --- approval point -----------------------------------------------------------------------
def test_approval_depends_on_approval_required_and_not_on_the_approver_role(env):
    gate = env.gateway.approvals["gates"][ACTION]
    assert gate["approver_role"]  # the role exists, approval is still not needed
    result = env.simulate()
    assert result["approval_required"] is False
    assert env.records()[0]["gate"]["approval_required"] is False
    assert env.evidence("policy_evaluation")[0]["data"]["approver_role"] == gate["approver_role"]


def test_an_escalation_requires_approval_and_names_its_condition_and_role(env):
    env.double.derived = {**SMALL, "discount_pct": Decimal(25)}
    result = env.simulate()
    assert result["approval_required"] is True
    text = " | ".join(result["approval_reason"])
    assert "derived.discount_pct" in text and "escalation[0] -> finance_manager" in text
    (record,) = env.evidence("policy_evaluation")
    data = record["data"]
    assert data["approver_role"] == "finance_manager"
    assert data["matched_escalations"] == [{"index": 0, "approver_role": "finance_manager"}]
    assert data["effective_mode"] == "conditional" and data["policy_version"]
    assert env.records()[0]["gate"]["approver_role"] == "finance_manager"
    assert env.records()[0]["gate"]["matched_clauses"]


def test_a_required_gate_gives_a_reason_without_conditions(env):
    env.gate(mode="required", approver_role="sales_manager")
    result = env.simulate()
    assert result["approval_required"] is True and len(result["approval_reason"]) == 1


def test_a_missing_fact_counts_as_met(env):
    env.double.derived = {**SMALL, "amount_twd": None}
    result = env.simulate()
    assert result["approval_required"] is True
    assert "missing" in " ".join(result["approval_reason"])


def _policy_fault_condition(env: Env) -> None:
    env.gate(mode="conditional", approver_role="sales_manager",
             when={"any": [{"fact": "derived.amount_twd", "op": "gt", "value": "not a number"}]})


def _policy_fault_autonomy(env: Env) -> None:
    state = env.data_dir / "gateway"
    state.mkdir(parents=True, exist_ok=True)
    (state / "autonomy_state.json").write_text('{"quote.issue": 9}', encoding="utf-8", newline="")


@pytest.mark.parametrize("breakage", [_policy_fault_condition, _policy_fault_autonomy],
                         ids=["ConditionError", "AutonomyStateError"])
def test_a_policy_that_cannot_be_evaluated_rejects_and_never_means_no_approval(env, breakage):
    breakage(env)
    result = env.simulate()
    assert result["state"] == "rejected"
    assert result["approval_required"] is True
    assert len(result["approval_reason"]) == 1 and "could not be evaluated" in result["approval_reason"][0]
    assert result["effect_preview"] == {} and env.erp.previews == []
    (record,) = env.records()
    assert record["state"] == "rejected" and record["gate"] == {"approval_required": True}
    (policy,) = env.evidence("policy_evaluation")
    assert policy["data"]["error"]["type"] in ("ConditionError", "AutonomyStateError")
    assert policy["data"]["approval_required"] is True
    assert len(env.evidence("simulation")) == 1
    assert not [r for r in env.records() if r["state"] == "simulated"]


def test_a_downgrade_in_the_autonomy_state_is_used_for_the_gate(env):
    state = env.data_dir / "gateway"
    state.mkdir(parents=True, exist_ok=True)
    (state / "autonomy_state.json").write_text('{"quote.issue": 2}', encoding="utf-8", newline="")
    result = env.simulate()  # level 2 allows only 'required'
    assert result["approval_required"] is True
    assert env.records()[0]["gate"]["autonomy_level"] == 2


# --- ERP preview --------------------------------------------------------------------------
def test_an_erp_that_refuses_the_preview_rejects_the_request(env):
    def refuse() -> Any:
        raise PreviewRejected("reference", "reference: product 'P-X' does not exist")

    env.erp.outcome = refuse
    result = env.simulate()
    assert result["state"] == "rejected" and result["effect_preview"] == {}
    erp = [r for r in result["invariant_results"] if r["id"] == "erp_preview"]
    assert len(erp) == 1 and not erp[0]["passed"] and "P-X" in erp[0]["detail"]
    assert env.records()[0]["state"] == "rejected"
    (simulation,) = env.evidence("simulation")
    assert simulation["data"]["erp_rejection"]["check"] == "reference"
    assert len(env.evidence("policy_evaluation")) == 1


def test_the_preview_uses_the_verified_case_id_and_ignores_the_payload_one(env):
    result = env.simulate(payload={**PAYLOAD, "case_id": "CASE-OTHER"})
    assert env.erp.previews[0]["case_id"] == env.case_id
    assert env.records()[0]["case_id"] == env.case_id
    assert result["state"] == "simulated"
    assert all(r["case_id"] == env.case_id for r in env.evidence())


# --- payload hash -------------------------------------------------------------------------
def test_payload_hash_binds_the_content(env):
    a = {"customer_id": "C-1001", "lines": [{"product_id": "P-CN-0401", "qty": 100}],
         "payment_terms": "eom30", "valid_until": "2026-12-31"}
    b = {"valid_until": "2026-12-31", "payment_terms": "eom30",
         "lines": [{"qty": 100, "product_id": "P-CN-0401"}], "customer_id": "C-1001"}
    c = {**a, "valid_until": "2026-12-30"}
    hashes = [env.simulate(payload=p)["payload_hash"] for p in (a, b, c)]
    assert hashes[0] == hashes[1] != hashes[2]
    for record in env.records():
        text = json.dumps(record["payload"], sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        assert record["payload_hash"] == hashlib.sha256(text.encode("utf-8")).hexdigest()


def test_payload_hash_of_non_ascii_content_is_utf8_of_the_canonical_json(env):
    payload = {**PAYLOAD, "note": "報價é"}
    result = env.simulate(payload=payload)
    expected = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    assert result["payload_hash"] == expected


# --- evidence -----------------------------------------------------------------------------
def test_evidence_is_complete_and_chained(env):
    result = env.simulate()
    (simulation,) = env.evidence("simulation")
    (policy,) = env.evidence("policy_evaluation")
    for record in (simulation, policy):
        assert record["action_id"] == result["action_id"]
        assert record["step_id"] == "quote"
        assert record["actor"] == {"type": "agent", "id": SALES, "session_id": None} or record["actor"]["id"] == SALES
        assert record["data"]["run_id"] == "run-arg" and record["data"]["action_type"] == ACTION
    data = simulation["data"]
    assert (data["payload_hash"], data["state"], data["derived"], data["invariant_results"]) == (
        result["payload_hash"], "simulated", result["derived"], result["invariant_results"])
    data = policy["data"]
    assert data["policy_version"] == env.gateway.approvals["policy_version"]
    assert data["effective_level"] == 3 and data["configured_mode"] == "conditional"
    assert data["effective_mode"] == "conditional"
    assert [c["fact"] for c in data["when"]["clauses"]] == [
        "derived.amount_twd", "derived.discount_pct", "derived.margin_pct"]
    assert data["escalations"] and all(e["clauses"] for e in data["escalations"])
    assert chain.verify(env.case_id).ok


def test_a_simulation_whose_evidence_cannot_be_written_is_not_a_success(env):
    def broken(*args: Any, **kwargs: Any) -> str:
        raise OSError("disk full")

    env.monkeypatch.setattr(simulate.chain, "append", broken)
    with pytest.raises(ToolError) as caught:
        env.simulate()
    assert caught.value.code == "INTERNAL_ERROR"
    # the request exists, but it cannot be used: it is expired, not left as simulated
    assert [r["state"] for r in env.records()] == ["expired"]


def test_evidence_failing_on_the_second_record_is_also_an_error(env):
    real = chain.append
    calls: list[str] = []

    def second_fails(case_id: str, kind: str, *args: Any, **kwargs: Any) -> str:
        calls.append(kind)
        if kind == "simulation":
            raise OSError("disk full")
        return real(case_id, kind, *args, **kwargs)

    env.monkeypatch.setattr(simulate.chain, "append", second_fails)
    with pytest.raises(ToolError) as caught:
        env.simulate()
    assert caught.value.code == "INTERNAL_ERROR"
    assert calls[:2] == ["policy_evaluation", "simulation"]
    assert [r["state"] for r in env.records()] == ["expired"]


def test_a_rejected_request_stays_rejected_when_its_evidence_fails(env):
    env.double.results = [InvariantResult(name, False, "no") for name in INVARIANTS]

    def broken(*args: Any, **kwargs: Any) -> str:
        raise OSError("disk full")

    env.monkeypatch.setattr(simulate.chain, "append", broken)
    with pytest.raises(ToolError):
        env.simulate()
    assert [r["state"] for r in env.records()] == ["rejected"]


# --- other states of the platform ---------------------------------------------------------
def test_a_suspended_gateway_still_simulates(env):
    state = env.data_dir / "gateway"
    state.mkdir(parents=True, exist_ok=True)
    (state / "suspended.json").write_text("", encoding="utf-8", newline="")
    assert env.simulate()["state"] == "simulated"


def test_a_level_1_action_can_be_simulated(env):
    state = env.data_dir / "gateway"
    state.mkdir(parents=True, exist_ok=True)
    (state / "autonomy_state.json").write_text('{"quote.issue": 1}', encoding="utf-8", newline="")
    result = env.simulate()
    assert result["state"] == "simulated" and result["approval_required"] is True
    assert env.records()[0]["gate"]["autonomy_level"] == 1


def test_a_refused_call_still_creates_nothing_and_never_reaches_the_module(env):
    with pytest.raises(ToolError) as caught:
        env.simulate(actor="nobody")
    assert caught.value.code == "NOT_IN_ROSTER"
    assert env.double.calls == [] and env.erp.previews == []
    assert env.records() == []
