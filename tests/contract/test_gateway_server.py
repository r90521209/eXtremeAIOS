"""Gateway MCP server (XAIOS-63, T06-6): ``python -m aios.servers.gateway`` as a real subprocess.

Driven through the MCP client library; everything lives under ``tmp_path`` (no fixed ports, nothing
under the repository's ``var/``). The mock ERP is seeded and a case with a claimed step is created
in this process, everything else goes through MCP. One test per acceptance criterion (D45).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
import yaml
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.tools import demo
from conftest import REPO, RUN_ID, SESSION_TIMEOUT, TENANT, make_harness
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

CONTRACT = yaml.safe_load((REPO / "contracts" / "gateway.tools.yaml").read_text(encoding="utf-8"))["tools"]
SALES = "o2c-sales"

# Test-only launcher: after a normal start, one internal call fails with a secret-looking message.
LAUNCHER = """
from aios.gateway.store import ActionStore
from aios.servers import gateway

real_build = gateway.build_server


def build(published):
    server = real_build(published)

    def boom(self, action_id):
        raise RuntimeError("secret detail at /etc/very/secret/path")

    ActionStore.get = boom  # armed only after startup: the server came up normally
    return server


gateway.build_server = build
gateway.main()
"""


class Gateway:
    """One data directory, the server environment and the way to run sessions against it."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        harness = make_harness(tmp_path)
        self.env = harness.env
        self.tenant_dir = harness.data_root / TENANT
        self.stderr_file = tmp_path / "gateway-stderr.txt"

    def run(self, body: Callable[[ClientSession], Awaitable[Any]], launcher: bool = False) -> Any:
        args = ["-c", LAUNCHER] if launcher else ["-m", "aios.servers.gateway"]
        params = StdioServerParameters(command=sys.executable, args=args, env=self.env)

        async def go() -> Any:
            with self.stderr_file.open("w", encoding="utf-8") as log, anyio.fail_after(SESSION_TIMEOUT):
                async with stdio_client(params, errlog=log) as (read, write), ClientSession(read, write) as session:
                    await session.initialize()
                    return await body(session)

        return anyio.run(go)

    def stderr(self) -> str:
        return self.stderr_file.read_text(encoding="utf-8") if self.stderr_file.exists() else ""

    @contextmanager
    def direct(self) -> Iterator[LocalTrackerAdapter]:
        """The server's tenant data opened in this process (seeding only)."""
        with pytest.MonkeyPatch.context() as patch:
            for key in ("AIOS_TENANT", "AIOS_DATA_DIR", "AIOS_RUN_ID"):
                patch.setenv(key, self.env[key])
            context._reset_for_tests()
            try:
                yield LocalTrackerAdapter()
            finally:
                context._reset_for_tests()

    def seed(self) -> tuple[str, str]:
        """Seed the mock ERP; return the case id and the id of its claimed ``quote`` step."""
        with self.direct() as adapter:
            assert demo.main(["reset"]) == 0
            case_id = adapter.create("case", {"process_id": "o2c", "title": "case-1"}, "case-1").item["id"]
            lease = {"holder": SALES, "run_id": "run-claim", "expires_at": (clock.now() + timedelta(hours=1)).isoformat()}
            fields = {"case_id": case_id, "process_id": "o2c", "step_id": "quote", "role": "sales",
                      "status": "in_progress", "lease": lease}
            return case_id, adapter.create("step", fields, "quote").item["id"]


@pytest.fixture
def gateway(tmp_path: Path) -> Gateway:
    return Gateway(tmp_path)


