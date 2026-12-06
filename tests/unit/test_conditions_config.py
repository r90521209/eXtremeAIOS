"""Every real skip_when / approval `when` condition in config/ evaluates (read-only)."""

from pathlib import Path

import pytest
import yaml
from aios.common.conditions import evaluate

CONFIG = Path(__file__).resolve().parents[2] / "config"


def _load(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _rules_for(tenant_dir: Path):
    return _load(tenant_dir / "policy" / "business-rules.yaml")


def _enumerate():
    """Yield (id, kind, condition, rules) for every skip_when and gate when in config/."""
    rules_list = [(d.name, _rules_for(d)) for d in sorted((CONFIG / "tenants").iterdir()) if d.is_dir()]
    for proc in sorted((CONFIG / "processes").glob("*/process.yaml")):
        data = _load(proc)
        for step in data.get("steps", []):
            if "skip_when" in step:
                for tenant, rules in rules_list:
                    yield (f"{proc.parent.name}.{step['id']}@{tenant}", "skip", step["skip_when"], rules)
    for appr in sorted((CONFIG / "tenants").glob("*/policy/approvals.yaml")):
        rules = _rules_for(appr.parents[1])
        for gate, body in _load(appr)["gates"].items():
            if "when" in body:
                yield (f"{appr.parents[1].name}.{gate}", "when", body["when"], rules)


CASES = list(_enumerate())


def _sample(clause_result):
    exp = clause_result.expected
    if isinstance(exp, list):
        return exp[0]
    return exp


def test_enumeration_is_not_empty():
    assert any(k == "skip" for _, k, _, _ in CASES)
    assert any(k == "when" for _, k, _, _ in CASES)


@pytest.mark.parametrize(("ident", "kind", "cond", "rules"), CASES, ids=[c[0] for c in CASES])
def test_condition_evaluates(ident, kind, cond, rules):
    on_missing = kind == "when"
    ev = evaluate(cond, {}, on_missing=on_missing, rules=rules)
    assert all(c.missing for c in ev.clauses)
    assert ev.result is on_missing
    if ev.mode == "any":
        inverse = evaluate(cond, {}, on_missing=not on_missing, rules=rules)
        assert inverse.result is (not on_missing)
    # (b) facts of the same type as each comparison value
    facts: dict = {}
    for c in ev.clauses:
        src, *rest = c.fact.split(".")
        node = facts.setdefault(src, {})
        for part in rest[:-1]:
            node = node.setdefault(part, {})
        node[rest[-1]] = _sample(c)
    real = evaluate(cond, facts, on_missing=on_missing, rules=rules)
    assert not any(c.missing for c in real.clauses)
