"""Evidence MCP server (stdio): ``python -m aios.servers.evidence``.

Tools are declared per ``contracts/evidence.tools.yaml``. This module provides the server
skeleton, the shared tool-error wrapper (reused by the other evidence tools), ``verify_chain``
and the append-only write tools ``append_decision`` and ``append_review``. The server behaves the
same in build, runtime and assurance mode (services-overview section 3.10).

Start order inside :func:`main` (nothing happens at import time):
``get_context()`` -> ``startup_or_exit()`` -> build the server -> run on stdio.
An invalid context or configuration writes the reason to stderr and exits with status 1,
before anything is created on disk. stdout carries only MCP protocol messages.

Errors are returned to the caller as data (``{"error": {code, message, retryable}}``), never
as an MCP ``isError`` result and never with a traceback or a file path.

Write tools (XAIOS-40) are append-only: the only evidence write used is ``chain.append``; there is
no update, delete or repair tool. The server checks, in this fixed order, structure -> roster ->
role -> run_id. These checks are a second layer behind the hook. The server cannot see Claude's
``agent_type``, so "actor is the real caller" is enforced only by hook G1 (pretool_guard.py); the
server does not replace the hook, it only refuses actors outside the roster, non-verifiers on
``append_review`` and a run_id that is not the current run. The roster is loaded once at startup
(``Config.roster``) and passed in; it is never re-read per call.
"""

from __future__ import annotations

import functools
import math
import re
import sys
import traceback
from collections.abc import Callable, Mapping
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from aios.common.config import startup_or_exit
from aios.common.context import ContextError, get_context
from aios.common.errors import ToolError, error_envelope
from aios.common.filelock import LockTimeout
from aios.common.ids import new_ulid
from aios.evidence import chain, spool

__all__ = ["SERVER_NAME", "build_server", "main", "make_write_tools", "tool_errors", "verify_chain"]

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
Text = Annotated[Any, Field(json_schema_extra={"type": "string"})]
Items = Annotated[Any, Field(json_schema_extra={"type": "array"})]


def check_case_id(case_id: Any) -> str:
    """Return ``case_id`` if it is a safe case id on every platform, else raise SCHEMA_VIOLATION."""
    if (
        not isinstance(case_id, str)
        or _CASE_RE.fullmatch(case_id) is None
        or case_id.endswith(".")  # services-overview rule 10: no trailing period
        or case_id.split(".", 1)[0].upper() in _WINDOWS_RESERVED
    ):
        raise ToolError("SCHEMA_VIOLATION", f"case_id is missing or not allowed. {_CASE_ID_HINT}; fix it and call again.")
    return case_id


def _internal_error(tool: str, detail: str) -> dict[str, Any]:
    incident = new_ulid()
    print(f"INTERNAL_ERROR {incident} in tool {tool}:\n{detail}", file=sys.stderr, flush=True)
    return error_envelope(
        "INTERNAL_ERROR",
        f"Internal error (id {incident}). Do not retry; open an exception work item and quote this id.",
    )


