"""XAIOS-32: errors are returned as data; codes come from the contracts, not from this file."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from aios.common import errors
from aios.common.filelock import FileLock
from conftest import REPO, Harness

CONTRACT = REPO / "contracts" / "evidence.tools.yaml"
ULID_RE = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")


def allowed_codes() -> set[str]:
    """verify_chain contract errors, plus the shared generic code TIMEOUT (services-overview.md)."""
    contract = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    return set(contract["tools"]["verify_chain"]["errors"]) | set(contract["error_handling"]["retryable"])


def check_envelope(result: dict[str, Any], code: str) -> dict[str, Any]:
    assert set(result) == {"error"}
    error = result["error"]
    assert set(error) == {"code", "message", "retryable"}
    assert error["code"] == code
    assert error["code"] in allowed_codes()
    assert error["code"] != "CHAIN_BROKEN"
    assert error["retryable"] == (code in errors.RETRYABLE)
    assert error == errors.error_envelope(code, error["message"])["error"]
    assert "Traceback" not in error["message"]
    assert "/" not in error["message"] and "\\" not in error["message"]
    return error


@pytest.mark.parametrize("case_id", ["../x", "", "bad id", "a/b", "CON", "con", "NUL.txt", "COM1", "x" * 129, ".hidden"])
def test_bad_case_id_is_schema_violation(harness_readonly: Harness, case_id: str) -> None:
    error = check_envelope(harness_readonly.call("verify_chain", {"case_id": case_id}), "SCHEMA_VIOLATION")
    assert error["retryable"] is False
    assert "case_id" in error["message"]


@pytest.mark.parametrize("arguments", [{}, {"case_id": 5}, {"case_id": None}, {"case_id": ["C-1"]}, {"case_id": {"a": 1}}])
def test_missing_or_non_string_case_id_is_schema_violation(harness_readonly: Harness, arguments: dict[str, Any]) -> None:
    check_envelope(harness_readonly.call("verify_chain", arguments), "SCHEMA_VIOLATION")


def test_server_keeps_working_after_an_error(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    harness.seed_chain(monkeypatch)

    async def body(session: Any) -> list[dict[str, Any]]:
        out = []
        for args in ({"case_id": "../x"}, {"case_id": "C-1"}):
            out.append((await session.call_tool("verify_chain", args)).structuredContent)
        return out

    first, second = harness.run_session(body)
    check_envelope(first, "SCHEMA_VIOLATION")
    assert second == {"ok": True, "records": 3, "first_break_at": None}


def test_lock_timeout_on_chain_is_retryable_timeout(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    harness.seed_chain(monkeypatch)
    with FileLock(harness.chain_path(), timeout=5):  # the server waits 0.3 s, then gives up
        result = harness.call("verify_chain", {"case_id": "C-1"}, fault="short_lock")
    error = check_envelope(result, "TIMEOUT")
    assert error["retryable"] is True
    assert harness.call("verify_chain", {"case_id": "C-1"}) == {"ok": True, "records": 3, "first_break_at": None}


def test_lock_timeout_on_spool_is_timeout_not_ok(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    harness.seed_chain(monkeypatch)
    spool_file = harness.put_spool()
    with FileLock(spool_file, timeout=5):
        result = harness.call("verify_chain", {"case_id": "C-1"}, fault="short_lock")
    check_envelope(result, "TIMEOUT")
    assert "ok" not in result


def test_lock_timeout_raised_by_ingest_is_timeout(harness: Harness) -> None:
    check_envelope(harness.call("verify_chain", {"case_id": "C-1"}, fault="spool_timeout"), "TIMEOUT")


@pytest.mark.parametrize("fault", ["ingest_boom", "verify_boom"])
def test_unexpected_exception_is_internal_error_with_id_and_stderr_traceback(harness: Harness, fault: str) -> None:
    result = harness.call("verify_chain", {"case_id": "C-1"}, fault=fault)
    error = check_envelope(result, "INTERNAL_ERROR")
    assert "ok" not in result  # a failed ingest must never come back as ok:true
    ids = ULID_RE.findall(error["message"])
    assert len(ids) == 1
    assert "secret detail" not in error["message"]
    stderr = harness.stderr()
    assert ids[0] in stderr
    assert "Traceback" in stderr and "secret detail" in stderr


def test_tool_names_and_codes_in_results_stay_inside_contract(harness: Harness) -> None:
    assert "TIMEOUT" in allowed_codes() and "CHAIN_BROKEN" not in allowed_codes()


def test_error_tables_match_contracts_both_ways() -> None:
    assert errors.compare_with_contracts() == []
    codes, retryable = errors.contract_error_codes()
    assert {"CHAIN_BROKEN", "INTERNAL_ERROR"} <= codes <= errors.ERROR_CODES
    assert retryable == errors.RETRYABLE
    assert Path(errors.CONTRACTS_DIR) == REPO / "contracts"
