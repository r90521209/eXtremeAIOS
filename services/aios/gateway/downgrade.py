"""Automatic autonomy downgrade (XAIOS-229, D56; docs/05-assurance-autonomy.md section 5). CONTROL CHAIN.

:func:`evaluate` runs at every gateway start and after every ``execute_action`` that brought a
request to a final result. It counts again, per action type, from the gateway's own action records
only (there is no counter file), with the triggers of ``autonomy.yaml`` ``downgrade_triggers``:

- ``action_verification_failures``: ``failed`` or ``compensated`` with ``verification.passed``
  false, at ``verification.at`` (older records without it: ``updated_at``);
- ``invariant_rejections``: ``rejected`` with a failed invariant other than the reserved
  ``erp_preview``, at ``created_at``;
- ``evidence_chain_breaks`` suspends the gateway instead of lowering a level and is evaluated by
  :mod:`aios.gateway.chain_check`; here its entry is only checked.

A count starts at the later of ``now - window_days`` and the last downgrade of the action
(``autonomy_downgrade_log.json``, action type to ``{at, trigger}``), so a level a person restored
is not lowered again for old failures. The new level is the lowest of the runtime, configured and
``set_level`` levels: it only ever goes down, and nothing happens if that changes nothing.

Order: the log, then ``autonomy_state.json`` (each a temporary file and ``os.replace``), then an
``exception`` evidence record (``exception_type: autonomy_downgrade``) on the chain of the case of
the most recent counted request (if that chain is missing, empty or does not verify: on ``_platform``,
with the case id in the data; the missing file is never created), then an exception work item. A failure of the last two does not
undo the downgrade. Each later evaluation completes them from the log and the records; while the
evidence is missing, a level that is not lowered (a crash between the two files) is lowered again.
The evidence counts as written if the chain of the case of any counted request, or ``_platform``, holds it, because a
request stamped before the downgrade can be committed after it.

A failure for one action type does not stop the others; if a level could not be lowered,
:func:`evaluate` raises after all of them, so a gateway start fails. After an execution the
caller only reports it: a lock timeout or another failure then leaves the level as it is until
the next evaluation, which counts from the records again.

One evaluation at a time (its own file lock). The lock is taken while no action lock or chain lock
is held, and inside it only chain locks are taken, so it cannot deadlock with them.
"""

from __future__ import annotations

import json
import operator
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from aios.common import clock
from aios.common.context import get_context
from aios.common.filelock import FileLock
from aios.common.ids import new_ulid
from aios.evidence import chain
from aios.gateway import policy
from aios.gateway.prechecks import PLATFORM_CASE
from aios.gateway.simulate import ERP_PREVIEW_ID

if TYPE_CHECKING:
    from aios.gateway.engine import Gateway

__all__ = ["CHAIN_METRIC", "LOG_NAME", "Trigger", "TriggerError", "evaluate", "read_triggers"]

LOG_NAME = "autonomy_downgrade_log.json"
CHAIN_METRIC = "evidence_chain_breaks"
_EXCEPTION_TYPE = "autonomy_downgrade"
_GATEWAY = {"type": "service", "id": "gateway"}
_OPERATORS: Mapping[str, Callable[[int, int], bool]] = {"gte": operator.ge, "gt": operator.gt}
_LOCK_SECONDS = 10


class TriggerError(Exception):
    """``downgrade_triggers`` cannot be understood; the gateway must not start."""


def _verification_failure(record: Mapping[str, Any]) -> str | None:
    verification = record.get("verification") or {}
    if record["state"] in ("failed", "compensated") and verification.get("passed") is False:
        return verification.get("at") or record["updated_at"]
    return None


def _invariant_rejection(record: Mapping[str, Any]) -> str | None:
    if record["state"] == "rejected" and any(
        not entry["passed"] and entry["id"] != ERP_PREVIEW_ID for entry in record.get("invariant_results") or []
    ):
        return record["created_at"]
    return None


# metric -> (when a record counts, the exception type of the work item; both declared by every process)
_METRICS: Mapping[str, tuple[Callable[[Mapping[str, Any]], str | None], str]] = {
    "action_verification_failures": (_verification_failure, "verification_failed"),
    "invariant_rejections": (_invariant_rejection, "invariant_rejected"),
}


