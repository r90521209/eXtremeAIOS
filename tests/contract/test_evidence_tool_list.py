"""XAIOS-42: the server offers exactly the five tools of contracts/evidence.tools.yaml."""

from __future__ import annotations

import inspect
import re
from typing import Any

import yaml
from aios.servers import evidence as server
from conftest import REPO, Harness

CONTRACT = yaml.safe_load((REPO / "contracts" / "evidence.tools.yaml").read_text(encoding="utf-8"))["tools"]
FORBIDDEN = re.compile("update|delete|edit|remove|truncate|repair|rewrite", re.IGNORECASE)
FORBIDDEN_PARAMS = {"tenant", "tenant_id", "data_dir", "run_id_override"}


def test_tool_set_and_schemas_equal_the_contract(harness_readonly: Harness) -> None:
    async def body(session: Any) -> list[Any]:
        return (await session.list_tools()).tools

    tools = {t.name: t for t in harness_readonly.run_session(body)}
    assert set(tools) == set(CONTRACT)
    assert len(CONTRACT) == 5
    assert not [name for name in tools if FORBIDDEN.search(name)]
    for name, spec in CONTRACT.items():
        schema = tools[name].inputSchema
        keys = spec["input"]
        assert set(schema["properties"]) == set(keys), name
        assert set(schema.get("required", [])) == {k for k, v in keys.items() if "?" not in str(v)}, name


def test_read_tools_have_no_tenant_data_dir_or_run_parameters() -> None:
    get, check = server.make_read_tools(processes={})
    for tool in (get, check):
        names = set(inspect.signature(tool).parameters)
        assert not names & FORBIDDEN_PARAMS
        assert names == set(CONTRACT[tool.__name__]["input"])
    assert "run_id" not in CONTRACT["get_case_evidence"]["input"]
    assert "run_id" not in CONTRACT["check_step_completeness"]["input"]


def test_read_error_codes_equal_the_contract() -> None:
    for name in ("get_case_evidence", "check_step_completeness"):
        assert set(CONTRACT[name]["errors"]) == set(server._READ_ERRORS)
