"""aios.common.conditions: operators, missing facts (D28), structure, paths, no code execution."""

import ast
import builtins
from decimal import Decimal, localcontext
from pathlib import Path

import pytest
import yaml
from aios.common import conditions, errors
from aios.common.conditions import ConditionError, evaluate

REPO_ROOT = Path(__file__).resolve().parents[2]
MODULE = REPO_ROOT / "services" / "aios" / "common" / "conditions.py"


def one(op, value, **kw):
    return {"all": [{"fact": "payload.x", "op": op, "value": value}]}


def run(cond, facts, on_missing=False, **kw):
    return evaluate(cond, facts, on_missing=on_missing, **kw)


@pytest.mark.parametrize(
    ("op", "v", "true_val", "false_val", "bad_val"),
    [
        ("eq", 0, 0, 1, False),
        ("eq", "a", "a", "b", 1),
        ("ne", "clear", "hold", "clear", 0),
        ("gt", 10, 10.5, 10, "11"),
        ("gte", 10, 10, 9.9, True),
        ("lt", 1.0, 0, 1, "0"),
        ("lte", 200000, 200000, 200001, [1]),
        ("in", ["a", "b"], "a", "c", 1),
    ],
)
@pytest.mark.parametrize("on_missing", [True, False])
def test_operators(op, v, true_val, false_val, bad_val, on_missing):
    cond = one(op, v)
    assert run(cond, {"payload": {"x": true_val}}, on_missing).result is True
    assert run(cond, {"payload": {"x": false_val}}, on_missing).result is False
    with pytest.raises(ConditionError, match=r"all\[0\]"):
        run(cond, {"payload": {"x": bad_val}}, on_missing)


@pytest.mark.parametrize(
    ("op", "value"),
    [("eq", [1]), ("eq", {"a": 1}), ("gt", [1]), ("lte", {}), ("in", "ab"), ("in", 1), ("eq", None)],
)
def test_bad_threshold_values(op, value):
    with pytest.raises(ConditionError):
        run(one(op, value), {"payload": {"x": 1}})
    with pytest.raises(ConditionError):  # also when the fact is missing
        run(one(op, value), {})


def test_in_list_elements_must_match_type():
    with pytest.raises(ConditionError):
        run(one("in", ["a", 1]), {"payload": {"x": "a"}})
    with pytest.raises(ConditionError):
        run(one("in", ["a", [1]]), {"payload": {"x": "a"}})


def test_numeric_edges():
    assert run(one("gt", 1), {"payload": {"x": 1.5}}).result is True
    assert run(one("eq", 1), {"payload": {"x": 1.0}}).result is True
    assert run(one("eq", True), {"payload": {"x": True}}).result is True
    with pytest.raises(ConditionError):
        run(one("gt", "a"), {"payload": {"x": "b"}})


def test_on_missing_is_required_and_bool():
    cond = one("eq", 1)
    with pytest.raises(TypeError):
        evaluate(cond, {})  # type: ignore[call-arg]
    for bad in (None, 0, 1, "true"):
        with pytest.raises(ConditionError):
            evaluate(cond, {}, on_missing=bad)  # type: ignore[arg-type]


MISSING_FACTS = [
    {"case": {"quote": {}}},
    {"case": {"quote": {"amount_twd": None}}},
    {"case": {}},
    {"case": {"quote": 5}},
    {"payload": {}},
    {},
]


@pytest.mark.parametrize("facts", MISSING_FACTS)
@pytest.mark.parametrize("on_missing", [True, False])
@pytest.mark.parametrize(
    ("op", "value"), [("eq", 1), ("ne", "x"), ("in", ["a"]), ("lte", 5), ("gt", 1), ("gte", 1), ("lt", 1)]
)
def test_missing_fact_result_is_on_missing(facts, on_missing, op, value):
    cond = {"all": [{"fact": "case.quote.amount_twd", "op": op, "value": value}]}
    ev = run(cond, facts, on_missing)
    assert ev.result is on_missing
    assert ev.clauses[0].missing is True
    assert ev.clauses[0].result is on_missing


@pytest.mark.parametrize("val", [0, "", False])
def test_falsy_values_are_not_missing(val):
    ev = run({"all": [{"fact": "payload.x", "op": "ne", "value": val}]}, {"payload": {"x": val}})
    assert ev.clauses[0].missing is False
    assert ev.result is False


