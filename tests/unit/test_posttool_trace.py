"""The PostToolUse trace hook keeps only the created ids of a response (XAIOS-272, D67)."""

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
CASE = "CASE-1"
SECRET = "OTHER-RESPONSE-CONTENT"


def _run_hook(data_root: Path, hook_input: dict[str, Any]) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AIOS_", "CLAUDE_"))}
    env.update(AIOS_MODE="runtime", AIOS_TENANT="t-test", AIOS_DATA_DIR=str(data_root),
               AIOS_RUN_ID="run-1", AIOS_CASE_ID=CASE)
    done = subprocess.run([sys.executable, str(HOOK)], input=json.dumps(hook_input), env=env,
                          capture_output=True, text=True, encoding="utf-8", timeout=60, check=False)
    assert done.returncode == 0, done.stderr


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
