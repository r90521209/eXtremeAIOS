"""Evidence MCP server (stdio): ``python -m aios.servers.evidence``.

Tools are declared per ``contracts/evidence.tools.yaml``. This module provides the server
skeleton, the shared tool-error wrapper (reused by the other evidence tools) and
``verify_chain``. The server behaves the same in build, runtime and assurance mode
(services-overview section 3.10).

Start order inside :func:`main` (nothing happens at import time):
``get_context()`` -> ``startup_or_exit()`` -> build the server -> run on stdio.
An invalid context or configuration writes the reason to stderr and exits with status 1,
before anything is created on disk. stdout carries only MCP protocol messages.

Errors are returned to the caller as data (``{"error": {code, message, retryable}}``), never
as an MCP ``isError`` result and never with a traceback or a file path.
"""

from __future__ import annotations

import functools
import re
import sys
import traceback
from collections.abc import Callable
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from aios.common.config import startup_or_exit
from aios.common.context import ContextError, get_context
from aios.common.errors import ToolError, error_envelope
from aios.common.filelock import LockTimeout
from aios.common.ids import new_ulid
from aios.evidence import chain, spool

__all__ = ["SERVER_NAME", "build_server", "main", "tool_errors", "verify_chain"]

SERVER_NAME = "evidence"

_CASE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_CASE_ID_HINT = "case_id must be 1-128 characters of letters, digits, '_', '.', '-' and not start with '.' or '-'"

# Declared as a plain string in the tool schema, but typed ``Any`` so that a wrong type or a
# missing value reaches our own check and comes back as SCHEMA_VIOLATION data instead of the
# SDK's isError validation text.
CaseId = Annotated[Any, Field(json_schema_extra={"type": "string"})]


def check_case_id(case_id: Any) -> str:
    """Return ``case_id`` if it is a safe case id on every platform, else raise SCHEMA_VIOLATION."""
    if (
        not isinstance(case_id, str)
        or _CASE_RE.fullmatch(case_id) is None
        or case_id.split(".", 1)[0].upper() in _WINDOWS_RESERVED
    ):
        raise ToolError("SCHEMA_VIOLATION", f"case_id is missing or not allowed. {_CASE_ID_HINT}; fix it and call again.")
    return case_id


def tool_errors(func: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """Turn every failure of a tool into an error result (the one place that does this)."""

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        try:
            return func(*args, **kwargs)
        except LockTimeout:  # its own message names the lock file and holder pid: not for callers
            return error_envelope(
                "TIMEOUT", "The evidence store is busy (a lock was not acquired in time). Wait a few seconds and call again."
            )
        except ToolError as exc:
            return exc.to_envelope()
        except Exception:  # noqa: BLE001 - nothing else may leak to the caller
            incident = new_ulid()
            print(f"INTERNAL_ERROR {incident} in tool {func.__name__}:\n{traceback.format_exc()}", file=sys.stderr, flush=True)
            return error_envelope(
                "INTERNAL_ERROR",
                f"Internal error (id {incident}). Do not retry; open an exception work item and quote this id.",
            )

    return wrapper


@tool_errors
def verify_chain(case_id: CaseId = None) -> dict[str, Any]:
    """Check the hash chain of one case. A broken chain is a normal result (ok false), not an error."""
    case = check_case_id(case_id)
    try:
        # Read after ingest (evidence-service.md): fold this run's spool in first, never rename it.
        spool.ingest(get_context().run_id, final=False)
    except chain.ChainBroken:
        pass  # nothing was written; chain.verify below reports the break
    result = chain.verify(case)
    return {"ok": result.ok, "records": result.records, "first_break_at": result.first_break_at}


def build_server() -> Any:
    """Create the FastMCP server with the evidence tools registered."""
    server = FastMCP(SERVER_NAME)
    server.tool()(verify_chain)
    return server


def main() -> None:
    try:
        get_context()
    except ContextError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    startup_or_exit()
    build_server().run(transport="stdio")


if __name__ == "__main__":
    main()