@dataclass(frozen=True)
class Trigger:
    id: str
    metric: str
    window: timedelta
    op: str
    value: int
    set_level: int


def _integer(value: Any, low: int, high: int | None = None) -> bool:
    return type(value) is int and value >= low and (high is None or value <= high)


def read_triggers(autonomy: Mapping[str, Any]) -> list[Trigger]:
    """The level triggers, in file order; anything that cannot be understood raises.

    An ``evidence_chain_breaks`` entry is checked but not returned; ``window_days`` has no effect on it.
    """
    entries = autonomy.get("downgrade_triggers")
    if not isinstance(entries, list):
        raise TriggerError("gateway: downgrade_triggers must be a list")
    triggers: list[Trigger] = []
    seen: set[str] = set()
    for entry in entries:
        ident = entry.get("id")
        when, effect = entry.get("when"), entry.get("effect")
        problem = f"gateway: downgrade trigger '{ident}'"
        if not isinstance(ident, str) or not ident or ident in seen:
            raise TriggerError(f"{problem}: the id must be a unique non-empty string")
        seen.add(ident)
        if not isinstance(when, Mapping) or not isinstance(effect, Mapping):
            raise TriggerError(f"{problem}: when and effect must be objects")
        metric = when.get("metric")
        if metric == CHAIN_METRIC:
            if (
                set(when) - {"window_days"} != {"metric", "op", "value"}
                or when["op"] != "gte"
                or type(when["value"]) is not int
                or when["value"] != 1
                or dict(effect) != {"suspend": True}
                or effect["suspend"] is not True
            ):
                raise TriggerError(f"{problem}: only op gte, value 1 and effect suspend true are supported")
            continue
        if metric not in _METRICS:
            raise TriggerError(f"{problem}: unknown metric {metric!r}")
        if (
            set(when) != {"metric", "window_days", "op", "value"}
            or set(effect) != {"set_level"}
            or not _integer(when["window_days"], 1)
            or when["op"] not in _OPERATORS
            or not _integer(when["value"], 1)
            or not _integer(effect["set_level"], 1, 5)
        ):
            raise TriggerError(f"{problem}: malformed when or effect")
        triggers.append(
            Trigger(ident, metric, timedelta(days=when["window_days"]), when["op"], when["value"], effect["set_level"])
        )
    return triggers


def _warn(message: str) -> None:
    print(f"autonomy downgrade: {message}", file=sys.stderr, flush=True)


def _read_log(path: Path) -> dict[str, dict[str, str]]:
    """The last downgrade of each action; a log that cannot be trusted counts as none (the full window)."""
    try:
        try:
            os.lstat(path)
        except FileNotFoundError:
            return {}
        log = json.loads(path.read_bytes().decode("utf-8"), object_pairs_hook=policy._unique_keys)
        if not isinstance(log, dict):
            raise TypeError("not an object")
        for entry in log.values():
            if not isinstance(entry, dict) or set(entry) != {"at", "trigger"} or not isinstance(entry["trigger"], str):
                raise ValueError("an entry is not {at, trigger}")
            if datetime.fromisoformat(entry["at"]).tzinfo is None:
                raise ValueError("a time has no timezone")
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        _warn(f"cannot read {path}, counting as if there was no earlier downgrade: {exc}")
        return {}
    return log


