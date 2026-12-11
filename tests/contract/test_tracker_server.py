"""Tracker MCP server (XAIOS-123, T05-3b): ``python -m aios.servers.tracker`` as a real subprocess.

The server is driven through the MCP client library. Everything lives under ``tmp_path``: no
fixed ports, nothing under the repository's ``var/``. Cases and a few steps are seeded in this
process with the local adapter; everything else goes through MCP. Faults that cannot happen
naturally are injected by a test-only launcher (same approach as the evidence server tests).
Timeouts are generous and the subprocess is always killed: CI runs on Linux and Windows under load.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
import yaml
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import context
from conftest import (
    REPO,
    RUN_ID,
    SESSION_TIMEOUT,
    TENANT,
    make_harness,
)
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

CONTRACT = yaml.safe_load((REPO / "contracts" / "tracker.tools.yaml").read_text(encoding="utf-8"))["tools"]
RETRYABLE = {"TIMEOUT", "TRACKER_UNAVAILABLE"}  # contract-level retryable codes (aios.common.errors)
BOSS, SALES, CREDIT, OTHER_BOSS = "o2c-orchestrator", "o2c-sales", "o2c-credit", "p2p-orchestrator"

LAUNCHER = """
import os
import sys
from pathlib import Path

from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import config
from aios.common.errors import ToolError
from aios.common.filelock import LockTimeout
from aios.servers import tracker

fault = os.environ["AIOS_TEST_FAULT"]
secret = "/etc/very/secret/path"
armed = [False]

if fault == "bad_contract":
    tracker.CONTRACT_PATH = Path(os.environ["AIOS_TEST_FILE"])
elif fault == "bad_config":
    config.REPO_ROOT = Path(os.environ["AIOS_TEST_FILE"])
else:
    real_build = tracker.build_server

    def build(published):
        server = real_build(published)
        armed[0] = True  # the faults start after startup: the server came up normally
        return server

    tracker.build_server = build

    def patch(owner, name, error):
        real = getattr(owner, name)

        def wrapper(*args, **kwargs):
            if armed[0]:
                raise error()
            return real(*args, **kwargs)

        setattr(owner, name, wrapper)

    if fault == "unavailable":
        patch(LocalTrackerAdapter, "_connect", lambda: ToolError("TRACKER_UNAVAILABLE", "db down at " + secret))
    elif fault == "timeout":
        patch(LocalTrackerAdapter, "_connect", lambda: LockTimeout("lock " + secret + " held by pid 1"))
    elif fault == "boom":
        patch(LocalTrackerAdapter, "_connect", lambda: RuntimeError("secret detail at " + secret))
    elif fault == "foreign_code":
        patch(LocalTrackerAdapter, "_connect", lambda: ToolError("EXPIRED", "not a tracker code " + secret))
    elif fault == "conflict_create":
        patch(LocalTrackerAdapter, "create", lambda: ToolError("CONFLICT", "idempotency key clash"))
    elif fault == "conflict_transition":
        patch(LocalTrackerAdapter, "transition", lambda: ToolError("CONFLICT", "stale"))
    else:
        sys.exit("unknown fault " + fault)
