"""XAIOS-40: append_decision and append_review (tool list, records, schema checks, errors, stdio)."""

from __future__ import annotations

import ast
import json
import re
from typing import Any

import pytest
import yaml
from aios.common.errors import ToolError
from aios.common.filelock import LockTimeout
from aios.evidence import chain
from conftest import REPO, RUN_ID, Harness

CONTRACT = yaml.safe_load((REPO / "contracts" / "evidence.tools.yaml").read_text(encoding="utf-8"))
SERVER_SRC = REPO / "services" / "aios" / "servers" / "evidence.py"
ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
BASE = {"actor": "o2c-billing", "run_id": RUN_ID, "case_id": "C-1", "step_id": "S1", "summary": "ok"}
REVIEW = {"actor": "assurance-verifier", "run_id": RUN_ID, "case_id": "C-1", "step_id": "S1", "verdict": "pass", "findings": []}


def contract_input(tool: str) -> tuple[set[str], set[str]]:
    keys = CONTRACT["tools"][tool]["input"]
    return set(keys), {k for k, v in keys.items() if "?" not in str(v)}


# --- tool list -----------------------------------------------------------------------------
def test_tool_list_is_a_contract_subset_and_append_only(harness: Harness) -> None:
    async def body(session: Any) -> list[Any]:
        return (await session.list_tools()).tools

    tools = {t.name: t for t in harness.run_session(body)}
    assert {"append_decision", "append_review", "verify_chain"} <= set(tools)
    assert set(tools) <= set(CONTRACT["tools"])
    assert not [n for n in tools if re.search("update|delete|edit|remove|truncate|repair|rewrite", n)]
    for name in ("append_decision", "append_review"):
        schema = tools[name].inputSchema
        properties, required = contract_input(name)
        assert set(schema["properties"]) == properties
        assert set(schema["required"]) == required
        assert "idempotency_key" not in schema["properties"]


def test_server_source_only_appends() -> None:
    tree = ast.parse(SERVER_SRC.read_text(encoding="utf-8"))
    allowed_attrs = {"append", "read", "verify", "ChainBroken", "ingest", "completeness"}
    forbidden_call = re.compile(r"shutil|\.write_text|\.write_bytes|\.unlink|\.truncate|\.rename|\.replace$")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in {"chain", "spool"}:
            assert node.attr in allowed_attrs, f"{node.value.id}.{node.attr}"
            if node.value.id == "spool":
                assert node.attr == "ingest"
        if isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            if name == "spool.ingest":
                finals = [k for k in node.keywords if k.arg == "final"]
                assert all(isinstance(k.value, ast.Constant) and k.value.value is False for k in finals)
            assert name not in {"open", "os.remove", "os.unlink", "os.rename", "os.replace"}, name
            assert not forbidden_call.search(name), name
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            assert "shutil" not in ast.unparse(node)


# --- append_decision -----------------------------------------------------------------------
def test_decision_is_recorded(inproc: Any) -> None:
    decide, _ = inproc.tools()
    refs = [{"type": "erp_document", "id": "INV-1"}]
    result = decide(**{**BASE, "summary": "  開立發票 INV-1  ", "alternatives_considered": ["延後"], "data_refs": refs})
    assert set(result) == {"record_id"} and ULID_RE.match(result["record_id"])
    (rec,) = inproc.records()
    assert rec["record_id"] == result["record_id"]
    assert rec["kind"] == "decision" and rec["actor"] == {"type": "agent", "id": "o2c-billing"}
    assert rec["step_id"] == "S1" and rec["summary"] == "開立發票 INV-1" and rec["action_id"] is None
    assert rec["refs"] == refs and rec["data"] == {"alternatives_considered": ["延後"]}
    assert rec["tenant_id"] == "demo-tw-mfg" and rec["run_id"] == RUN_ID


def test_decision_defaults(inproc: Any) -> None:
    decide, _ = inproc.tools()
    decide(**BASE)
    (rec,) = inproc.records()
    assert rec["data"] == {"alternatives_considered": []} and rec["refs"] == []


def test_no_tenant_parameter(inproc: Any) -> None:
    decide, rate = inproc.tools()
    import inspect

    for tool, tool_name in ((decide, "append_decision"), (rate, "append_review")):
        params = set(inspect.signature(tool).parameters)
        assert params == set(CONTRACT["tools"][tool_name]["input"])
        assert "tenant" not in params and "tenant_id" not in params


