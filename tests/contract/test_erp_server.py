"""XAIOS-50: the erp MCP server lists exactly the declared tools of contracts/erp.tools.yaml."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest
import yaml
from aios.common import context
from aios.tools import demo
from conftest import REPO, SERVICES, SESSION_TIMEOUT, TENANT
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

CONTRACT = yaml.safe_load((REPO / "contracts" / "erp.tools.yaml").read_text(encoding="utf-8"))
SLICE_A = {
    "get_customer",
    "find_customers",
    "get_product",
    "find_products",
    "get_price",
    "get_document",
    "search_documents",
    "get_events",
    "get_financial_statements",  # R2R (XAIOS-228)
    "get_disclosure_schedule",  # R2R (XAIOS-222)
    "get_credit_status",
    "get_stock",
    "get_atp",
    "get_ar_items",
    "get_bank_receipts",
    "get_gl_entries",
    "get_requester",  # P2P reads published by XAIOS-180
    "get_material",
    "get_budget",
    "find_suppliers",  # P2P read published by XAIOS-181
    "get_ap_items",  # P2P reads published by XAIOS-185
    "get_bank_statement_lines",
    "get_entities",  # R2R reads published by XAIOS-203
    "get_period",
    "get_trial_balance",
    "get_close_checklist",
    "get_journal_templates",  # R2R reads published by XAIOS-204
    "get_calculation_basis",
    "get_journal",
    "search_journals",
    "get_subledger_summary",
    "get_account_balance",  # published by XAIOS-205
}


def list_tools(tmp_path: Path, mode: str) -> dict[str, Any]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    env.update(
        PYTHONPATH=str(SERVICES),
        AIOS_TENANT=TENANT,
        AIOS_MODE=mode,
        AIOS_RUN_ID="r-t",
        AIOS_DATA_DIR=str(tmp_path / "data"),
        PYTHONIOENCODING="utf-8",
    )
    params = StdioServerParameters(command=sys.executable, args=["-m", "aios.servers.erp"], env=env)

    async def go() -> dict[str, Any]:
        with (tmp_path / "erp-stderr.txt").open("w", encoding="utf-8") as errlog, anyio.fail_after(SESSION_TIMEOUT):
            async with stdio_client(params, errlog=errlog) as (read, write), ClientSession(read, write) as session:
                assert (await session.initialize()).serverInfo.name == "erp"
                return {t.name: t for t in (await session.list_tools()).tools}

    return anyio.run(go)


def test_get_atp_and_get_credit_status_through_the_server(tmp_path: Path) -> None:
    """XAIOS-174: the two computed read tools answer over MCP (shortage, credit fields, NOT_FOUND)."""
    data = tmp_path / "data"
    data.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    env.update(
        PYTHONPATH=str(SERVICES), AIOS_TENANT=TENANT, AIOS_MODE="build", AIOS_RUN_ID="r-t",
        AIOS_DATA_DIR=str(data), PYTHONIOENCODING="utf-8",
    )
    with pytest.MonkeyPatch.context() as patch:
        for key in ("AIOS_TENANT", "AIOS_DATA_DIR", "AIOS_RUN_ID"):
            patch.setenv(key, env[key])
        context._reset_for_tests()
        try:
            assert demo.main(["reset"]) == 0
        finally:
            context._reset_for_tests()
    params = StdioServerParameters(command=sys.executable, args=["-m", "aios.servers.erp"], env=env)

    async def call(session: ClientSession, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await session.call_tool(tool, arguments)
        assert result.isError is False, result.content
        assert result.structuredContent is not None
        return result.structuredContent

    async def go() -> tuple[dict[str, Any], ...]:
        with (tmp_path / "erp-stderr.txt").open("w", encoding="utf-8") as errlog, anyio.fail_after(SESSION_TIMEOUT):
            async with stdio_client(params, errlog=errlog) as (read, write), ClientSession(read, write) as session:
                await session.initialize()
                return (
                    await call(session, "get_atp", {"product_id": "P-CN-0401", "qty": 100}),
                    await call(session, "get_atp", {"product_id": "P-CN-0401", "qty": 50000}),
                    await call(session, "get_credit_status", {"customer_id": "C-1001"}),
                    await call(session, "get_atp", {"product_id": "P-NONE", "qty": 1}),
                    await call(session, "get_credit_status", {"customer_id": "C-NONE"}),
                )

    enough, short, credit, no_product, no_customer = anyio.run(go)
    assert enough["shortage"] == 0 and enough["available_now"] == 100
    assert short["available_now"] == 45000 and short["shortage"] == 5000  # on_hand 50000, reserved 5000
    assert short["earliest_date"] > enough["earliest_date"]  # today + lead_time_days (5)
    assert set(credit) == {"limit_twd", "open_twd", "overdue_twd", "overdue_days_max"}
    assert credit["overdue_days_max"] >= 0
    assert no_product["error"]["code"] == "NOT_FOUND" and no_customer["error"]["code"] == "NOT_FOUND"


@pytest.mark.parametrize("mode", ["build", "runtime", "assurance"])
def test_tool_list_equals_declared_subset(tmp_path: Path, mode: str) -> None:
    (tmp_path / "data").mkdir()
    listed = list_tools(tmp_path, mode)
    assert set(listed) == SLICE_A
    declared = {n: s for n, s in CONTRACT["tools"].items() if s["subset"] == "declared"}
    assert set(listed) == set(declared)
    for name, spec in declared.items():
        schema = listed[name].inputSchema
        expected = {
            key: "string" if str(kind).startswith("see doc_types") else str(kind).rstrip("?")
            for key, kind in spec["input"].items()
        }
        assert {key: prop["type"] for key, prop in schema["properties"].items()} == expected, name
        assert set(schema["required"]) == {k for k, v in spec["input"].items() if not str(v).endswith("?")}, name
        assert schema["additionalProperties"] is False, name
        assert not {"tenant", "tenant_id", "data_dir"} & set(schema["properties"]), name
