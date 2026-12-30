"""XAIOS-137 AC2: the evidence server started as a subprocess reads the real tracker and gateway data.

The server runs as ``python -m aios.servers.evidence`` and is driven through the MCP client library.
Everything lives under ``tmp_path``; stdio only, so no ports; the repo's ``var/`` is untouched.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import context
from aios.evidence import chain
from aios.gateway.store import ActionStore
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
RUN_ID = "run-wired"
AGENT = {"type": "agent", "id": "sales-agent"}
GATEWAY = {"type": "service", "id": "gateway"}
AT = "2026-12-11T00:00:00+00:00"


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, str]]:
    values = {
        "AIOS_TENANT": TENANT,
        "AIOS_DATA_DIR": str(tmp_path / "data"),
        "AIOS_RUN_ID": RUN_ID,
        "AIOS_MODE": "build",
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    context._reset_for_tests()
    yield values
    context._reset_for_tests()


def _call_record(case_id: str, tool: str, keys: dict[str, str], response_keys: dict[str, str] | None = None) -> None:
    data = {"tool_name": f"mcp__{tool}", "keys": keys, "response_keys": response_keys or {}}
    chain.append(case_id, "tool_call", AGENT, tool, data)


def _approval(case_id: str, action_id: str) -> str:
    """A person's approval, written by the gateway."""
    data = {"decision": "approved", "decided_by": "human:sales.mgr", "decider_role": "sales_manager", "decided_at": AT}
    return chain.append(case_id, "approval", GATEWAY, "approval", data, "inquiry", action_id)


def _gateway_change(case_id: str, operation: str, item_id: str, action_id: str) -> str:
    data = {"operation": operation, "item_id": item_id, "action_id": action_id}
    return chain.append(case_id, "work_item_change", GATEWAY, operation, data, "inquiry")


def _seed_verified_step() -> tuple[str, str]:
    """A step of the o2c process whose one action, approved by a person, is verified with complete evidence."""
    adapter = LocalTrackerAdapter()
    case = adapter.create("case", {"process_id": "o2c", "title": "case"}, "k-case").item
    step = adapter.create(
        "step",
        {"process_id": "o2c", "title": "step", "step_id": "inquiry", "role": "sales", "case_id": case["id"]},
        "k-step",
    ).item
    aid = "act-1"
    adapter.update(step["id"], {"action_ids": [aid]}, step["version"])
    store = ActionStore()
    store.create(
        {
            "action_id": aid,
            "tenant_id": TENANT,
            "case_id": case["id"],
            "step_item_id": step["id"],
            "action_type": "message.send",
            "actor": "sales-agent",
            "state": "simulated",
            "payload": {},
            "payload_hash": "h",
            "policy_version": "v1",
            "gate": {"mode": "off", "approval_required": False},
            "created_at": AT,
        }
    )
    decided = {"item_id": None, "decided_by": "policy", "decision": "auto_by_policy", "decided_at": AT}
    store.transition(aid, "simulated", "approved", {"approval": decided})
    run = {"idempotency_key": aid}
    store.transition(aid, "approved", "executing", {"execution": run})
    store.transition(aid, "executing", "executed", {"execution": run})
    store.transition(aid, "executed", "verified", {"verification": {"passed": True, "at": AT}})

    cid = case["id"]
    change = {"item_type": "step", "actor": "sales-agent", "run_id": RUN_ID}
    _call_record(cid, "gateway__simulate_action", {}, {"action_id": aid})
    for operation in ("claim_item", "transition_item"):
        _call_record(cid, f"tracker__{operation}", {"item_id": step["id"]})
    for gateway_tool in ("submit_action", "execute_action"):
        _call_record(cid, f"gateway__{gateway_tool}", {"action_id": aid})
    for status, operation in (("in_progress", "claim_item"), ("done", "transition_item")):
        data = {**change, "operation": operation, "item_id": step["id"], "to_status": status}
        chain.append(cid, "work_item_change", AGENT, operation, data, "inquiry")
    chain.append(cid, "decision", AGENT, "chose to send", {"alternatives_considered": []}, "inquiry")
    for kind, data in (
        ("simulation", {}),
        ("policy_evaluation", {}),
        ("simulation", {"state": "expired", "reason": "older than 60 minutes at submit"}),
        ("execution", {}),
        ("verification", {"passed": True}),
    ):
        chain.append(cid, kind, GATEWAY, kind, data, "inquiry", aid)
    _approval(cid, aid)
    _gateway_change(cid, "link_action", step["id"], aid)
    _gateway_change(cid, "create_approval", "approval-1", aid)
    _gateway_change(cid, "await_approval", step["id"], aid)
    return cid, step["id"]


def test_complete_true_via_subprocess(env: dict[str, str]) -> None:
    case_id, step_item_id = _seed_verified_step()
    server_env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    server_env.update(env, PYTHONPATH=str(REPO / "services"), PYTHONIOENCODING="utf-8")
    params = StdioServerParameters(command=sys.executable, args=["-m", "aios.servers.evidence"], env=server_env)

    async def call() -> Any:
        with anyio.fail_after(60):
            async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("check_step_completeness", {"case_id": case_id, "step_id": "inquiry"})
                return result.structuredContent

    assert anyio.run(call) == {"complete": True, "missing": []}

    # Another action of the step, never submitted or executed by a call: no exemption (D69).
    orphans = [_gateway_change(case_id, "await_approval", step_item_id, "act-2"), _approval(case_id, "act-2")]
    result = anyio.run(call)
    assert [m["message"].split()[1] for m in result["missing"] if m["rule"] == "R5"] == orphans