tracker.main()
"""

# What the natural scenario reaches through plain calls, and what only an injected fault reaches.

# A well-formed call per tool (the ids do not exist): enough to reach the store.


def w(actor: str, **fields: Any) -> dict[str, Any]:
    """Arguments of a write tool: the actor and the run id every write needs, plus ``fields``."""
    return {"actor": actor, "run_id": RUN_ID, **fields}


class Tracker:
    """One data directory, the server environment and the way to run sessions against it."""

    def __init__(self, tmp_path: Path, mode: str = "build") -> None:
        self.tmp_path = tmp_path
        harness = make_harness(tmp_path)
        self.data_root = harness.data_root
        self.env = {**harness.env, "AIOS_MODE": mode}
        self.stderr_file = tmp_path / "tracker-stderr.txt"

    @property
    def tenant_dir(self) -> Path:
        return self.data_root / TENANT

    def args(self, fault: str | None) -> list[str]:
        return ["-m", "aios.servers.tracker"] if fault is None else ["-c", LAUNCHER]

    def params(self, fault: str | None = None, env: dict[str, str] | None = None) -> StdioServerParameters:
        env_vars = {**self.env, **(env or {})}
        if fault is not None:
            env_vars["AIOS_TEST_FAULT"] = fault
        return StdioServerParameters(command=sys.executable, args=self.args(fault), env=env_vars)

    def run(self, body: Callable[[ClientSession], Awaitable[Any]], fault: str | None = None, env: Any = None) -> Any:
        async def go() -> Any:
            with self.stderr_file.open("w", encoding="utf-8") as log, anyio.fail_after(SESSION_TIMEOUT):
                async with (
                    stdio_client(self.params(fault, env), errlog=log) as (read, write),
                    ClientSession(read, write) as session,
                ):
                    await session.initialize()
                    return await body(session)

        return anyio.run(go)

    def stderr(self) -> str:
        return self.stderr_file.read_text(encoding="utf-8") if self.stderr_file.exists() else ""

    @contextmanager
    def direct(self) -> Iterator[LocalTrackerAdapter]:
        """The tracker store of the server's tenant, opened in this process (seeding and checks only)."""
        with pytest.MonkeyPatch.context() as patch:
            for key in ("AIOS_TENANT", "AIOS_DATA_DIR", "AIOS_RUN_ID"):
                patch.setenv(key, self.env[key])
            context._reset_for_tests()
            try:
                yield LocalTrackerAdapter()
            finally:
                context._reset_for_tests()

    def seed_case(self, key: str = "case-1", status: str = "open", **fields: Any) -> str:
        with self.direct() as adapter:
            return adapter.create("case", {"process_id": "o2c", "title": key, "status": status, **fields}, key).item["id"]

    def seed_step(self, case_id: str, step_id: str = "inquiry", status: str = "ready", **fields: Any) -> str:
        with self.direct() as adapter:
            item = {"case_id": case_id, "process_id": "o2c", "step_id": step_id, "role": "sales", "status": status}
            return adapter.create("step", {**item, **fields}, f"{case_id}-{step_id}").item["id"]

    def chain_path(self, case_id: str) -> Path:
        return self.tenant_dir / "evidence" / f"{case_id}.jsonl"

    def chain(self, case_id: str) -> list[dict[str, Any]]:
        lines = self.chain_path(case_id).read_text(encoding="utf-8").splitlines()
        return [json.loads(line) for line in lines if line]


@pytest.fixture
def tracker(tmp_path: Path) -> Tracker:
    return Tracker(tmp_path)


async def call(session: ClientSession, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await session.call_tool(tool, arguments)
    assert result.isError is False, result.content
    assert result.structuredContent is not None
    assert json.loads(result.content[0].text) == result.structuredContent  # type: ignore[union-attr]
    return result.structuredContent


def expected_schema(spec: dict[str, Any]) -> tuple[dict[str, str], set[str]]:
    properties, required = {}, set()
    for key, declared in spec["input"].items():
        text = str(declared)
        if not text.endswith("?"):
            required.add(key)
        text = text.removesuffix("?")
        properties[key] = "string" if "|" in text else text
    return properties, required


# --- Scenario: the tool list equals the contract ------------------------------------------------
def test_tool_list_equals_the_contract(tracker: Tracker) -> None:
    async def body(session: ClientSession) -> Any:
        return (await session.list_tools()).tools

    tools = {tool.name: tool for tool in tracker.run(body)}
    assert set(tools) == set(CONTRACT) and len(tools) == 9
    assert {name for name, spec in CONTRACT.items() if spec["access"] == "read"} == {"get_case", "get_item", "search_items"}
    for name, spec in CONTRACT.items():
        properties, required = expected_schema(spec)
        schema = tools[name].inputSchema
        assert {key: value["type"] for key, value in schema["properties"].items()} == properties, name
        assert set(schema["required"]) == required, name
        assert schema["additionalProperties"] is False, name
        assert "tenant_id" not in schema["properties"], name


# --- Scenario: an agent cannot park a step (D42, end to end) ------------------------------------
def test_agent_cannot_move_its_step_to_awaiting_approval(tracker: Tracker) -> None:
    case_id = tracker.seed_case()
    step_id = tracker.seed_step(case_id)

    async def body(session: ClientSession) -> None:
        claimed = (await call(session, "claim_item", w(SALES, item_id=step_id, lease_minutes=30)))["item"]
        assert claimed["status"] == "in_progress"
        for actor in (SALES, BOSS):  # refused for every caller
            ask = w(actor, item_id=step_id, to_status="awaiting_approval", expected_version=claimed["version"], note="n")
            assert error_of(await call(session, "transition_item", ask))["code"] == "FORBIDDEN_TYPE"
        assert (await call(session, "get_item", {"item_id": step_id}))["item"] == claimed

    tracker.run(body)
    denials = [r for r in tracker.chain(case_id) if r["kind"] == "guard_denial"]
    assert [(r["data"]["tool"], r["data"]["code"]) for r in denials] == [("transition_item", "FORBIDDEN_TYPE")] * 2


# --- The gateway store is read, never created (D37) ---------------------------------------------


def error_of(result: dict[str, Any]) -> dict[str, Any]:
    assert set(result) == {"error"}, result
    error = result["error"]
    assert set(error) == {"code", "message", "retryable"}, error
    assert error["retryable"] is (error["code"] in RETRYABLE), error
    return error