async def call(session: ClientSession, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    result = await session.call_tool(tool, arguments)
    assert result.isError is False, result.content
    assert result.structuredContent is not None
    assert json.loads(result.content[0].text) == result.structuredContent  # type: ignore[union-attr]
    return result.structuredContent


def quote(price: float) -> dict[str, Any]:
    return {
        "customer_id": "C-1001",
        "lines": [{"product_id": "P-CN-0401", "qty": 1000, "unit_price": price}],
        "payment_terms": "eom30",
        "valid_until": (clock.now() + timedelta(days=14)).date().isoformat(),
    }


def simulate_args(case_id: str, step_id: str, price: float) -> dict[str, Any]:
    return {"actor": SALES, "run_id": RUN_ID, "case_id": case_id, "step_item_id": step_id,
            "action_type": "quote.issue", "payload": quote(price)}


def error_of(result: dict[str, Any]) -> dict[str, Any]:
    assert set(result) == {"error"}, result
    assert set(result["error"]) == {"code", "message", "retryable"}, result
    return result["error"]


def test_ac1_tool_list_equals_the_contract(gateway: Gateway) -> None:
    async def body(session: ClientSession) -> Any:
        return (await session.list_tools()).tools

    tools = {tool.name: tool for tool in gateway.run(body)}
    assert set(tools) == set(CONTRACT) and len(tools) == 6
    for name, spec in CONTRACT.items():
        declared = {key: str(text) for key, text in spec["input"].items()}
        schema = tools[name].inputSchema
        assert set(schema["properties"]) == set(declared), name
        assert set(schema["required"]) == {key for key, text in declared.items() if not text.endswith("?")}, name
        assert schema["additionalProperties"] is False, name


def test_ac2_simulate_then_submit_then_read_back(gateway: Gateway) -> None:
    case_id, step_id = gateway.seed()

    async def body(session: ClientSession) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        simulated = await call(session, "simulate_action", simulate_args(case_id, step_id, 10.8))
        submitted = await call(
            session, "submit_action",
            {"actor": SALES, "run_id": RUN_ID, "action_id": simulated["action_id"], "rationale": "customer asked"},
        )
        return simulated, submitted, await call(session, "get_action", {"action_id": simulated["action_id"]})

    simulated, submitted, read = gateway.run(body)
    # exception_type is the one optional field: only a rejection the process declares carries it (XAIOS-223).
    assert set(simulated) == set(CONTRACT["simulate_action"]["output"]) - {"exception_type"}, simulated
    assert simulated["state"] == "simulated" and simulated["approval_required"] is False
    assert submitted == {"action_id": simulated["action_id"], "state": "approved"}
    assert read["action"]["action_id"] == simulated["action_id"] and read["action"]["state"] == "approved"
    assert read["action"]["action_type"] == "quote.issue" and read["action"]["case_id"] == case_id
    assert [(h["from_state"], h["to_state"]) for h in read["history"]] == [(None, "simulated"), ("simulated", "approved")]


def test_ac3_cancel_a_pending_action_and_suspended(gateway: Gateway) -> None:
    case_id, step_id = gateway.seed()

    async def body(session: ClientSession) -> dict[str, Any]:
        simulated = await call(session, "simulate_action", simulate_args(case_id, step_id, 10.2))
        assert simulated["approval_required"] is True
        action_id = simulated["action_id"]
        submitted = await call(
            session, "submit_action", {"actor": SALES, "run_id": RUN_ID, "action_id": action_id, "rationale": "r"}
        )
        assert submitted["state"] == "pending_approval"
        cancel = {"actor": SALES, "run_id": RUN_ID, "action_id": action_id, "reason": "customer withdrew"}
        cancelled = await call(session, "cancel_action", cancel)
        stored = (await call(session, "get_action", {"action_id": action_id}))["action"]
        flag = gateway.tenant_dir / "gateway" / "suspended.json"
        flag.write_text("{}", encoding="utf-8")
        return {"cancelled": cancelled, "stored": stored["state"], "suspended": await call(session, "cancel_action", cancel),
                "action_id": action_id}

    result = gateway.run(body)
    assert result["cancelled"] == {"action_id": result["action_id"], "state": "expired"}
    assert result["stored"] == "expired"
    assert error_of(result["suspended"])["code"] == "SUSPENDED"


def test_ac4_errors_are_data(gateway: Gateway) -> None:
    async def unknown_argument(session: ClientSession) -> dict[str, Any]:
        return await call(session, "get_action", {"action_id": "x", "tenant_id": "other"})

    error = error_of(gateway.run(unknown_argument))
    assert error["code"] == "SCHEMA_VIOLATION" and error["retryable"] is False

    async def internal(session: ClientSession) -> dict[str, Any]:
        return await call(session, "get_action", {"action_id": "A-1"})

    error = error_of(gateway.run(internal, launcher=True))
    assert error["code"] == "INTERNAL_ERROR" and "id " in error["message"]
    for leak in ("/etc", "secret", "Traceback", "File \"", "RuntimeError"):
        assert leak not in error["message"], error
    assert "secret detail" in gateway.stderr()  # the trace is on stderr only