def test_skip_when_o2c_contract():
    cfg = yaml.safe_load(
        (REPO_ROOT / "config/tenants/demo-tw-mfg/policy/business-rules.yaml").read_text("utf-8")
    )
    cond = {
        "all": [
            {"fact": "case.quote.amount_twd", "op": "lte", "value_from": "rules.contract.skip_when_amount_twd_lte"}
        ]
    }
    ev = run(cond, {}, False, rules=cfg)
    assert ev.result is False and ev.clauses[0].missing
    assert ev.clauses[0].expected == 200000
    assert ev.clauses[0].expected_source == "rules.contract.skip_when_amount_twd_lte"
    ev = run(cond, {"case": {"quote": {"amount_twd": 150000}}}, False, rules=cfg)
    assert ev.result is True and not ev.clauses[0].missing
    ev = run(cond, {"case": {"quote": {"amount_twd": 250000}}}, False, rules=cfg)
    assert ev.result is False and not ev.clauses[0].missing
    for fact, op, val in (
        ("case.availability.shortage_qty", "eq", 0),
        ("case.close.is_group", "eq", False),
    ):
        ev = run({"all": [{"fact": fact, "op": op, "value": val}]}, {}, False)
        assert ev.result is False and ev.clauses[0].missing


def test_approval_missing_is_true():
    cond = {
        "any": [
            {"fact": "derived.amount_twd", "op": "gt", "value": 1000000},
            {"fact": "derived.discount_pct", "op": "gt", "value": 10},
        ]
    }
    ev = run(cond, {}, True)
    assert ev.result is True and all(c.missing for c in ev.clauses) and ev.mode == "any"


def test_all_any_combination_per_clause():
    clauses = [
        {"fact": "payload.a", "op": "eq", "value": 1},
        {"fact": "payload.b", "op": "eq", "value": 2},
    ]
    facts = {"payload": {"a": 1}}  # b missing
    assert run({"any": clauses}, facts, False).result is True
    assert run({"all": clauses}, facts, False).result is False
    assert run({"all": clauses}, facts, True).result is True
    assert run({"any": clauses}, {"payload": {"a": 9}}, False).result is False
    ev = run({"all": clauses}, {"payload": {"a": 1, "b": 2}})
    assert ev.result and [c.position for c in ev.clauses] == ["all[0]", "all[1]"]
    assert ev.clauses[0].actual == 1 and ev.clauses[0].fact == "payload.a" and ev.clauses[0].op == "eq"


OK = {"fact": "payload.x", "op": "eq", "value": 1}


@pytest.mark.parametrize(
    "cond",
    [
        {"all": []},
        {"any": []},
        {},
        {"all": [OK], "any": [OK]},
        {"all": [OK], "extra": 1},
        [OK],
        None,
        "all",
        {"all": OK},
        {"all": [{"all": [OK]}]},
        {"all": [{"any": [OK]}]},
        {"all": [{"fact": "payload.x", "value": 1}]},
        {"all": [{"op": "eq", "value": 1}]},
        {"all": [{**OK, "value_from": "rules.a"}]},
        {"all": [{"fact": "payload.x", "op": "eq"}]},
        {"all": [{**OK, "extra": 1}]},
        {"all": ["x"]},
    ],
)
def test_illegal_structure(cond):
    for on_missing in (True, False):
        with pytest.raises(ConditionError):
            run(cond, {"payload": {"x": 1}}, on_missing, rules={"a": 1})


def test_config_error_not_masked_by_earlier_clause():
    cond = {"any": [OK, {"fact": "payload.y", "op": "regex", "value": "x"}]}
    with pytest.raises(ConditionError):
        run(cond, {"payload": {"x": 1}})


@pytest.mark.parametrize(
    "path", ["payload.template", "derived.amount_twd", "case.quote.amount_twd"]
)
def test_sources(path):
    facts = {"payload": {"template": "t1"}, "derived": {"amount_twd": 1}, "case": {"quote": {"amount_twd": 150000}}}
    ev = run({"all": [{"fact": path, "op": "ne", "value": 0 if path != "payload.template" else "zz"}]}, facts)
    assert ev.clauses[0].missing is False and ev.clauses[0].actual is not None


