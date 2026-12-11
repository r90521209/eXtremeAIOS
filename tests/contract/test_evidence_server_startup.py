"""XAIOS-32: entry point, server identity, stdout hygiene and refuse-to-start."""

from __future__ import annotations

from conftest import Harness
from mcp import ClientSession


def test_initialize_names_server_evidence_and_lists_verify_chain(harness_readonly: Harness) -> None:
    async def body(session: ClientSession) -> list[str]:
        return [tool.name for tool in (await session.list_tools()).tools]

    assert "verify_chain" in harness_readonly.run_session(body)
    assert harness_readonly.server_name == "evidence"
