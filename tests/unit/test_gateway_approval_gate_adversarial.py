"""Adversarial checks of XAIOS-59: D30 changes who approves, never lowers what is demanded."""

from __future__ import annotations

import itertools
import json
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml
from aios.common import context
from aios.common.conditions import ConditionError
from aios.common.config import validate
from aios.gateway import engine

TENANT = "demo-tw-mfg"
APPROVALS = f"config/tenants/{TENANT}/policy/approvals.yaml"


@pytest.fixture(autouse=True)
def tenant_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path / "data" / TENANT
    context._reset_for_tests()


@pytest.fixture
def gateway(repo_copy: Path) -> engine.Gateway:
    return engine.start(erp=object(), tracker=object(), root=repo_copy)


@pytest.mark.parametrize("convert", [Decimal, float], ids=["decimal", "float"])
def test_quote_grid_matches_d30_around_every_threshold(gateway: engine.Gateway, convert: type) -> None:
    """Requirement is the pre-D30 ``when``; only the role depends on the higher tier."""
    amounts = ["0", "999999.99", "1000000", "1000000.01"]
    discounts = ["-5", "0", "9.99", "10", "10.01", "19.99", "20", "20.01", "100"]
    margins = ["-50", "0", "9.99", "10", "10.01", "14.99", "15", "15.01", "100"]
    for a, d, m in itertools.product(amounts, discounts, margins):
        derived = {"amount_twd": convert(a), "discount_pct": convert(d), "margin_pct": convert(m)}
        decision = gateway.evaluate_gate("quote.issue", payload={}, derived=derived, case={})
        required = Decimal(a) > 1000000 or Decimal(d) > 10 or Decimal(m) < 15
        higher = Decimal(d) > 20 or Decimal(m) < 10
        assert decision.approval_required is required, (a, d, m)
        assert decision.approver_role == ("finance_manager" if higher else "sales_manager"), (a, d, m)
        if higher:
            assert decision.approval_required is True, (a, d, m)


@pytest.mark.parametrize("level", [1, 2, 3, 4, 5])
def test_no_shipped_gate_is_waived_without_facts(
    gateway: engine.Gateway, tenant_dir: Path, level: int
) -> None:
    gates = gateway.approvals["gates"]
    (tenant_dir / "gateway" / "autonomy_state.json").write_text(
        json.dumps({action: level for action in gates}), encoding="utf-8"
    )
    for action, gate in gates.items():
        decision = gateway.evaluate_gate(action, payload={}, derived={}, case={})
        effective = decision.data["effective_level"]
        allowed = gateway.autonomy["level_rules"][str(effective)]["allowed_gate_modes"]
        waived = gate["mode"] == "off" and "off" in allowed
        assert decision.approval_required is not waived, action


@pytest.mark.parametrize("fact", ["amount_twd", "discount_pct", "margin_pct"])
@pytest.mark.parametrize("bad", [True, False, "", [], {}, b"1"], ids=repr)
def test_a_wrongly_typed_quote_fact_gives_no_decision(
    gateway: engine.Gateway, fact: str, bad: Any
) -> None:
    derived = {"amount_twd": 500000, "discount_pct": 25, "margin_pct": 5, fact: bad}
    with pytest.raises(ConditionError):
        gateway.evaluate_gate("quote.issue", payload={}, derived=derived, case={})


def test_every_clause_of_an_escalation_is_checked_for_declared_facts(repo_copy: Path) -> None:
    path = repo_copy / APPROVALS
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["gates"]["quote.issue"]["escalations"].append(
        {
            "when": {
                "all": [
                    {"fact": "derived.margin_pct", "op": "lt", "value": 0},
                    {"fact": "derived.not_declared", "op": "gt", "value": 0},
                ]
            },
            "approver_role": "finance_manager",
        }
    )
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    errors = validate(repo_copy, TENANT).errors
    assert any("escalation uses fact 'derived.not_declared'" in e for e in errors), errors
