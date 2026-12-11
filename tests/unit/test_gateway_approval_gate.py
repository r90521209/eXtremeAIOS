"""Approval gate evaluation and tiered approvers (XAIOS-59; gateway.md section 5, D30).

The demo policy is read from a temporary copy of the repository configuration (``repo_copy``);
modes and escalation shapes that the demo tenant does not use are given as gates built here and
evaluated against the demo tenant's level rules.
"""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from aios.common import context
from aios.gateway import engine, policy

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
T = f"config/tenants/{TENANT}/"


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


# --- configuration that must be refused ----------------------------------------------------------


# (change to approvals.yaml, text that must be in an error)
