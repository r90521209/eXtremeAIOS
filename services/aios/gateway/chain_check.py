"""Suspend the gateway when an evidence chain is broken or cannot be read (XAIOS-250, D65). CONTROL CHAIN.

:func:`check` runs at every gateway start and after every ``execute_action`` that brought a request
to a final result, when ``downgrade_triggers`` has ``evidence_chain_breaks``. It verifies the chain
of every case that has an action record. A chain that does not verify, is missing or empty, or
cannot be read is a break.

On a break, in this order: the suspend flag, then one ``exception`` record on the ``_platform``
chain, then an exception work item of the case. The procedure never writes to the chain of the
broken case and never creates its file. A break is the same one when case, line, record and reason
are the same: it is recorded and opened once, across restarts, until a person resumes; a break
after a resume (the latest ``config_change`` on ``_platform``) is new and gets its own record and
item (the resume's record id is part of the item key). A failure of the record or the item
is only reported and is tried again at the next check.

Fail closed: when the flag cannot be written or the action records cannot be listed, this gateway
stays suspended in memory until the process ends.

Only a person removes the flag (:mod:`aios.tools.gate`); a person can also set it there (XAIOS-294).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aios.common import clock
from aios.common.context import get_context
from aios.common.filelock import FileLock
from aios.evidence import chain
from aios.gateway import downgrade
from aios.gateway.prechecks import PLATFORM_CASE

if TYPE_CHECKING:
    from aios.gateway.engine import Gateway
    from aios.gateway.store import ActionStore

__all__ = [
    "SUSPEND_FLAG_NAME", "Break", "check", "find_breaks", "find_lost", "flag_path", "locked", "write_flag",
]

SUSPEND_FLAG_NAME = "suspended.json"
_REASON = "evidence_chain_broken"
_EXCEPTION_TYPE = "other"  # declared by every process
_GATEWAY = {"type": "service", "id": "gateway"}
_LOCK_SECONDS = 10
_NEVER_SUBMITTED = frozenset({"simulated", "rejected", "expired"})  # may lack a ``simulation`` record


@dataclass(frozen=True)
class Break:
    """One broken place; all four fields together identify it."""

    case_id: str
    break_line: int | None
    first_break_at: str | None
    reason: str


def _warn(message: str) -> None:
    print(f"evidence chain check: {message}", file=sys.stderr, flush=True)


def _break_of(case_id: str) -> Break | None:
    try:
        result = chain.verify(case_id)
        # ``verify`` accepts a missing or empty file; for a case with actions either is a break.
        if result.ok and result.records == 0:
            return Break(case_id, None, None, "missing")
    except Exception as exc:  # noqa: BLE001 - a chain that cannot be checked counts as broken
        _warn(f"cannot read the chain of {case_id}: {type(exc).__name__}: {exc}")
        return Break(case_id, None, None, f"unreadable: {getattr(exc, 'code', type(exc).__name__)}")
    if result.ok:
        return None
    return Break(case_id, result.break_line, result.first_break_at, str(result.reason))


def find_breaks(store: ActionStore) -> list[Break]:
    """Verify the chain of every case that has an action record; reads only."""
    cases = dict.fromkeys(record["case_id"] for record in store.list_all())
    return [found for found in map(_break_of, cases) if found is not None]


def find_lost(store: ActionStore) -> list[Break]:
    """Cases whose chain lacks the ``simulation`` record of an action that was submitted; reads only.

    A chain that was moved away and started again by a later writer verifies, but has lost these
    records. A submitted action always has one: a request whose evidence could not be written expires.
    """
    actions: dict[str, set[str]] = {}
    for record in store.list_all():
        if record["state"] not in _NEVER_SUBMITTED:
            actions.setdefault(record["case_id"], set()).add(record["action_id"])
    return [
        Break(case_id, None, None, "records lost")
        for case_id, wanted in actions.items()
        if wanted - {record["action_id"] for record in chain.read(case_id, kinds=["simulation"])}
    ]


@contextmanager
def locked() -> Iterator[None]:
    """One writer of the suspend flag at a time: a suspending gateway or the human tool."""
    directory = get_context().data_dir / "gateway" / "locks"
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(directory / "suspend", timeout=_LOCK_SECONDS):
        yield


def flag_path() -> Path:
    return get_context().data_dir / "gateway" / SUSPEND_FLAG_NAME


def write_flag(reason: str, **detail: Any) -> bool:
    """Write the flag unless there is one (the earliest reason is kept); False if it cannot be done.

    The caller holds :func:`locked`.
    """
    path = flag_path()
    try:
        try:
            os.lstat(path)
        except FileNotFoundError:
            downgrade._write_json(path, {"at": clock.now().isoformat(), "reason": reason, **detail})
    except OSError as exc:
        _warn(f"cannot write {path}: {exc}")
        return False
    return True


def _since_resume() -> tuple[str | None, list[dict[str, Any]]]:
    """``(record id of the most recent resume, the _platform exception records after it)``.

    A resume is the ``config_change`` that :mod:`aios.tools.gate` writes (only it has
    ``data.removed_flag``; other ``config_change`` records do not count); without one every
    exception record counts (oldest first, as ``chain.read`` returns them).
    """
    resume_id: str | None = None
    exceptions: list[dict[str, Any]] = []
    for record in chain.read(PLATFORM_CASE, kinds=["config_change", "exception"]):
        if record.get("kind") == "config_change":
            if "removed_flag" not in chain.full_data(record):  # a long reason or flag is stored as a blob
                continue  # another change (a restored level, ...), not a resume
            resume_id, exceptions = record.get("record_id"), []
        else:
            exceptions.append(record)
    return resume_id, exceptions


def _record(found: Break) -> None:
    """The ``_platform`` record of a break, once since the last resume."""
    wanted = {"exception_type": _REASON, **asdict(found)}
    for record in _since_resume()[1]:
        data = record.get("data") or {}
        if all(data.get(key) == value for key, value in wanted.items()):
            return
    chain.append(
        PLATFORM_CASE,
        "exception",
        _GATEWAY,
        f"evidence chain broken: case {found.case_id} ({found.reason}); gateway suspended"[:400],
        data=wanted,
    )


def _open_item(gateway: Gateway, found: Break) -> None:
    where = "the whole file" if found.break_line is None else f"line {found.break_line}"
    resume_id = _since_resume()[0]  # a break after a resume is a new one: its own work item
    key = f"{_REASON}:{found.case_id}:{found.break_line}:{found.first_break_at}:{found.reason}"
    gateway.tracker.open_gateway_exception(
        found.case_id,
        _EXCEPTION_TYPE,
        f"Evidence chain broken: {found.case_id}",
        f"The evidence chain of this case is broken at {where} (`{found.reason}`). The gateway suspended "
        "all writes of the tenant. Repair the chain, then a person resumes with "
        "`python -m aios.tools.gate resume`.",
        key if resume_id is None else f"{key}:after:{resume_id}",
        get_context().run_id,
        evidence_case=PLATFORM_CASE,  # never the broken chain
    )


def check(gateway: Gateway) -> bool:
    """Suspend the gateway if a chain is broken.

    False: a needed suspension could not be written to disk (flag not writable, records not
    listed); the gateway is then suspended in memory.
    """
    triggers = gateway.autonomy["downgrade_triggers"]
    if not any(t["when"].get("metric") == downgrade.CHAIN_METRIC for t in triggers):
        return True
    flagged = False
    try:
        breaks = find_breaks(gateway.store)
        if not breaks:
            return True
        with locked():
            flagged = write_flag(_REASON, breaks=[asdict(b) for b in breaks])
            for found in breaks:
                for name, write in (("evidence", _record), ("work item", lambda b: _open_item(gateway, b))):
                    try:
                        write(found)
                    except Exception as exc:  # noqa: BLE001 - the suspension stands
                        _warn(f"{name} of {found.case_id} not written: {type(exc).__name__}: {exc}")
    except Exception as exc:  # noqa: BLE001 - fail closed
        _warn(f"not completed: {type(exc).__name__}: {exc}")
    if not flagged:
        gateway.suspended = True
    return flagged
