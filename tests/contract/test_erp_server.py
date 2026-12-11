"""XAIOS-50: the erp MCP server lists exactly the declared tools of contracts/erp.tools.yaml."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest
import yaml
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