def tool_errors(
    func: Callable[..., dict[str, Any]] | None = None, *, allowed: frozenset[str] | None = None
) -> Any:
    """Turn every failure of a tool into an error result (the one place that does this).

    Bare ``@tool_errors`` returns any ToolError as data (read tools). ``@tool_errors(allowed=...)``
    is for write tools: only the codes in ``allowed`` (the tool's contract ``errors``) and the
    generic TIMEOUT may be returned; any other code becomes INTERNAL_ERROR, and ChainBroken becomes a
    fixed CHAIN_BROKEN message (its own text names a file; the full reason goes to stderr).
    """

    def decorate(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
            try:
                return fn(*args, **kwargs)
            except LockTimeout:  # its own message names the lock file and holder pid: not for callers
                return error_envelope(
                    "TIMEOUT", "The evidence store is busy (a lock was not acquired in time). Wait a few seconds and call again."
                )
            except ToolError as exc:
                if allowed is None:
                    return exc.to_envelope()
                if isinstance(exc, chain.ChainBroken) and "CHAIN_BROKEN" in allowed:
                    print(f"CHAIN_BROKEN in tool {fn.__name__}: {exc.message}", file=sys.stderr, flush=True)
                    return error_envelope(
                        "CHAIN_BROKEN",
                        "The evidence chain of this case is damaged and nothing was written. Do not retry; "
                        "open an exception work item.",
                    )
                if exc.code in allowed or exc.code == "TIMEOUT":
                    return exc.to_envelope()
                return _internal_error(fn.__name__, traceback.format_exc())
            except Exception:  # noqa: BLE001 - nothing else may leak to the caller
                return _internal_error(fn.__name__, traceback.format_exc())

        return wrapper

    return decorate if func is None else decorate(func)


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


# --- write tools (XAIOS-40) ---------------------------------------------------------------

_HUMAN_BUILDER = "human:builder"
_REF_TYPES = frozenset({"erp_document", "work_item", "file", "policy_version", "config_commit"})
_SUMMARY_MAX = 500
# Codes from contracts/evidence.tools.yaml (a contract test keeps these equal to it).
_DECISION_ERRORS = frozenset({"SCHEMA_VIOLATION", "NOT_IN_ROSTER", "ACTOR_MISMATCH", "CHAIN_BROKEN", "INTERNAL_ERROR"})
_REVIEW_ERRORS = frozenset(
    {"SCHEMA_VIOLATION", "NOT_IN_ROSTER", "ROLE_MISMATCH", "ACTOR_MISMATCH", "CHAIN_BROKEN", "INTERNAL_ERROR"}
)
_REQUIRED = {
    "append_decision": ["actor", "run_id", "case_id", "step_id", "summary"],
    "append_review": ["actor", "run_id", "case_id", "step_id", "verdict", "findings"],
}


def _bad(message: str) -> ToolError:
    return ToolError("SCHEMA_VIOLATION", message)


def _text(name: str, value: Any) -> str:
    if not isinstance(value, str):
        raise _bad(f"{name} is required and must be a string; fix it and call again.")
    return value


def _nonblank(name: str, value: Any) -> str:
    if not _text(name, value).strip():
        raise _bad(f"{name} must not be blank; give a non-empty value and call again.")
    return value


def _optional_list(name: str, value: Any) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _bad(f"{name} must be an array when given; fix it or leave it out and call again.")
    return value


def _check_refs(refs: list[Any]) -> list[Any]:
    for i, ref in enumerate(refs):
        if (
            not isinstance(ref, dict)
            or not isinstance(ref.get("id"), str)
            or not ref["id"]
            or ref.get("type") not in _REF_TYPES
            or ("sha256" in ref and not isinstance(ref["sha256"], str))
        ):
            raise _bad(
                f"data_refs[{i}] must be an object with a non-empty string id and a type in "
                f"{sorted(_REF_TYPES)}; fix it and call again."
            )
    return refs


def _check_finite(name: str, value: Any) -> None:
    """Reject NaN/Infinity early (iterative: no recursion-depth dependence)."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, float) and not math.isfinite(item):
            raise _bad(f"{name} contains NaN or Infinity, which cannot be stored; remove it and call again.")
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def _authorize(actor: str, run_id: str, *, roster: Mapping[str, Any], review: bool) -> dict[str, str]:
    """Roster -> role -> run_id (structure was already checked); return the record's actor object."""
    context = get_context()
    if actor == _HUMAN_BUILDER and context.mode == "build":
        identity = {"type": "human", "id": "builder"}
        kind = "human"
    elif actor != _HUMAN_BUILDER and actor in roster:
        identity = {"type": "agent", "id": actor}
        kind = str(roster[actor].get("kind"))
    else:
        raise ToolError("NOT_IN_ROSTER", "actor is not a registered agent in the roster; use your own agent id.")
    if review and kind != "verifiers":
        raise ToolError("ROLE_MISMATCH", "only a verifier from the roster may append an independent review.")
    if run_id != context.run_id:
        raise ToolError("ACTOR_MISMATCH", "run_id does not match the current run; use the run id you were started with.")
    return identity


def _append(
    case_id: str, kind: str, actor: dict[str, str], summary: str, data: dict[str, Any], step_id: str, refs: list[Any]
) -> str:
    try:
        return chain.append(case_id, kind, actor, summary, data=data, step_id=step_id, refs=refs)
    except (ValueError, TypeError):
        # Raised for values chain.append cannot store; its message may echo input, so it is not returned.
        raise _bad(
            "a value in alternatives_considered, data_refs or findings cannot be stored (for example NaN, "
            "Infinity or nesting too deep); fix it and call again."
        ) from None


def make_write_tools(roster: Mapping[str, Any]) -> tuple[Callable[..., dict[str, Any]], Callable[..., dict[str, Any]]]:
    """Return ``(append_decision, append_review)`` bound to the roster loaded at startup."""

    @tool_errors(allowed=_DECISION_ERRORS)
    def append_decision(
        actor: Text = None,
        run_id: Text = None,
        case_id: CaseId = None,
        step_id: Text = None,
        summary: Text = None,
        alternatives_considered: Items = None,
        data_refs: Items = None,
    ) -> dict[str, Any]:
        """Record WHY you chose something, in two or three sentences citing ERP document ids. Append-only."""
        _text("actor", actor)
        _text("run_id", run_id)
        case = check_case_id(case_id)
        step = _nonblank("step_id", step_id)
        text = _text("summary", summary).strip()
        if not text or len(text) > _SUMMARY_MAX:
            raise _bad(f"summary must be 1-{_SUMMARY_MAX} characters after trimming; shorten it and call again.")
        alternatives = _optional_list("alternatives_considered", alternatives_considered)
        refs = _check_refs(_optional_list("data_refs", data_refs))
        _check_finite("alternatives_considered", alternatives)
        _check_finite("data_refs", refs)
        identity = _authorize(actor, run_id, roster=roster, review=False)
        record_id = _append(case, "decision", identity, text, {"alternatives_considered": alternatives}, step, refs)
        return {"record_id": record_id}

    @tool_errors(allowed=_REVIEW_ERRORS)
    def append_review(
        actor: Text = None,
        run_id: Text = None,
        case_id: CaseId = None,
        step_id: Text = None,
        verdict: Text = None,
        findings: Items = None,
    ) -> dict[str, Any]:
        """Record an independent review (assurance-verifier only). Append-only."""
        _text("actor", actor)
        _text("run_id", run_id)
        case = check_case_id(case_id)
        step = _nonblank("step_id", step_id)
        if not isinstance(verdict, str) or verdict not in ("pass", "fail"):
            raise _bad("verdict must be the string 'pass' or 'fail'; fix it and call again.")
        if not isinstance(findings, list):
            raise _bad("findings is required and must be an array (use [] for none); fix it and call again.")
        _check_finite("findings", findings)
        identity = _authorize(actor, run_id, roster=roster, review=True)
        summary = f"independent review: {verdict}, {len(findings)} findings"
        record_id = _append(case, "independent_review", identity, summary, {"verdict": verdict, "findings": findings}, step, [])
        return {"record_id": record_id}

    return append_decision, append_review


def build_server(roster: Mapping[str, Any]) -> Any:
    """Create the FastMCP server with the evidence tools registered (``roster`` = ``Config.roster``)."""
    server = FastMCP(SERVER_NAME)
    server.tool()(verify_chain)
    for tool in make_write_tools(roster):
        server.tool()(tool)
        # Every parameter has a default so that a missing one reaches our own check and comes back as
        # SCHEMA_VIOLATION data; the advertised schema must still say which ones the contract requires.
        registered = server._tool_manager.get_tool(tool.__name__)
        registered.parameters["required"] = _REQUIRED[tool.__name__]
    return server


def main() -> None:
    try:
        get_context()
    except ContextError as exc:
        print(f"ERROR {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    config = startup_or_exit()
    build_server(config.roster).run(transport="stdio")


if __name__ == "__main__":
    main()
