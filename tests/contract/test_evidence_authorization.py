"""XAIOS-40: server-side authorization of the write tools (no hook involved).

Fixed order: structure -> roster -> role -> run_id. A refused call never touches the chain file.
"""

from __future__ import annotations

from typing import Any

import pytest
import yaml
from aios.common import errors
from conftest import REPO, RUN_ID

CONTRACT = yaml.safe_load((REPO / "contracts" / "evidence.tools.yaml").read_text(encoding="utf-8"))


def decision(actor: str, run_id: str = RUN_ID, **extra: Any) -> dict[str, Any]:
    return {"actor": actor, "run_id": run_id, "case_id": "C-1", "step_id": "S1", "summary": "x", **extra}


def review(actor: str, run_id: str = RUN_ID, **extra: Any) -> dict[str, Any]:
    return {
        "actor": actor, "run_id": run_id, "case_id": "C-1", "step_id": "S1", "verdict": "pass", "findings": [], **extra
    }


def code_of(result: dict[str, Any]) -> str:
    return result["error"]["code"]


# (tool, actor, mode, run_id, expected code or None for success, expected actor object)
CASES = [
    ("decision", "ghost-agent", "runtime", RUN_ID, "NOT_IN_ROSTER", None),
    ("decision", "o2c-orchestrator", "runtime", RUN_ID, None, {"type": "agent", "id": "o2c-orchestrator"}),
    ("decision", "assurance-verifier", "runtime", RUN_ID, None, {"type": "agent", "id": "assurance-verifier"}),
    ("decision", "o2c-billing", "assurance", RUN_ID, None, {"type": "agent", "id": "o2c-billing"}),
    ("review", "assurance-verifier", "runtime", RUN_ID, None, {"type": "agent", "id": "assurance-verifier"}),
    ("review", "o2c-billing", "runtime", RUN_ID, "ROLE_MISMATCH", None),
    ("review", "o2c-orchestrator", "runtime", RUN_ID, "ROLE_MISMATCH", None),
    ("review", "ghost-agent", "runtime", RUN_ID, "NOT_IN_ROSTER", None),
    ("review", "human:builder", "build", RUN_ID, "ROLE_MISMATCH", None),
    ("review", "human:builder", "runtime", RUN_ID, "NOT_IN_ROSTER", None),
    ("review", "human:builder", "assurance", RUN_ID, "NOT_IN_ROSTER", None),
    ("decision", "human:builder", "build", RUN_ID, None, {"type": "human", "id": "builder"}),
    ("decision", "human:builder", "runtime", RUN_ID, "NOT_IN_ROSTER", None),
    ("decision", "human:builder", "assurance", RUN_ID, "NOT_IN_ROSTER", None),
    ("decision", "human:alice", "build", RUN_ID, "NOT_IN_ROSTER", None),
    ("decision", "human:alice", "runtime", RUN_ID, "NOT_IN_ROSTER", None),
    ("decision", "O2C-Billing", "runtime", RUN_ID, "NOT_IN_ROSTER", None),
    ("decision", "o2c-billing", "runtime", "r-other", "ACTOR_MISMATCH", None),
    ("review", "assurance-verifier", "runtime", "r-other", "ACTOR_MISMATCH", None),
    ("decision", "human:builder", "build", "r-other", "ACTOR_MISMATCH", None),
    ("decision", "ghost-agent", "runtime", "r-other", "NOT_IN_ROSTER", None),
    ("review", "o2c-billing", "runtime", "r-other", "ROLE_MISMATCH", None),
]


def call(inproc: Any, tool: str, actor: str, run_id: str) -> dict[str, Any]:
    decide, rate = inproc.tools()
    return decide(**decision(actor, run_id)) if tool == "decision" else rate(**review(actor, run_id))


@pytest.mark.parametrize(("tool", "actor", "mode", "run_id", "code", "actor_obj"), CASES)
def test_authorization_table(inproc: Any, tool: str, actor: str, mode: str, run_id: str, code: str | None, actor_obj: Any) -> None:
    inproc.set_mode(mode)
    result = call(inproc, tool, actor, run_id)
    if code is None:
        assert set(result) == {"record_id"}
        (record,) = inproc.records()
        assert record["actor"] == actor_obj
        assert record["run_id"] == RUN_ID
    else:
        assert code_of(result) == code
        assert set(result) == {"error"}
        assert inproc.chain_bytes() == b""


def test_structure_is_checked_before_roster(inproc: Any) -> None:
    decide, rate = inproc.tools()
    assert code_of(decide(**decision("ghost-agent", summary="  "))) == "SCHEMA_VIOLATION"
    assert code_of(rate(**review("ghost-agent", verdict="PASS"))) == "SCHEMA_VIOLATION"


def test_roster_is_not_reread_after_startup(inproc: Any) -> None:
    decide, _ = inproc.tools(roster={"only-one": {"kind": "agents"}})
    assert "record_id" in decide(**decision("only-one"))
    assert code_of(decide(**decision("o2c-billing"))) == "NOT_IN_ROSTER"  # in the file, not in the loaded roster


def test_every_error_code_is_declared_by_the_contract(inproc: Any) -> None:
    generic = set(CONTRACT["error_handling"]["retryable"])
    allowed = {
        "decision": set(CONTRACT["tools"]["append_decision"]["errors"]) | generic,
        "review": set(CONTRACT["tools"]["append_review"]["errors"]) | generic,
    }
    for tool, actor, mode, run_id, _code, _obj in CASES:
        inproc.set_mode(mode)
        result = call(inproc, tool, actor, run_id)
        if "error" in result:
            error = result["error"]
            assert error["code"] in allowed[tool]
            assert error == errors.error_envelope(error["code"], error["message"])["error"]


def test_authorization_works_through_the_real_subprocess(harness: Any) -> None:
    harness.env["AIOS_MODE"] = "runtime"
    refused = harness.call("append_review", review("o2c-billing"))
    assert refused["error"]["code"] == "ROLE_MISMATCH"
    assert harness.call("append_decision", decision("human:builder"))["error"]["code"] == "NOT_IN_ROSTER"
    assert not harness.chain_path().exists()