def _write_json(path: Path, content: Mapping[str, Any]) -> None:
    temporary = path.with_name(f"{path.name}.{new_ulid()}.tmp")
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(content, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _lower(path: Path, gateway: Gateway, action_type: str, level: int) -> None:
    state = policy.read_autonomy_state(path, gateway.actions)  # read again: keep what a person just changed
    state[action_type] = policy.effective_level(level, state.get(action_type))
    _write_json(path, state)


def _counted(
    records: list[dict[str, Any]], action_type: str, trigger: Trigger, until: datetime
) -> list[tuple[datetime, str, dict[str, Any]]]:
    """``(time, action_id, record)`` of the requests in the window ending at ``until``, oldest first."""
    time_of = _METRICS[trigger.metric][0]
    found = []
    for record in records:
        if record["action_type"] != action_type:
            continue
        at = time_of(record)
        if at is not None and datetime.fromisoformat(at) >= until - trigger.window:
            found.append((datetime.fromisoformat(at), record["action_id"], record))
    return sorted(found, key=lambda event: event[:2])


def _recorded(
    events: list[tuple[datetime, str, dict[str, Any]]], action_type: str, at: str
) -> dict[str, Any] | None:
    """The request named by the downgrade's evidence, looked up on the chain of every counted case.

    ``None``: no chain holds the record. An unreadable chain counts as not holding it (the level is
    then lowered again); another failure to read is raised if no other chain holds the record.
    """
    wanted = (_EXCEPTION_TYPE, action_type, at)
    failure: Exception | None = None
    # ``_platform`` last: the evidence goes there when the chain of the case cannot take it
    for case_id in (*dict.fromkeys(event[2]["case_id"] for event in reversed(events)), PLATFORM_CASE):
        try:
            records = chain.read(case_id, kinds=["exception"])
        except (chain.ChainBroken, OSError) as exc:
            _warn(f"cannot read the chain of {case_id}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001 - another chain may still hold the record
            failure = exc
            continue
        for data in (record.get("data") or {} for record in records):
            if (data.get("exception_type"), data.get("action_type"), data.get("at")) != wanted:
                continue
            of_case = case_id if case_id != PLATFORM_CASE else data.get("case_id")
            in_case = [event[2] for event in reversed(events) if event[2]["case_id"] == of_case]
            if not in_case:
                continue
            return next((r for r in in_case if r["action_id"] == data.get("action_id")), in_case[0])
    if failure is not None:
        raise failure
    return None


def _usable(case_id: str) -> bool:
    """Does the case's chain exist, hold records and verify? Anything else is not written to (D65 note)."""
    try:
        result = chain.verify(case_id)
    except Exception:  # noqa: BLE001 - a chain that cannot be checked is not usable
        return False
    return bool(result.ok and result.records > 0)


def _notify(
    gateway: Gateway,
    record: Mapping[str, Any],
    trigger: Trigger,
    at: str,
    old_level: int | None,
    new_level: int,
    *,
    recorded: bool,
) -> None:
    """Evidence, then the work item; each is tried, a failure is left for the next evaluation."""
    action_type, case_id = record["action_type"], record["case_id"]
    title = f"Autonomy downgrade: {action_type} to level {new_level}"
    # A chain that is missing, empty or broken is not written to (it would be rebuilt as a chain that
    # verifies): the evidence and the work item's records go to ``_platform`` then, with the case id.
    usable = _usable(case_id)
    if not recorded:
        try:
            chain.append(
                case_id if usable else PLATFORM_CASE,
                "exception",
                _GATEWAY,
                title,
                data={
                    "exception_type": _EXCEPTION_TYPE,
                    "action_type": action_type,
                    "trigger": trigger.id,
                    "old_level": old_level,
                    "new_level": new_level,
                    "action_id": record["action_id"],
                    "at": at,
                    **({} if usable else {"case_id": case_id}),
                    **({} if old_level is not None else {"old_level_note": "the earlier level was not kept"}),
                },
                action_id=record["action_id"],  # no step_id: this is about the action type, not the step
            )
        except Exception as exc:  # noqa: BLE001 - the downgrade stands
            _warn(f"evidence of {action_type} not written: {type(exc).__name__}: {exc}")
    try:
        gateway.tracker.open_gateway_exception(
            case_id,
            _METRICS[trigger.metric][1],
            title,
            f"The gateway lowered `{action_type}` to autonomy level {new_level} at {at} "
            f"(trigger `{trigger.id}`, most recent request `{record['action_id']}`). Only a person can "
            "restore the level (docs/05-assurance-autonomy.md section 5).",
            f"{_EXCEPTION_TYPE}:{action_type}:{at}",
            get_context().run_id,
            **({} if usable else {"evidence_case": PLATFORM_CASE}),
        )
    except Exception as exc:  # noqa: BLE001 - the downgrade stands
        _warn(f"work item of {action_type} not opened: {type(exc).__name__}: {exc}")


def _complete(
    gateway: Gateway,
    state_path: Path,
    action_type: str,
    entry: Mapping[str, str],
    triggers: list[Trigger],
    records: list[dict[str, Any]],
) -> None:
    """Finish an earlier downgrade whose evidence or work item may be missing (from the log and the records)."""
    trigger = next((t for t in triggers if t.id == entry["trigger"]), None)
    if trigger is None:
        _warn(f"the log entry of {action_type} names trigger '{entry['trigger']}', which is not configured")
        return
    if action_type not in gateway.actions:
        return
    at = datetime.fromisoformat(entry["at"])
    events = [event for event in _counted(records, action_type, trigger, at) if event[0] <= at]
    if not events:
        _warn(f"no request explains the downgrade of {action_type} at {entry['at']}; nothing more is written")
        return
    configured = gateway.autonomy["grants"][action_type]["level"]
    state = policy.read_autonomy_state(state_path, gateway.actions)
    current = policy.effective_level(configured, state.get(action_type))
    try:
        named = _recorded(events, action_type, entry["at"])
    except Exception as exc:
        if current > trigger.set_level:  # cannot tell whether to lower: a failure of the evaluation
            raise
        _warn(f"cannot complete the notification of {action_type}: {type(exc).__name__}: {exc}")
        return
    old_level = None  # what it was before is not logged
    if named is None and current > trigger.set_level:  # interrupted between the log and the state
        _lower(state_path, gateway, action_type, trigger.set_level)
        old_level, current = current, trigger.set_level
    _notify(
        gateway,
        named or events[-1][2],
        trigger,
        entry["at"],
        old_level,
        min(current, trigger.set_level),
        recorded=named is not None,
    )


def _evaluate_action(
    gateway: Gateway,
    state_path: Path,
    log_path: Path,
    action_type: str,
    log: dict[str, dict[str, str]],
    triggers: list[Trigger],
    records: list[dict[str, Any]],
    now: datetime,
) -> None:
    """Lower one action type if its records meet a trigger."""
    configured = gateway.autonomy["grants"][action_type]["level"]
    state = policy.read_autonomy_state(state_path, gateway.actions)
    current = policy.effective_level(configured, state.get(action_type))
    since = datetime.fromisoformat(log[action_type]["at"]) if action_type in log else None
    met: list[tuple[Trigger, dict[str, Any]]] = []
    for trigger in triggers:
        events = [
            event for event in _counted(records, action_type, trigger, now)
            if since is None or event[0] > since
        ]
        if trigger.set_level < current and _OPERATORS[trigger.op](len(events), trigger.value):
            met.append((trigger, events[-1][2]))
    if not met:
        return
    trigger, record = min(met, key=lambda pair: pair[0].set_level)
    at = now.isoformat()
    log[action_type] = {"at": at, "trigger": trigger.id}
    _write_json(log_path, log)
    _lower(state_path, gateway, action_type, trigger.set_level)
    _notify(gateway, record, trigger, at, current, trigger.set_level, recorded=False)


def evaluate(gateway: Gateway) -> None:
    """Complete earlier downgrades, then lower every action type whose records meet a trigger.

    Every action type is tried; raises ``RuntimeError`` at the end if one could not be evaluated
    or lowered. A failed notification alone does not raise.
    """
    directory = get_context().data_dir / "gateway"
    state_path, log_path = directory / policy.AUTONOMY_STATE_NAME, directory / LOG_NAME
    triggers = read_triggers(gateway.autonomy)
    (directory / "locks").mkdir(parents=True, exist_ok=True)
    with FileLock(directory / "locks" / "downgrade", timeout=_LOCK_SECONDS):
        policy.read_autonomy_state(state_path, gateway.actions)  # unreadable: raise before anything is written
        log = _read_log(log_path)
        records = gateway.store.list_all()
        now = clock.now()
        failed: list[str] = []
        for action_type, entry in list(log.items()):
            try:
                _complete(gateway, state_path, action_type, entry, triggers, records)
            except Exception as exc:  # noqa: BLE001 - one action must not stop the evaluation of the others
                _warn(f"cannot complete the downgrade of {action_type}: {type(exc).__name__}: {exc}")
                failed.append(action_type)
        for action_type in gateway.actions:
            try:
                _evaluate_action(gateway, state_path, log_path, action_type, log, triggers, records, now)
            except Exception as exc:  # noqa: BLE001
                _warn(f"cannot downgrade {action_type}: {type(exc).__name__}: {exc}")
                failed.append(action_type)
    if failed:
        raise RuntimeError(f"autonomy downgrade not completed for: {', '.join(dict.fromkeys(failed))}")
