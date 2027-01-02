"""Human case tool (XAIOS-300, D73; resume: XAIOS-370, D89).

``python -m aios.tools.case resolve-exception <item_id> --as human:<id> --resolution "..."`` moves an ``open``
exception item to ``resolved`` and stores the resolution text; ``python -m aios.tools.case cancel <case_id> --as
human:<id> --reason "..."`` moves an ``open`` or ``on_hold`` case to ``cancelled``; ``python -m aios.tools.case
resume <case_id> --as human:<id> --reason "..."`` moves an ``on_hold`` case back to ``open``. None is an MCP tool,
so agents cannot call them. None checks roles (as ``approve``), and none touches the ERP, gateway actions or
approvals.

Each refuses, changing nothing and writing no evidence, when the item does not exist, has the wrong type or
status, the text is blank, or the actor is not ``human:<id>`` or is a roster agent. ``resume`` also refuses while
the case has an open exception, and for a case handled by a script (``facts.handler``). On success each first appends
one ``work_item_change`` (actor the human, ``data.operation`` ``resolve_exception``, ``cancel_case`` or
``resume_case``, with the text, no top-level ``step_id``; the step of an exception item is in ``data.step_id``) to
the case chain, and only when that succeeded changes the tracker. If the evidence cannot be written the tracker
stays unchanged.

Exit codes: 0 done, 1 refused (nothing changed), 2 usage error, 4 invalid run context, evidence or storage.
Errors are one line on stderr.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Collection, Sequence
from typing import Any

from aios.adapters.tracker.base import TrackerAdapter
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common.config import ConfigInvalid, load_for_service
from aios.common.context import ContextError
from aios.common.errors import ToolError
from aios.dispatcher.run import HANDLER_SCRIPT
from aios.evidence import chain

__all__ = ["Refused", "cancel_case", "main", "resolve_exception", "resume_case"]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_ENVIRONMENT = 4


class Refused(Exception):
    """Nothing was changed and no evidence was written."""


def _check_actor(actor: str, text: str, label: str, roster: Collection[str]) -> None:
    if not isinstance(actor, str) or not actor.startswith("human:") or actor == "human:":
        raise Refused("actor must be a human id of the form human:<id>")
    if actor in roster:
        raise Refused(f"{actor!r} is an agent; only a human can do this")
    if not isinstance(text, str) or not text.strip():
        raise Refused(f"the {label} must not be blank")


def _load(adapter: TrackerAdapter, item_id: str, item_type: str, statuses: Sequence[str]) -> dict[str, Any]:
    try:
        item = adapter.get(item_id)
    except ToolError as exc:
        if exc.code == "TRACKER_UNAVAILABLE":
            raise
        raise Refused(f"item {item_id!r} does not exist") from exc
    if item["type"] != item_type:
        raise Refused(f"item {item_id!r} is not a {item_type}")
    if item["status"] not in statuses:
        raise Refused(f"{item_type} {item_id!r} is {item['status']}, not {' or '.join(statuses)}")
    return item


def _apply(
    adapter: TrackerAdapter,
    item: dict[str, Any],
    actor: str,
    operation: str,
    to_status: str,
    fields: dict[str, Any],
    text_key: str,
    text: str,
) -> dict[str, Any]:
    """Evidence first (raises on failure, tracker untouched), then the tracker."""
    data: dict[str, Any] = {
        "operation": operation,
        "item_id": item["id"],
        "item_type": item["type"],
        "from_status": item["status"],
        "to_status": to_status,
        "actor": actor,
        text_key: text,
    }
    if item["type"] == "exception":
        data["step_id"] = item.get("step_id")
    chain.append(
        item["case_id"],
        "work_item_change",
        {"type": "human", "id": actor},
        f"{operation}: {item['type']} {item['id']} is {to_status}"[:400],
        data=data,
        refs=[{"type": "work_item", "id": item["id"], "operation": operation}],
    )
    try:
        return adapter.transition(item["id"], to_status, item["version"], fields)
    except ToolError as exc:
        if exc.code == "TRACKER_UNAVAILABLE":
            raise
        raise Refused(f"{item['type']} {item['id']!r} was not changed: {exc}") from exc


def resolve_exception(
    adapter: TrackerAdapter, item_id: str, actor: str, resolution: str, *, roster: Collection[str] = ()
) -> dict[str, Any]:
    """Resolve an open exception item; raises :class:`Refused` (nothing written) or an environment error."""
    _check_actor(actor, resolution, "resolution", roster)
    item = _load(adapter, item_id, "exception", ("open",))
    return _apply(adapter, item, actor, "resolve_exception", "resolved", {"resolution": resolution}, "resolution", resolution)


def cancel_case(
    adapter: TrackerAdapter, case_id: str, actor: str, reason: str, *, roster: Collection[str] = ()
) -> dict[str, Any]:
    """Cancel an open or on-hold case; raises :class:`Refused` (nothing written) or an environment error."""
    _check_actor(actor, reason, "reason", roster)
    item = _load(adapter, case_id, "case", ("open", "on_hold"))
    return _apply(adapter, item, actor, "cancel_case", "cancelled", {}, "reason", reason)


def resume_case(
    adapter: TrackerAdapter, case_id: str, actor: str, reason: str, *, roster: Collection[str] = ()
) -> dict[str, Any]:
    """Reopen an on-hold case with no open exception; raises :class:`Refused` (nothing written) or an environment
    error. The dispatcher wakes the case afterwards; a resume approves nothing."""
    _check_actor(actor, reason, "reason", roster)
    item = _load(adapter, case_id, "case", ("on_hold",))
    if (item.get("facts") or {}).get("handler") == HANDLER_SCRIPT:
        raise Refused(
            f"case {case_id!r} is handled by a script (facts.handler); the dispatcher never wakes it, "
            "so a resumed case would stay open with nobody working on it"
        )
    unresolved = adapter.search(type="exception", case_id=case_id, status=["open"])
    if unresolved:
        ids = ", ".join(sorted(e["id"] for e in unresolved))
        raise Refused(f"case {case_id!r} has open exceptions, resolve them first: {ids}")
    return _apply(adapter, item, actor, "resume_case", "open", {}, "reason", reason)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m aios.tools.case", description="Human control of cases and exceptions.")
    commands = parser.add_subparsers(dest="command", required=True)
    resolve = commands.add_parser("resolve-exception", help="resolve an open exception item")
    resolve.add_argument("item_id")
    resolve.add_argument("--as", dest="actor", required=True, metavar="human:<id>")
    resolve.add_argument("--resolution", required=True)
    cancel = commands.add_parser("cancel", help="cancel an open or on-hold case")
    cancel.add_argument("case_id")
    cancel.add_argument("--as", dest="actor", required=True, metavar="human:<id>")
    cancel.add_argument("--reason", required=True)
    resume = commands.add_parser("resume", help="reopen an on-hold case whose exceptions are resolved")
    resume.add_argument("case_id")
    resume.add_argument("--as", dest="actor", required=True, metavar="human:<id>")
    resume.add_argument("--reason", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)  # exits 2 on a usage error
    try:
        roster = frozenset(load_for_service().roster)
        adapter = LocalTrackerAdapter()
        if args.command == "resolve-exception":
            item = resolve_exception(adapter, args.item_id, args.actor, args.resolution, roster=roster)
        elif args.command == "cancel":
            item = cancel_case(adapter, args.case_id, args.actor, args.reason, roster=roster)
        else:
            item = resume_case(adapter, args.case_id, args.actor, args.reason, roster=roster)
    except Refused as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except (ContextError, ConfigInvalid, ToolError, OSError, ValueError, TimeoutError) as exc:
        print(f"environment error: {' '.join(str(exc).split())}", file=sys.stderr)
        return EXIT_ENVIRONMENT
    print(f"{item['id']} {item['status']} by {args.actor}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
