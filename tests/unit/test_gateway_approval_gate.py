"""Approval gate evaluation and tiered approvers (XAIOS-59; gateway.md section 5, D30).

The demo policy is read from a temporary copy of the repository configuration (``repo_copy``);
modes and escalation shapes that the demo tenant does not use are given as gates built here and
evaluated against the demo tenant's level rules.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from aios.common import context
from aios.common.conditions import ConditionError
from aios.common.config import validate
from aios.common.errors import ToolError
from aios.gateway import engine, policy

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
T = f"config/tenants/{TENANT}/"
APPROVALS = T + "policy/approvals.yaml"
LEVEL_RULES = yaml.safe_load((REPO / T / "policy/autonomy.yaml").read_text(encoding="utf-8"))["level_rules"]


@pytest.fixture(autouse=True)
def tenant_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path / "data" / TENANT
    context._reset_for_tests()


def _start(root: Path) -> engine.Gateway:
    return engine.start(erp=object(), tracker=object(), root=root)


@pytest.fixture
def gateway(repo_copy: Path) -> engine.Gateway:
    return _start(repo_copy)


def _quote(gateway: engine.Gateway, **derived: Any) -> policy.GateDecision:
    facts = {"amount_twd": 500000, "discount_pct": 0, "margin_pct": 30, **derived}
    return gateway.evaluate_gate("quote.issue", payload={}, derived=facts, case={})


# --- quote.issue tiers and boundaries (demo policy) ----------------------------------------------


@pytest.mark.parametrize("number", [str, float], ids=["decimal", "float"])
@pytest.mark.parametrize(
    ("discount", "margin", "required", "role"),
    [
        ("10", "15", False, None),
        ("10.01", "30", True, "sales_manager"),
        ("15", "30", True, "sales_manager"),
        ("20", "10", True, "sales_manager"),
        ("20.01", "30", True, "finance_manager"),
        ("0", "14.99", True, "sales_manager"),
        ("0", "9.99", True, "finance_manager"),
        ("15", "9", True, "finance_manager"),
    ],
)
def test_quote_tiers(
    gateway: engine.Gateway, number: type, discount: str, margin: str, required: bool, role: str | None
) -> None:
    convert = Decimal if number is str else float
    decision = _quote(gateway, discount_pct=convert(discount), margin_pct=convert(margin))
    assert decision.approval_required is required
    if required:
        assert decision.approver_role == role


@pytest.mark.parametrize(("amount", "required"), [(1000000, False), (1000001, True)])
def test_amount_condition_is_unchanged(gateway: engine.Gateway, amount: int, required: bool) -> None:
    decision = _quote(gateway, amount_twd=amount)
    assert decision.approval_required is required
    assert decision.approver_role == "sales_manager"


@pytest.mark.parametrize("fact", ["discount_pct", "margin_pct"])
@pytest.mark.parametrize("how", ["absent", "null"])
def test_a_missing_fact_takes_the_higher_tier(gateway: engine.Gateway, fact: str, how: str) -> None:
    derived: dict[str, Any] = {"amount_twd": 500000, "discount_pct": 0, "margin_pct": 30}
    if how == "absent":
        del derived[fact]
    else:
        derived[fact] = None
    decision = gateway.evaluate_gate("quote.issue", payload={}, derived=derived, case={})
    assert decision.approval_required is True
    assert decision.approver_role == "finance_manager"
    clauses = decision.data["escalations"][0]["clauses"]
    [clause] = [c for c in clauses if c["fact"] == f"derived.{fact}"]
    assert clause["missing"] is True
    assert clause["result"] is True
    assert clause["actual"] is None


def test_a_fact_missing_only_from_when_still_requires_approval(gateway: engine.Gateway) -> None:
    decision = _quote(gateway, amount_twd=None)  # no escalation reads the amount
    assert (decision.approval_required, decision.approver_role) == (True, "sales_manager")
    assert decision.data["matched_escalations"] == []


def test_decimal_boundary(gateway: engine.Gateway) -> None:
    discount = (1 - Decimal("5.85") / Decimal("6.5")) * 100
    assert discount == 10
    assert _quote(gateway, discount_pct=discount).approval_required is False
    for above in (Decimal("10.0000001"), Decimal("10.0000000000000000000001")):
        decision = _quote(gateway, discount_pct=above)
        assert (decision.approval_required, decision.approver_role) == (True, "sales_manager")
    below = _quote(gateway, margin_pct=Decimal("14.9999999999999999999999"))
    assert (below.approval_required, below.approver_role) == (True, "sales_manager")


@pytest.mark.parametrize(
    "bad",
    [Decimal("NaN"), Decimal("Infinity"), float("nan"), float("inf"), "15"],
    ids=["nan", "inf", "float-nan", "float-inf", "text"],
)
@pytest.mark.parametrize("level", [3, 2], ids=["conditional", "downgraded-to-required"])
def test_a_value_that_cannot_be_compared_gives_no_decision(
    gateway: engine.Gateway, tenant_dir: Path, bad: Any, level: int
) -> None:
    (tenant_dir / "gateway" / "autonomy_state.json").write_text(
        json.dumps({"quote.issue": level}), encoding="utf-8"
    )
    with pytest.raises(ConditionError):
        _quote(gateway, discount_pct=bad)


# --- effective mode ------------------------------------------------------------------------------

NEVER = {"any": [{"fact": "derived.x", "op": "gt", "value": 100}]}
ALWAYS = {"any": [{"fact": "derived.x", "op": "gt", "value": 0}]}


def _evaluate(gate: dict[str, Any], level: int = 3) -> policy.GateDecision:
    return policy.evaluate_gate(
        gate, level=level, level_rules=LEVEL_RULES, policy_version="v-test", facts={"derived": {"x": 1}}
    )


def _gate(mode: str, **extra: Any) -> dict[str, Any]:
    gate: dict[str, Any] = {"mode": mode, "approver_role": "role_default", **extra}
    if mode == "conditional":
        gate.setdefault("when", NEVER)
    return gate


@pytest.mark.parametrize(
    ("mode", "level", "required"),
    [
        ("required", 3, True),
        ("conditional", 3, False),
        ("conditional", 2, True),
        ("conditional", 1, True),
        ("off", 4, False),
        ("off", 3, True),
    ],
)
def test_effective_mode(mode: str, level: int, required: bool) -> None:
    extra = {} if mode == "off" else {"escalations": [{"when": NEVER, "approver_role": "role_up"}]}
    decision = _evaluate(_gate(mode, **extra), level)
    assert decision.approval_required is required
    assert decision.approver_role == "role_default"
    assert decision.data["configured_mode"] == mode
    assert decision.data["effective_level"] == level


def test_runtime_downgrade_reaches_the_evaluation(gateway: engine.Gateway, tenant_dir: Path) -> None:
    assert _quote(gateway).approval_required is False
    (tenant_dir / "gateway" / "autonomy_state.json").write_text('{"quote.issue": 2}', encoding="utf-8")
    decision = _quote(gateway)
    assert decision.approval_required is True
    assert (decision.data["effective_mode"], decision.data["effective_level"]) == ("required", 2)


def test_required_mode_still_takes_the_role_from_the_escalation() -> None:
    decision = _evaluate(_gate("required", escalations=[{"when": ALWAYS, "approver_role": "role_up"}]))
    assert (decision.approval_required, decision.approver_role) == (True, "role_up")


def test_escalations_alone_require_approval_and_the_first_one_wins() -> None:
    escalations = [
        {"when": NEVER, "approver_role": "role_zero"},
        {"when": ALWAYS, "approver_role": "role_one"},
        {"when": ALWAYS, "approver_role": "role_two"},
    ]
    decision = _evaluate(_gate("conditional", escalations=escalations))
    assert decision.data["when"]["result"] is False
    assert (decision.approval_required, decision.approver_role) == (True, "role_one")
    assert decision.data["matched_escalations"] == [
        {"index": 1, "approver_role": "role_one"},
        {"index": 2, "approver_role": "role_two"},
    ]


def test_conditional_gate_without_when_gives_no_decision() -> None:
    with pytest.raises(ConditionError):
        _evaluate({"mode": "conditional", "approver_role": "role_default"})


def test_unknown_action_is_refused(gateway: engine.Gateway) -> None:
    with pytest.raises(ToolError) as info:
        gateway.evaluate_gate("no.such", payload={}, derived={}, case={})
    assert info.value.code == "UNKNOWN_ACTION"


# --- approver eligibility ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("selected", "decider", "allowed"),
    [
        ("sales_manager", "sales_manager", True),
        ("finance_manager", "finance_manager", True),
        ("finance_manager", "sales_manager", False),
        ("sales_manager", "finance_manager", False),
    ],
)
def test_decider_must_hold_the_selected_role(selected: str, decider: str, allowed: bool) -> None:
    assert policy.may_decide(selected, [decider]) is allowed


def test_eligibility_follows_the_selected_role_not_the_gate_role(gateway: engine.Gateway) -> None:
    selected = _quote(gateway, discount_pct=25).approver_role
    assert gateway.approvals["gates"]["quote.issue"]["approver_role"] == "sales_manager"
    assert not policy.may_decide(selected, ["sales_manager"])
    assert policy.may_decide(selected, ["sales_manager", "finance_manager"])
    assert not policy.may_decide(selected, [])
    assert not policy.may_decide(selected, "finance_manager_assistant")  # not a collection of roles


# --- policy_evaluation content -------------------------------------------------------------------


def test_policy_evaluation_data(gateway: engine.Gateway) -> None:
    decision = _quote(gateway, discount_pct=Decimal("20.0100"), margin_pct=30.5)
    data = decision.data
    assert json.loads(json.dumps(data, allow_nan=False)) == data
    assert {k: data[k] for k in ("configured_mode", "effective_mode", "effective_level")} == {
        "configured_mode": "conditional",
        "effective_mode": "conditional",
        "effective_level": 3,
    }
    assert data["policy_version"] == gateway.approvals["policy_version"]
    assert data["approval_required"] is True
    assert data["approver_role"] == "finance_manager"
    assert [(c["fact"], c["op"], c["threshold"], c["actual"], c["result"], c["missing"]) for c in data["when"]["clauses"]] == [
        ("derived.amount_twd", "gt", 1000000, 500000, False, False),
        ("derived.discount_pct", "gt", 10, "20.0100", True, False),
        ("derived.margin_pct", "lt", 15, 30.5, False, False),
    ]
    [escalation] = data["escalations"]
    assert (escalation["approver_role"], escalation["result"]) == ("finance_manager", True)
    assert [(c["fact"], c["op"], c["threshold"], c["actual"], c["result"], c["missing"]) for c in escalation["clauses"]] == [
        ("derived.discount_pct", "gt", 20, "20.0100", True, False),
        ("derived.margin_pct", "lt", 10, 30.5, False, False),
    ]
    assert data["matched_escalations"] == [{"index": 0, "approver_role": "finance_manager"}]


def test_policy_evaluation_data_does_not_share_the_policy_lists(gateway: engine.Gateway) -> None:
    decision = gateway.evaluate_gate(
        "message.send", payload={"template": "free_text"}, derived={}, case={}
    )
    decision.data["when"]["clauses"][0]["threshold"].clear()
    assert gateway.approvals["gates"]["message.send"]["when"]["any"][0]["value"]


# --- configuration that must be refused ----------------------------------------------------------

CASE_CLAUSE = {"any": [{"fact": "case.quote.amount_twd", "op": "gt", "value": 1}]}


def _escalation(doc: dict[str, Any]) -> dict[str, Any]:
    return doc["gates"]["quote.issue"]["escalations"][0]


def _undeclared(fact: str) -> Callable[[dict[str, Any]], None]:
    return lambda d: _escalation(d)["when"]["any"][0].update(fact=fact)


# (change to approvals.yaml, text that must be in an error)
BROKEN = {
    "off-with-escalations": (
        lambda d: d["gates"]["stock.reserve"].update(
            escalations=[{"when": CASE_CLAUSE, "approver_role": "finance_manager"}]
        ),
        "gate 'stock.reserve' mode 'off' must not declare escalations",
    ),
    "role-not-human": (
        lambda d: _escalation(d).update(approver_role="nobody"),
        "escalation approver_role 'nobody' is not a tenant human role",
    ),
    "undeclared-derived": (
        _undeclared("derived.no_such_fact"),
        "escalation uses fact 'derived.no_such_fact' that the action does not declare",
    ),
    "undeclared-payload": (
        _undeclared("payload.no_such_field"),
        "escalation uses fact 'payload.no_such_field' that the action does not declare",
    ),
    "no-role": (lambda d: _escalation(d).pop("approver_role"), "'approver_role' is a required property"),
    "no-when": (lambda d: _escalation(d).pop("when"), "'when' is a required property"),
    "empty-list": (
        lambda d: d["gates"]["quote.issue"].update(escalations=[]),
        "schema violation at gates/quote.issue/escalations",
    ),
    "unknown-key": (lambda d: _escalation(d).update(mode="off"), "'mode' was unexpected"),
    "not-a-mapping": (
        lambda d: d["gates"]["quote.issue"].update(escalations=["finance_manager"]),
        "schema violation at gates/quote.issue/escalations/0",
    ),
}


def _break_approvals(root: Path, change: Callable[[dict[str, Any]], Any]) -> None:
    path = root / APPROVALS
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(doc)
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="")


@pytest.mark.parametrize("name", BROKEN)
def test_broken_escalations_fail_validation_and_startup(
    name: str, repo_copy: Path, tenant_dir: Path
) -> None:
    change, reason = BROKEN[name]
    _break_approvals(repo_copy, change)
    errors = validate(repo_copy, TENANT).errors
    assert any(reason in e for e in errors), errors
    with pytest.raises(engine.GatewayStartupError) as info:
        _start(repo_copy)
    assert any(reason in r for r in info.value.reasons), info.value.reasons
    assert not (tenant_dir / "gateway" / "actions.sqlite").exists()


def test_case_facts_in_an_escalation_are_accepted(repo_copy: Path) -> None:
    _break_approvals(repo_copy, lambda d: _escalation(d).update(when=CASE_CLAUSE))
    assert validate(repo_copy, TENANT).errors == []


# --- shipped configuration -----------------------------------------------------------------------


def test_shipped_configuration_is_valid() -> None:
    assert validate(REPO).errors == []


def test_business_rules_match_the_quote_thresholds(gateway: engine.Gateway) -> None:
    """The no-approval limits agents read as guidance are the ones the gate enforces."""
    clauses = gateway.approvals["gates"]["quote.issue"]["when"]["any"]
    thresholds = {(c["fact"], c["op"]): c["value"] for c in clauses}
    pricing = gateway.business_rules["pricing"]
    assert thresholds[("derived.discount_pct", "gt")] == pricing["max_discount_pct_without_approval"]
    assert thresholds[("derived.margin_pct", "lt")] == pricing["min_margin_pct"]