def check_refused(result: dict[str, Any], inproc: Any, field: str | None = None) -> None:
    assert result["error"]["code"] == "SCHEMA_VIOLATION" and result["error"]["retryable"] is False
    message = result["error"]["message"]
    assert "Traceback" not in message and "\\" not in message and "/" not in message
    if field:
        assert field in message
    assert inproc.chain_bytes() == b""


@pytest.mark.parametrize("missing", ["actor", "run_id", "case_id", "step_id", "summary"])
def test_missing_required_field(inproc: Any, missing: str) -> None:
    decide, _ = inproc.tools()
    check_refused(decide(**{k: v for k, v in BASE.items() if k != missing}), inproc, missing)


BAD_DECISIONS = [
    ("summary", 5),
    ("summary", "   "),
    ("summary", ""),
    ("summary", "a" * 501),
    ("summary", "中" * 501),
    ("summary", "😀" * 501),
    ("step_id", "   "),
    ("step_id", ""),
    ("step_id", 3),
    ("actor", {"id": "x"}),
    ("run_id", 7),
    ("alternatives_considered", "later"),
    ("alternatives_considered", [float("nan")]),
    ("alternatives_considered", [{"a": [float("inf")]}]),
    ("data_refs", "x"),
    ("data_refs", ["x"]),
    ("data_refs", [{"type": "erp_document"}]),
    ("data_refs", [{"id": "INV-1"}]),
    ("data_refs", [{"type": "bogus", "id": "INV-1"}]),
    ("data_refs", [{"type": "file", "id": "a", "sha256": 5}]),
    ("data_refs", [{"type": "file", "id": "a", "n": float("-inf")}]),
] + [("case_id", c) for c in ("../x", "", "a/b", "CON", "a.", 5)]


@pytest.mark.parametrize(("field", "value"), BAD_DECISIONS)
def test_bad_decision_input(inproc: Any, field: str, value: Any) -> None:
    decide, _ = inproc.tools()
    check_refused(decide(**{**BASE, field: value}), inproc)
    assert "record_id" in decide(**BASE)  # still serving


def test_summary_limit_counts_characters(inproc: Any) -> None:
    decide, _ = inproc.tools()
    for text in ("a" * 500, "中" * 500, "😀" * 500):
        assert "record_id" in decide(**{**BASE, "summary": text})
    assert [len(r["summary"]) for r in inproc.records()] == [500, 500, 500]


def test_chain_value_error_is_schema_violation(inproc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*a: Any, **k: Any) -> str:
        raise ValueError("cannot store /some/path")

    monkeypatch.setattr(chain, "append", refuse)
    decide, _ = inproc.tools()
    check_refused(decide(**BASE), inproc)


# --- append_review -------------------------------------------------------------------------
def test_review_is_recorded(inproc: Any) -> None:
    _, rate = inproc.tools()
    result = rate(**{**REVIEW, "findings": [{"note": "金額與報價一致"}]})
    assert set(result) == {"record_id"}
    (rec,) = inproc.records()
    assert rec["kind"] == "independent_review" and rec["actor"] == {"type": "agent", "id": "assurance-verifier"}
    assert rec["step_id"] == "S1" and rec["data"] == {"verdict": "pass", "findings": [{"note": "金額與報價一致"}]}
    assert rec["summary"] == "independent review: pass, 1 findings"
    assert "record_id" in rate(**{**REVIEW, "verdict": "fail"})
    assert inproc.records()[1]["summary"] == "independent review: fail, 0 findings"


@pytest.mark.parametrize(
    ("field", "value"),
    [("verdict", v) for v in ("PASS", "ok", "", None, 1, ["pass"])]
    + [("findings", v) for v in (None, {"a": 1}, "x", [float("nan")])]
    + [("step_id", "  "), ("case_id", "../x")],
)
def test_bad_review_input(inproc: Any, field: str, value: Any) -> None:
    _, rate = inproc.tools()
    check_refused(rate(**{**REVIEW, field: value}), inproc)


@pytest.mark.parametrize("missing", ["actor", "run_id", "case_id", "step_id", "verdict", "findings"])
def test_missing_review_field(inproc: Any, missing: str) -> None:
    _, rate = inproc.tools()
    check_refused(rate(**{k: v for k, v in REVIEW.items() if k != missing}), inproc, missing)


# --- no dedup (D29) ------------------------------------------------------------------------
def test_identical_calls_are_all_recorded(inproc: Any) -> None:
    decide, rate = inproc.tools()
    ids = [decide(**BASE)["record_id"] for _ in range(2)] + [rate(**REVIEW)["record_id"] for _ in range(2)]
    assert len(set(ids)) == 4 and len(inproc.records()) == 4
    result = chain.verify("C-1")
    assert result.ok and result.records == 4