@pytest.mark.parametrize(
    "path",
    ["rules.x", "env.HOME", "payload", "payload.", "payload..x", "payload.x.", "payload.X",
     "payload.__class__", "payload._x", "payload.a._b", "payload.__import__", "payload.x\n", 5, None, ["payload", "x"]],
)
def test_illegal_fact_path(path):
    for on_missing in (True, False):
        with pytest.raises(ConditionError):
            run({"all": [{"fact": path, "op": "eq", "value": 1}]}, {"payload": {"x": 1}}, on_missing)


RULES = {"contract": {"limit": 200000, "name": "abc", "none": None}}


def vf(path, op="lte"):
    return {"all": [{"fact": "payload.x", "op": op, "value_from": path}]}


def test_value_from():
    assert run(vf("rules.contract.limit"), {"payload": {"x": 1}}, rules=RULES).result is True


@pytest.mark.parametrize(
    "path",
    ["rules.contract.nope", "rules.contract.none", "rules.nope", "rules.", "rules.Contract", "rules._a",
     "payload.x", "rules.contract", "rules.contract.name", 5, None],
)
@pytest.mark.parametrize("on_missing", [True, False])
@pytest.mark.parametrize("facts", [{"payload": {"x": 1}}, {}])
def test_value_from_errors(path, on_missing, facts):
    with pytest.raises(ConditionError):
        run(vf(path), facts, on_missing, rules=RULES)


@pytest.mark.parametrize("rules", [None, [], "x"])
def test_value_from_needs_rules(rules):
    with pytest.raises(ConditionError):
        run(vf("rules.contract.limit"), {"payload": {"x": 1}}, rules=rules)


@pytest.mark.parametrize("op", ["regex", "contains", "__eq__", "EQ", "", None, 5, ["eq"]])
def test_unknown_operator(op):
    for on_missing in (True, False):
        with pytest.raises(ConditionError):
            run({"all": [{"fact": "payload.x", "op": op, "value": 1}]}, {"payload": {"x": 1}}, on_missing)


