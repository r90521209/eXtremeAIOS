"""XAIOS-32: entry point, server identity, stdout hygiene and refuse-to-start."""

from __future__ import annotations

import json

import pytest
from conftest import Harness
from mcp import ClientSession

INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}},
}
INITIALIZED = {"jsonrpc": "2.0", "method": "notifications/initialized"}
LIST = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}


def test_initialize_names_server_evidence_and_lists_verify_chain(harness: Harness) -> None:
    async def body(session: ClientSession) -> list[str]:
        return [tool.name for tool in (await session.list_tools()).tools]

    assert "verify_chain" in harness.run_session(body)
    assert harness.server_name == "evidence"


@pytest.mark.parametrize("mode", ["build", "runtime", "assurance"])
def test_all_three_modes_initialize(harness: Harness, mode: str) -> None:
    async def body(session: ClientSession) -> list[str]:
        return [tool.name for tool in (await session.list_tools()).tools]

    assert "verify_chain" in harness.run_session(body, env={"AIOS_MODE": mode})


def test_stdout_has_only_protocol_messages(harness: Harness) -> None:
    payload = "".join(json.dumps(m) + "\n" for m in (INIT, INITIALIZED, LIST)).encode()
    done = harness.spawn_raw(harness.env, stdin=payload)
    assert done.returncode == 0, done.stderr.decode("utf-8", "replace")
    lines = [ln for ln in done.stdout.decode("utf-8").splitlines() if ln.strip()]
    assert lines, "server answered nothing"
    messages = [json.loads(ln) for ln in lines]  # every stdout line must be a JSON-RPC message
    assert all(m.get("jsonrpc") == "2.0" for m in messages)
    assert {m.get("id") for m in messages} == {1, 2}


REFUSED = {
    "mode-wrong-case": ({"AIOS_MODE": "Runtime"}, "AIOS_MODE"),
    "mode-unknown": ({"AIOS_MODE": "dev"}, "AIOS_MODE"),
    "tenant-unset": ({"AIOS_TENANT": None}, "AIOS_TENANT"),
    "tenant-without-config": ({"AIOS_TENANT": "no-such-tenant"}, "no-such-tenant"),
}


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_refuses_to_start(harness: Harness, name: str) -> None:
    changes, reason = REFUSED[name]
    env = dict(harness.env)
    for key, value in changes.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    done = harness.spawn_raw(env)  # subprocess timeout is 10 s
    assert done.returncode != 0
    assert done.stdout == b""
    assert reason in done.stderr.decode("utf-8", "replace")
    assert list(harness.data_root.iterdir()) == []
