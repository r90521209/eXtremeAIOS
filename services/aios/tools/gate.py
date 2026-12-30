"""Human gateway tool: ``python -m aios.tools.gate resume --as human:<id> --reason "..."`` (XAIOS-250, D65).

``resume`` removes the gateway's suspend flag. It first runs the gateway's evidence chain check and
refuses while any chain is still broken, missing or unreadable, or was replaced by a new one that
lacks the records of a submitted action. Then it records a ``config_change``
on the ``_platform`` chain (who, why, the removed flag) and removes the flag only when that record
is written. It is not an MCP tool and no service calls it. A gateway that is suspended in memory
only (the flag could not be written) stays suspended until its process ends.

It refuses, writing no evidence and keeping the flag, when the decider is not ``human:<id>`` or is
a roster agent, the reason is blank, the gateway is not suspended, or a chain is broken. The tenant
and data directory come only from the run context; there is no ``--tenant`` option.

Exit codes: 0 resumed, 1 refused, 2 usage error, 4 invalid run context or storage. Errors are one
line on stderr.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from collections.abc import Collection, Sequence

from aios.common.config import ConfigInvalid, load_for_service
from aios.common.context import ContextError, get_context
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.gateway import chain_check
from aios.gateway.prechecks import PLATFORM_CASE
from aios.gateway.store import DB_NAME, ActionStore

__all__ = ["Refused", "main", "resume"]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_ENVIRONMENT = 4


class Refused(Exception):
    """The gateway stays suspended."""


def resume(decider: str, reason: str, *, roster: Collection[str] = ()) -> None:
    """Remove the suspend flag for the person ``decider``; raises :class:`Refused`."""
    if not decider.startswith("human:") or decider == "human:":
        raise Refused("decider must be a human id of the form human:<id>")
    if decider in roster:
        raise Refused(f"{decider!r} is an agent; only a human can resume")
    if not reason.strip():
        raise Refused("the reason must not be blank")
    directory = get_context().data_dir / "gateway"
    flag = directory / chain_check.SUSPEND_FLAG_NAME
    if not os.path.lexists(flag):
        raise Refused("the gateway is not suspended")
    if not (directory / DB_NAME).is_file():  # ActionStore would create an empty one, with nothing to check
        raise Refused("the action records are missing, so the evidence chains cannot be checked")
    with chain_check.locked():
        store = ActionStore()
        breaks = chain_check.find_breaks(store) or chain_check.find_lost(store)
        if breaks:
            found = ", ".join(f"{b.case_id} ({b.reason}, line {b.break_line})" for b in breaks)
            raise Refused(f"evidence chains are still broken: {found}")
        removed = flag.read_text(encoding="utf-8", errors="replace")
        chain.append(
            PLATFORM_CASE,
            "config_change",
            {"type": "human", "id": decider},
            f"gateway resumed by {decider}"[:400],
            data={"decided_by": decider, "reason": reason, "removed_flag": removed},
        )
        flag.unlink()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m aios.tools.gate", description="Human control of the action gateway.")
    command = parser.add_subparsers(dest="command", required=True).add_parser("resume", help="lift the suspension")
    command.add_argument("--as", dest="decider", required=True, metavar="human:<id>")
    command.add_argument("--reason", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)  # exits 2 on a usage error
    try:
        resume(args.decider, args.reason, roster=frozenset(load_for_service().roster))
    except Refused as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except (ContextError, ConfigInvalid, ToolError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"environment error: {' '.join(str(exc).split())}", file=sys.stderr)
        return EXIT_ENVIRONMENT
    print(f"gateway resumed by {args.decider}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