def test_malicious_strings_are_literal(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("code execution attempted")

    for name in ("eval", "exec", "compile", "__import__"):
        monkeypatch.setattr(builtins, name, boom)
    evil = "__import__('os').system('x')"
    assert run(one("eq", evil), {"payload": {"x": evil}}).result is True
    assert run(one("eq", evil), {"payload": {"x": "other"}}).result is False
    assert run(one("eq", "x"), {"payload": {"x": evil}}).result is False
    with pytest.raises(ConditionError):
        run(one("gt", 1), {"payload": {"x": evil}})
    with pytest.raises(ConditionError):
        run(one("gt", evil), {"payload": {"x": 1}})
    with pytest.raises(ConditionError):
        run({"all": [{"fact": "payload.__import__", "op": "eq", "value": 1}]}, {"payload": {"x": 1}})


def test_no_dynamic_execution_in_module():
    tree = ast.parse(MODULE.read_text(encoding="utf-8"))
    banned = {"eval", "exec", "compile", "__import__", "getattr", "importlib", "operator"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            assert node.id not in banned, node.id
        if isinstance(node, ast.Attribute):
            assert node.attr not in banned, node.attr
        if isinstance(node, ast.Import):
            assert not {a.name.split(".")[0] for a in node.names} & banned
        if isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] not in banned


def test_condition_error_is_value_error_and_no_new_error_code():
    assert issubclass(ConditionError, ValueError)
    assert ConditionError.__module__ == "aios.common.conditions"
    assert not hasattr(errors, "ConditionError")
    assert "CONDITION_ERROR" not in errors.ERROR_CODES
    assert conditions.ConditionError is ConditionError


def test_condition_error_is_not_swallowed():
    # A type mismatch inside any clause propagates, never becoming True/False.
    cond = {"any": [OK, {"fact": "payload.y", "op": "gt", "value": 1}]}
    with pytest.raises(ConditionError):
        run(cond, {"payload": {"x": 1, "y": "s"}})


NON_FINITE = [float("nan"), float("inf"), float("-inf")]
OP_ROWS = [
    ("eq", 0), ("eq", "a"), ("ne", "clear"), ("gt", 10), ("gte", 10), ("lt", 1.0), ("lte", 200000),
    ("in", ["a", 1]),
]


@pytest.mark.parametrize("bad", NON_FINITE, ids=["nan", "inf", "-inf"])
@pytest.mark.parametrize(("op", "v"), OP_ROWS)
@pytest.mark.parametrize("on_missing", [True, False])
def test_non_finite_fact_and_threshold_fail_closed(bad, op, v, on_missing):
    with pytest.raises(ConditionError):  # as fact value
        run(one(op, v), {"payload": {"x": bad}}, on_missing)
    numeric_ops = {"eq": 0, "ne": 0, "gt": 1, "gte": 1, "lt": 1, "lte": 1, "in": [bad]}
    with pytest.raises(ConditionError):  # as threshold
        run(one(op, numeric_ops[op] if op == "in" else bad), {"payload": {"x": 1}}, on_missing)
    # a missing fact still returns on_missing, but a bad threshold is still a config error
    assert run(one(op, v), {}, on_missing).result is on_missing


@pytest.mark.parametrize("bad", NON_FINITE, ids=["nan", "inf", "-inf"])
def test_non_finite_value_from_and_in_list(bad):
    rules = {"limit": bad, "lst": [1, bad]}
    with pytest.raises(ConditionError):
        run(vf("rules.limit"), {"payload": {"x": 1}}, rules=rules)
    with pytest.raises(ConditionError):
        run(vf("rules.limit"), {}, rules=rules)
    with pytest.raises(ConditionError):
        run(vf("rules.lst", "in"), {"payload": {"x": 1}}, rules=rules)
    with pytest.raises(ConditionError):
        run(one("in", [1, bad]), {"payload": {"x": 1}})


def test_numeric_edge_cases_unchanged():
    big = 10**400
    assert run(one("gt", 1), {"payload": {"x": big}}).result is True
    assert run(one("lt", big), {"payload": {"x": 1}}).result is True
    assert run(one("eq", 0), {"payload": {"x": -0.0}}).result is True
    assert run(one("gte", 0), {"payload": {"x": -0.0}}).result is True
    assert run(one("eq", 0), {"payload": {"x": 0}}).result is True
    assert run(one("eq", True), {"payload": {"x": True}}).result is True
    assert run(one("eq", False), {"payload": {"x": False}}).result is True
    with pytest.raises(ConditionError):
        run(one("eq", 0), {"payload": {"x": False}})
    with pytest.raises(ConditionError):
        run(one("gt", 0), {"payload": {"x": True}})


# --- exact decimal comparison (XAIOS-59) ---------------------------------------------------------


@pytest.mark.parametrize(
    ("op", "threshold", "fact", "expected"),
    [
        ("gt", 10, Decimal(10), False),
        ("gt", 10, Decimal("10.0000001"), True),
        ("gt", 10, Decimal("10.004"), True),  # never rounded to 10.00 first
        ("lt", 15, Decimal("14.9999999999999999999999999"), True),
        ("gt", 10, Decimal("10.000000000000000000000000000000000001"), True),
        ("eq", 0.1, Decimal("0.1"), True),  # a float threshold stands for its str() form
        ("ne", 0.1, Decimal("0.1"), False),
        ("in", [0.1, 0.2], Decimal("0.2"), True),
        ("gte", 0.1, Decimal("0.1"), True),
        ("lte", Decimal("0.3"), 0.3, True),
        ("eq", 10**23, 1e23, True),  # the binary float 1e23 is not the integer 10**23
    ],
)
def test_numbers_are_compared_as_exact_decimals(op, threshold, fact, expected):
    assert run(one(op, threshold), {"payload": {"x": fact}}).result is expected


def test_comparison_ignores_the_decimal_context():
    with localcontext() as context:
        context.prec = 3
        assert run(one("gt", 10), {"payload": {"x": Decimal("10.001")}}).result is True


@pytest.mark.parametrize("bad", ["NaN", "sNaN", "Infinity", "-Infinity"])
@pytest.mark.parametrize(("op", "v"), OP_ROWS)
def test_non_finite_decimal_fails_closed(bad, op, v):
    with pytest.raises(ConditionError):
        run(one(op, v), {"payload": {"x": Decimal(bad)}})


@pytest.mark.parametrize(("op", "v"), [("eq", "1"), ("eq", True), ("gt", True)])
def test_decimal_is_a_number_only(op, v):
    with pytest.raises(ConditionError):
        run(one(op, v), {"payload": {"x": Decimal(1)}})
