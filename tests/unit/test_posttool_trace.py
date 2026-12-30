"""The PostToolUse trace hook keeps only the created ids of a response (XAIOS-272, D67), and the
PreToolUse guard leaves a ``tool_intent`` for every call it allows (XAIOS-296 AC1, AC2; D72)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from aios.evidence import chain
from aios.evidence.spool import ingest

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / ".claude" / "hooks" / "posttool_trace.py"
GUARD = REPO / ".claude" / "hooks" / "pretool_guard.py"
CASE = "CASE-1"
SECRET = "OTHER-RESPONSE-CONTENT"


def _hook(hook: Path, data_root: Path, hook_input: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AIOS_", "CLAUDE_"))}
    env.update(AIOS_MODE="runtime", AIOS_TENANT="t-test", AIOS_DATA_DIR=str(data_root),
               AIOS_RUN_ID="run-1", AIOS_CASE_ID=CASE)
    return subprocess.run([sys.executable, str(hook)], input=json.dumps(hook_input), env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)


def _run_hook(data_root: Path, hook_input: dict[str, Any]) -> None:
    done = _hook(HOOK, data_root, hook_input)
    assert done.returncode == 0, done.stderr


def test_xaios296_ac1_an_allowed_call_leaves_a_tool_intent(evidence_env: Path, tmp_path: Path) -> None:
    boss, sales = "o2c-orchestrator", "o2c-sales"
    create = {"actor": boss, "type": "step", "case_id": CASE, "fields": {"step_id": "inquiry"}}
    execute = {"actor": sales, "action_id": "ACT-1"}
    for number, (tool_name, agent, tool_input) in enumerate((
        ("mcp__tracker__create_item", boss, create),
        ("mcp__gateway__execute_action", sales, execute),
        ("mcp__erp__get_document", sales, {}),  # not a gateway or tracker call: no intent
    )):
        done = _hook(GUARD, tmp_path, {"tool_name": tool_name, "agent_type": agent, "tool_input": tool_input,
                                       "tool_use_id": f"toolu_{number}"})
        assert done.returncode == 0, done.stderr
    forged = {"tool_name": "mcp__gateway__execute_action", "agent_type": sales, "tool_use_id": "toolu_denied",
              "tool_input": {**execute, "actor": boss}}
    assert _hook(GUARD, tmp_path, forged).returncode == 2

    ingest("run-1")

    records = chain.read(CASE)
    assert [r["kind"] for r in records] == ["tool_intent", "tool_intent", "guard_denial"]
    created, executed = ({k: v for k, v in r["data"].items() if k != "ingested_at"} for r in records[:2])
    for data in (created, executed):
        assert set(data) == {"tool_name", "tool_use_id", "input_hash", "keys"}
    assert (created["tool_name"], created["tool_use_id"]) == ("mcp__tracker__create_item", "toolu_0")
    assert created["keys"] == {"case_id": CASE, "step_id": "inquiry"}
    assert (executed["tool_name"], executed["keys"]) == ("mcp__gateway__execute_action", {"action_id": "ACT-1"})


def test_xaios296_ac2_an_unwritable_spool_denies_the_call(tmp_path: Path) -> None:
    (tmp_path / "t-test").mkdir()
    (tmp_path / "t-test" / "spool").write_text("a file where the spool directory must be", encoding="utf-8")
    call = {"tool_name": "mcp__gateway__execute_action", "agent_type": "o2c-sales", "tool_use_id": "toolu_1",
            "tool_input": {"actor": "o2c-sales", "action_id": "ACT-1"}}

    done = _hook(GUARD, tmp_path, call)

    assert done.returncode == 2, done.stderr
    assert "DENIED by control G0" in done.stderr


def test_response_keys_keep_only_the_created_ids(evidence_env: Path, tmp_path: Path) -> None:
    simulated = {"action_id": "ACT-1", "state": "simulated", "effect_preview": SECRET}
    created = {"item": {"id": "IT-1", "title": SECRET}, "created": True}
    calls: list[tuple[str, Any]] = [
        ("mcp__gateway__simulate_action", [{"type": "text", "text": json.dumps(simulated)}]),
        ("mcp__tracker__create_item", created),
        ("mcp__tracker__create_item", {"structuredContent": created}),
        ("mcp__gateway__simulate_action", json.dumps(simulated)),
        ("mcp__erp__get_document", simulated),  # only the gateway and the tracker create these ids
    ]
    for tool_name, response in calls:
        _run_hook(tmp_path, {"tool_name": tool_name, "tool_input": {}, "tool_response": response})
    spooled = (evidence_env / "spool" / "run-1.jsonl").read_text(encoding="utf-8")

    ingest("run-1")

    records = chain.read(CASE, ["tool_call"])
    assert [r["data"]["response_keys"] for r in records] == [
        {"action_id": "ACT-1"}, {"item_id": "IT-1"}, {"item_id": "IT-1"}, {"action_id": "ACT-1"}, {}]
    assert SECRET not in spooled and SECRET not in json.dumps(records)


def test_unreadable_response_still_records_the_call(evidence_env: Path, tmp_path: Path) -> None:
    call = {"tool_name": "mcp__gateway__simulate_action", "tool_input": {}}
    error = {"error": {"code": "SCHEMA_VIOLATION", "message": "bad payload"}}
    responses: list[dict[str, Any]] = [
        {"tool_response": [{"type": "text", "text": json.dumps(error)}]},
        {"tool_response": "not JSON"},
        {"tool_response": '{"action_id": "\\ud800"}'},  # not writable as UTF-8
        {"tool_response": {"action_id": "A" * 129}},  # not an id: too long
        {},
    ]
    for response in responses:
        _run_hook(tmp_path, {**call, **response})

    ingest("run-1")

    records = chain.read(CASE, ["tool_call"])
    assert [r["data"]["response_keys"] for r in records] == [{}] * len(responses)