# --- errors as data ------------------------------------------------------------------------
def test_checks_fail_before_chain_append_is_called(inproc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(chain, "append", lambda *a, **k: calls.append(a))
    decide, rate = inproc.tools()
    decide(**{**BASE, "summary": ""})
    decide(**{**BASE, "actor": "ghost"})
    decide(**{**BASE, "run_id": "r-other"})
    rate(**{**REVIEW, "actor": "o2c-billing"})
    rate(**{**REVIEW, "verdict": "x"})
    assert calls == []


def test_lock_timeout_is_timeout(inproc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def busy(*a: Any, **k: Any) -> str:
        raise LockTimeout(f"could not lock {inproc.data_root}/x.lock held by pid 1")

    monkeypatch.setattr(chain, "append", busy)
    decide, rate = inproc.tools()
    for result in (decide(**BASE), rate(**REVIEW)):
        assert result["error"]["code"] == "TIMEOUT" and result["error"]["retryable"] is True
        assert str(inproc.data_root) not in result["error"]["message"] and "pid" not in result["error"]["message"]
    assert inproc.chain_bytes() == b""


def test_broken_chain_is_chain_broken_and_not_repaired(inproc: Any, capsys: pytest.CaptureFixture[str]) -> None:
    decide, rate = inproc.tools()
    decide(**BASE)
    path = inproc.chain_path()
    path.write_bytes(path.read_bytes() + b"this is not json\n")
    before = path.read_bytes()
    for result in (decide(**BASE), rate(**REVIEW)):
        assert result["error"]["code"] == "CHAIN_BROKEN" and result["error"]["retryable"] is False
        assert str(inproc.data_root) not in result["error"]["message"] and "record_id" not in result
        assert "damaged" in result["error"]["message"]
    assert path.read_bytes() == before
    assert "CHAIN_BROKEN" in capsys.readouterr().err  # the full reason goes to stderr


def test_other_exceptions_are_internal_error_with_id(
    inproc: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def boom(*a: Any, **k: Any) -> str:
        raise RuntimeError("secret at /etc/very/secret")

    monkeypatch.setattr(chain, "append", boom)
    decide, _ = inproc.tools()
    error = decide(**BASE)["error"]
    assert error["code"] == "INTERNAL_ERROR" and "secret" not in error["message"] and "/" not in error["message"]
    incident = re.search(r"id ([0-9A-HJKMNP-TV-Z]{26})", error["message"])
    assert incident and incident.group(1) in capsys.readouterr().err


def test_codes_outside_the_contract_become_internal_error(inproc: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def odd(*a: Any, **k: Any) -> str:
        raise ToolError("UNKNOWN_STEP", "leaky detail /var/x")

    monkeypatch.setattr(chain, "append", odd)
    decide, rate = inproc.tools()
    for result in (decide(**BASE), rate(**REVIEW)):
        assert result["error"]["code"] == "INTERNAL_ERROR" and "/var" not in result["error"]["message"]


def test_allowed_sets_equal_the_contract() -> None:
    from aios.servers import evidence

    assert evidence._DECISION_ERRORS == set(CONTRACT["tools"]["append_decision"]["errors"])
    assert evidence._REVIEW_ERRORS == set(CONTRACT["tools"]["append_review"]["errors"])


# --- stdio end to end ----------------------------------------------------------------------
def test_stdio_end_to_end(harness: Harness) -> None:
    harness.env["AIOS_MODE"] = "runtime"

    async def body(session: Any) -> tuple[Any, Any]:
        good = await session.call_tool("append_decision", BASE)
        bad = await session.call_tool("append_review", {**REVIEW, "actor": "o2c-billing"})
        return good, bad

    good, bad = harness.run_session(body)
    assert good.isError is False and ULID_RE.match(good.structuredContent["record_id"])
    assert bad.isError is False and bad.structuredContent["error"]["code"] == "ROLE_MISMATCH"
    assert json.loads(bad.content[0].text) == bad.structuredContent
    (line,) = harness.chain_lines()
    assert json.loads(line)["kind"] == "decision"


def test_stdout_is_only_mcp_messages(harness: Harness) -> None:
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
    }
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "append_decision", "arguments": BASE}}
    code, lines, _err = harness.spawn_interactive(
        [(init, 1), ({"jsonrpc": "2.0", "method": "notifications/initialized"}, None), (call, 2)]
    )
    assert code == 0
    assert all(json.loads(x)["jsonrpc"] == "2.0" for x in lines)
    assert json.loads(lines[-1])["result"]["isError"] is False
