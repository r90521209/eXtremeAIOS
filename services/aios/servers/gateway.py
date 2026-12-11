"""Gateway MCP server (stdio): ``python -m aios.servers.gateway`` (T06-6, XAIOS-63).

Written like :mod:`aios.servers.tracker` (one server pattern, no second one): the published tools
are exactly the entries of ``contracts/gateway.tools.yaml`` (list_actions, simulate_action,
submit_action, execute_action, get_action, cancel_action); names and input schemas are generated
from the contract and each one is the method of the same name on :class:`aios.gateway.engine.Gateway`.
The contract loading, the argument check and the INTERNAL_ERROR handling are the tracker server's.

Start order inside :func:`main` (nothing happens at import time): context -> configuration ->
contract -> tracker rules over the local adapter and the mock ERP adapter -> ``engine.start_or_exit``
(the gateway's own startup checks) -> run on stdio. Any failure writes the reason to stderr and
exits with status 1; stdout carries only MCP protocol messages, also on a failed start.

Errors are returned as data (``{"error": {code, message, retryable}}``), never as ``isError``,
never with a stack or a file path. A tool returns only the codes of its contract ``errors`` list
(every published tool must have one); anything else is ``INTERNAL_ERROR`` with an incident id, and
the trace goes to stderr.
"""

from __future__ import annotations

import json
import sys
import traceback
from collections.abc import Callable, Mapping
from typing import Any

import anyio
import yaml
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

from aios.adapters.erp.mock.gateway_erp import MockGatewayErp
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common.config import startup_or_exit
from aios.common.context import ContextError, get_context
from aios.common.errors import CONTRACTS_DIR, ToolError, error_envelope
from aios.gateway import engine
from aios.gateway.store import read_action_state
from aios.servers.tracker import (
    ContractError,
    _input_schema,
    _internal_error,
    _local_paths,
    check_arguments,
    load_tools,
)
from aios.tracker.rules import TrackerRules

__all__ = ["CONTRACT_PATH", "build_server", "main"]

SERVER_NAME = "gateway"
CONTRACT_PATH = CONTRACTS_DIR / "gateway.tools.yaml"


def answer(name: str, allowed: frozenset[str], call: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run one tool call; return its result, or an error result limited to the codes in ``allowed``.

    A message that contains a local path is not shown (``INTERNAL_ERROR`` instead).
    """
    try:
        result = call()
        json.dumps(result, allow_nan=False)  # an unserializable value must not reach the SDK
        return result
    except ToolError as exc:
        if exc.code not in allowed or any(path in exc.message for path in _local_paths()):
            return _internal_error(name, traceback.format_exc())
        return exc.to_envelope()
    except Exception:  # noqa: BLE001 - nothing else may leak to the caller
        return _internal_error(name, traceback.format_exc())


def build_server(published: Mapping[str, Any]) -> Server:
    """Create the MCP server for the tools returned by :func:`load_tools` (with implementations)."""
    server: Server = Server(SERVER_NAME)
    listing = [
        types.Tool(
            name=name,
            description=(
                f"{spec.get('notes') or ('Read' if spec.get('access') == 'read' else 'Write') + ' tool of the action gateway.'} "
                "Simulation, approval and execution are separate states reached by separate calls."
            ),
            inputSchema=_input_schema(parameters),
        )
        for name, (spec, parameters, _) in published.items()
    ]

    def run(name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        if name not in published:
            return error_envelope("SCHEMA_VIOLATION", f"unknown tool {name!r}; call only the tools this server lists")
        spec, parameters, function = published[name]

        def call() -> dict[str, Any]:
            assert function is not None
            return function(**check_arguments(parameters, arguments))

        return answer(name, frozenset(spec["errors"]), call)

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return listing

    # validate_input=False: the SDK would answer with isError text; check_arguments answers with data.
    @server.call_tool(validate_input=False)
    async def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return await anyio.to_thread.run_sync(run, name, arguments)

    return server


async def _serve(server: Server) -> None:
    async with stdio_server() as (read, write):
        await server.run(read, write, server.create_initialization_options())


def main() -> None:
    try:
        get_context()
    except ContextError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    config = startup_or_exit()
    try:
        load_tools(CONTRACT_PATH)  # a broken contract stops the server before the gateway is started
        rules = TrackerRules(
            LocalTrackerAdapter(),
            roster=config.roster,
            processes=config.processes,
            business_rules=config.tenant["business_rules"],
            action_state=read_action_state,
        )
        gateway = engine.start_or_exit(erp=MockGatewayErp(), tracker=rules)
        published = load_tools(CONTRACT_PATH, gateway)
    except (ContractError, ToolError, OSError, yaml.YAMLError, KeyError, TypeError) as exc:
        print(f"ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    anyio.run(_serve, build_server(published))


if __name__ == "__main__":
    main()
