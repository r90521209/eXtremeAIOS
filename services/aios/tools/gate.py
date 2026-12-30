"""Human gateway tool: ``python -m aios.tools.gate suspend|resume --as human:<id> --reason "..."``.

``suspend`` (XAIOS-294) is the emergency stop: it writes the gateway's suspend flag, which a running
gateway reads at every call, so submit, execute and the other writing tools answer ``SUSPENDED``
without a restart; reads still work. A write that already passed that check runs to its end. The
flag comes first and the ``config_change`` record on the ``_platform`` chain second: if the record
cannot be written the gateway stays suspended and the exit code is 4. A flag that is there already is
kept (its reason is the earliest), and the call is recorded. The evidence chains and the action
records are not checked, because they may be what is broken.

``resume`` (XAIOS-250, D65) removes the suspend flag, whoever set it. It first runs the gateway's
evidence chain check and refuses while any chain is still broken, missing or unreadable, or was
replaced by a new one that lacks the records of a submitted action. Then it records a
``config_change`` on the ``_platform`` chain (who, why, the removed flag) and removes the flag only
when that record is written. A gateway that is suspended in memory only (the flag could not be
written) stays suspended until its process ends.

It is not an MCP tool and no service calls it. Both commands refuse, writing nothing, when the
decider is not ``human:<id>`` or is a roster agent, or the reason is blank; ``resume`` also when the
gateway is not suspended or a chain is broken. The tenant and data directory come only from the run
context; there is no ``--tenant`` option. ``suspend`` must run with the data directory of the
gateway service, so it prints the tenant and the flag's path.

Exit codes: 0 done, 1 refused, 2 usage error, 4 invalid run context, configuration or storage (for
``suspend`` the message says whether this command suspended the gateway).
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

__all__ = ["EvidenceNotWritten", "Refused", "main", "resume", "suspend"]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_ENVIRONMENT = 4

_SUSPEND_REASON = "suspended_by_human"


class Refused(Exception):
    """Nothing was changed: the gateway is as it was."""


class EvidenceNotWritten(Exception):
    """The gateway is suspended, but the record of who suspended it is missing."""


def _check_person(command: str, decider: str, reason: str, roster: Collection[str]) -> None:
    if not decider.startswith("human:") or decider == "human:":
        raise Refused("decider must be a human id of the form human:<id>")
    if decider in roster:
        raise Refused(f"{decider!r} is an agent; only a human can {command}")
    if not reason.strip():
        raise Refused("the reason must not be blank")


def _record(verb: str, decider: str, reason: str, **detail: object) -> None:
    chain.append(
        PLATFORM_CASE,
        "config_change",
        {"type": "human", "id": decider},
        f"gateway {verb} by {decider}"[:400],
        data={"decided_by": decider, "reason": reason, **detail},
    )


def suspend(decider: str, reason: str, *, roster: Collection[str] = ()) -> bool:
    """Set the suspend flag for the person ``decider``; True if it was set already.

    Raises :class:`Refused`, ``OSError`` when the flag cannot be written, and
    :class:`EvidenceNotWritten` when only the record failed: the suspension stands.
    """
    _check_person("suspend", decider, reason, roster)
    with chain_check.locked():
        already = os.path.lexists(chain_check.flag_path())
        if not chain_check.write_flag(_SUSPEND_REASON, decided_by=decider, note=reason):
            raise OSError("the suspend flag cannot be written")
        try:
            _record("suspended", decider, reason, already_suspended=already)
        except Exception as exc:  # stopping matters more than the record of it
            raise EvidenceNotWritten(f"{type(exc).__name__}: {exc}") from exc
    return already


def resume(decider: str, reason: str, *, roster: Collection[str] = ()) -> None:
    """Remove the suspend flag for the person ``decider``; raises :class:`Refused`."""
    _check_person("resume", decider, reason, roster)
    flag = chain_check.flag_path()
    if not os.path.lexists(flag):
        raise Refused("the gateway is not suspended")
    # ActionStore would create an empty one, with nothing to check
    if not (get_context().data_dir / "gateway" / DB_NAME).is_file():
        raise Refused("the action records are missing, so the evidence chains cannot be checked")
    with chain_check.locked():
        store = ActionStore()
        breaks = chain_check.find_breaks(store) or chain_check.find_lost(store)
        if breaks:
            found = ", ".join(f"{b.case_id} ({b.reason}, line {b.break_line})" for b in breaks)
            raise Refused(f"evidence chains are still broken: {found}")
        removed = flag.read_text(encoding="utf-8", errors="replace")
        _record("resumed", decider, reason, removed_flag=removed)  # only a resume has removed_flag
        flag.unlink()


def _where() -> str:
    """Which gateway: with another data directory than the service's, the flag stops nothing."""
    return f"tenant {get_context().tenant}, flag {chain_check.flag_path()}"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m aios.tools.gate", description="Human control of the action gateway.")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("suspend", "stop all writes now; a write that is already running ends normally"),
        ("resume", "lift the suspension"),
    ):
        command = commands.add_parser(name, help=text, description=text)
        command.add_argument("--as", dest="decider", required=True, metavar="human:<id>")
        command.add_argument("--reason", required=True)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)  # exits 2 on a usage error
    stopping = args.command == "suspend"
    already = False
    try:
        roster = frozenset(load_for_service().roster)
        if stopping:
            already = suspend(args.decider, args.reason, roster=roster)
        else:
            resume(args.decider, args.reason, roster=roster)
    except Refused as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILED
    except EvidenceNotWritten as exc:
        detail = " ".join(str(exc).split())
        print(f"the gateway IS suspended ({_where()}), but the evidence was not written: {detail}", file=sys.stderr)
        return EXIT_ENVIRONMENT
    except (ContextError, ConfigInvalid, ToolError, OSError, sqlite3.Error, ValueError) as exc:
        prefix = "this command did NOT suspend the gateway; stop the gateway process instead: " if stopping else ""
        print(f"environment error: {prefix}{' '.join(str(exc).split())}", file=sys.stderr)
        return EXIT_ENVIRONMENT
    if stopping:
        kept = "; it was suspended already, the first reason is kept" if already else ""
        print(f"gateway suspended by {args.decider} ({_where()}){kept}")
    else:
        print(f"gateway resumed by {args.decider}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
