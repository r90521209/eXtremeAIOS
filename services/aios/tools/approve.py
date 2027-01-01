"""Human decision tool: ``python -m aios.tools.approve <item_id> --as human:<id> --decision approved|rejected``.

Records a human decision on an approval through the work-tracker adapter (docs/specs/tracker-service.md
sections 3 and 5; the assurance runner calls :func:`record_decision` to inject decisions). It only records
``decided_by``, ``decided_at`` and ``decision_note``. On a ``pending`` approval it does not check roles: whether
the decider may decide is judged on every read by the tracker rules layer (``invalid_decision``). It is not an
MCP tool.

An ``approved`` or ``rejected`` approval whose stored decision is invalid (the same test the rules layer uses)
can be decided again, by a decider who holds its ``approver_role``. The invalid decision is first made sure to
be on the case's chain (``guard_denial``); if that cannot be done, or the roles or the chain cannot be read or
the chain does not verify, nothing changes (exit 4). A valid decision is never changed, and neither is one the
gateway has accepted (its ``approval`` record names the item), whatever roles its decider has now.

It refuses, writing nothing to the tracker, when the item does not exist or is not an approval, when it is
neither ``pending`` nor holding an invalid decision, when a new decision over an invalid one comes from someone
without the role, when the gateway has acted on the stored decision, when the item changed meanwhile, or when the decider is a roster agent. The tenant and data
directory come only from the run context; there is no ``--tenant`` option.

Exit codes: 0 recorded, 1 refused (nothing changed), 2 usage error, 4 invalid run context, storage or evidence.
Errors are one line on stderr.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Collection, Sequence
from typing import Any

from aios.adapters.tracker.base import TrackerAdapter
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock
from aios.common.config import ConfigInvalid, load_for_service
from aios.common.context import ContextError
from aios.common.errors import ToolError
from aios.tracker.rules import (
    gateway_accepted,
    invalid_decision_reason,
    record_invalid_decision,
)

__all__ = ["Refused", "main", "record_decision"]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_ENVIRONMENT = 4

DECISIONS = ("approved", "rejected")


class Refused(Exception):
    """The decision was not recorded; nothing was changed."""


def record_decision(
    adapter: TrackerAdapter,
    item_id: str,
    decider: str,
    decision: str,
    note: str | None = None,
    *,
    roster: Collection[str] = (),
) -> dict[str, Any]:
    """Record a decision on a pending approval, or over an invalid one, and return the stored item.

    Raises :class:`Refused` when the decision is not valid input, the item is missing, is not an approval or
    holds a decision that cannot be replaced by ``decider``, or ``decider`` is in ``roster`` (agent ids).
    Raises :class:`ToolError` when an invalid decision cannot be judged or recorded.
    """
    if decision not in DECISIONS:
        raise Refused(f"decision must be one of: {', '.join(DECISIONS)}")
    if not isinstance(decider, str) or not decider.startswith("human:") or decider == "human:":
        raise Refused("decider must be a human id of the form human:<id>")
    if decider in roster:
        raise Refused(f"{decider!r} is an agent; only a human can decide")
    try:
        item = adapter.get(item_id)
    except ToolError as exc:
        if exc.code == "TRACKER_UNAVAILABLE":
            raise
        raise Refused(f"item {item_id!r} does not exist") from exc
    if item["type"] != "approval":
        raise Refused(f"item {item_id!r} is not an approval")
    if item["status"] != "pending":
        _check_replaceable(adapter, item, decider, roster)
    fields = {
        "decided_by": decider,
        "decided_at": clock.now().isoformat(timespec="microseconds"),
        "decision_note": note,
    }
    try:
        return adapter.transition(item_id, decision, item["version"], fields)
    except ToolError as exc:
        if exc.code == "TRACKER_UNAVAILABLE":
            raise
        raise Refused(f"approval {item_id!r} was not changed: {exc}") from exc


def _check_replaceable(
    adapter: TrackerAdapter, item: dict[str, Any], decider: str, roster: Collection[str]
) -> None:
    """Return only if ``decider`` may decide ``item`` again, with its invalid decision already on record."""
    item_id = item["id"]
    try:
        reason = invalid_decision_reason(item, roster, adapter.resolve_human)
        holds_role = reason is not None and item["approver_role"] in adapter.resolve_human(decider)
    except Exception as exc:  # unknown is not invalid: nothing is overwritten
        raise ToolError("INTERNAL_ERROR", f"the roles could not be read; approval {item_id!r} was not changed: {exc}") from exc
    if reason is None:
        raise Refused(f"approval {item_id!r} is {item['status']}, not pending")
    if not holds_role:
        raise Refused(f"approval {item_id!r} was not changed: {decider!r} does not hold its approver role")
    try:
        accepted = gateway_accepted(item)
    except Exception as exc:
        raise ToolError("INTERNAL_ERROR", f"the evidence cannot be checked; approval {item_id!r} was not changed: {exc}") from exc
    if accepted:
        raise Refused(f"approval {item_id!r} was not changed: the gateway has already acted on its decision")
    try:
        record_invalid_decision(item, "approve", reason)
    except Exception as exc:
        raise ToolError(
            "INTERNAL_ERROR", f"the invalid decision could not be recorded; approval {item_id!r} was not changed: {exc}"
        ) from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m aios.tools.approve", description="Record a human decision on an approval."
    )
    parser.add_argument("item_id")
    parser.add_argument("--as", dest="decider", required=True, metavar="human:<id>")
    parser.add_argument("--decision", required=True, choices=DECISIONS)
    parser.add_argument("--note")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)  # exits 2 on a usage error
    try:
        roster = frozenset(load_for_service().roster)
        item = record_decision(LocalTrackerAdapter(), args.item_id, args.decider, args.decision, args.note, roster=roster)
    except Refused as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except (ContextError, ConfigInvalid, ToolError, OSError) as exc:
        print(f"environment error: {' '.join(str(exc).split())}", file=sys.stderr)
        return EXIT_ENVIRONMENT
    print(f"{item['id']} {item['status']} by {args.decider}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
