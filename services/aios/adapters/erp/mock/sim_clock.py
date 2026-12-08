"""Simulated clock and scheduled events of the mock ERP (docs/specs/mock-erp.md section 5).

With ``world_simulation.clock: simulated`` the time is the one row of the ``clock`` table, so a
new process reads the same time. It moves only through :func:`advance`; the real time passing
changes nothing. With ``clock: real`` the time is the system time (read through
:mod:`aios.common.clock`, the only module that reads it) and :func:`advance` is refused.

:func:`advance` moves the time forward and, in the same transaction, writes every scheduled
event that has become due to ``events`` (in due-time order, ties in scheduling order, with
``occurred_at`` set to the due time) and marks it fired, so it can never be written twice.
:func:`schedule_event` only records an event in ``scheduled_events``; the rules for when a write
operation schedules one belong to the write operations (XAIOS-51), which call it inside their
own transaction.

Times are stored as text in one fixed format (``YYYY-MM-DDTHH:MM:SS.ffffffZ``, UTC), so text
order is time order. An event scheduled after its due time has passed fires on the next advance
with its (old) due time as ``occurred_at``; ``events.seq`` order and ``occurred_at`` order can
therefore diverge (documented behaviour).

Use :class:`ErpClock` with ``aios.common.clock.use_clock`` so ``clock.now()`` follows it.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Any

from aios.adapters.erp.mock import db
from aios.common import clock

__all__ = [
    "ClockError",
    "ErpClock",
    "advance",
    "clock_mode",
    "initialize",
    "schedule_event",
]

_SIMULATED = "simulated"
_REAL = "real"


class ClockError(Exception):
    """The clock operation was refused; the time and the events are unchanged."""


def clock_mode() -> str:
    """``world_simulation.clock`` of the ERP adapter config: ``simulated`` or ``real``."""
    try:
        mode = db.adapter_config()["world_simulation"]["clock"]
    except (KeyError, TypeError) as exc:
        raise ClockError(f"cannot read world_simulation.clock: {exc!r}") from exc
    if mode not in (_SIMULATED, _REAL):
        raise ClockError(f"world_simulation.clock must be 'simulated' or 'real', got {mode!r}")
    return mode


def _format(value: datetime) -> str:
    value = _aware(value, "time").astimezone(UTC)
    # One fixed width (6-digit microseconds, as the evidence chain does) so the text sorts as time.
    return value.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse(text: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(text)
    except (TypeError, ValueError) as exc:
        raise ClockError(f"cannot read the stored time {text!r}: {exc}") from exc
    if parsed.tzinfo is None:
        raise ClockError(f"the stored time {text!r} has no time zone (UTC expected)")
    return parsed.astimezone(UTC)


def _aware(value: Any, what: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ClockError(f"{what} must be a timezone-aware datetime, got {value!r}")
    return value


def _read_sim_time(connection: sqlite3.Connection) -> datetime:
    row = connection.execute("SELECT sim_time FROM clock WHERE id = 1").fetchone()
    if row is None:
        raise ClockError("the simulated clock has no time yet; initialize() it first")
    return _parse(row[0])


class ErpClock:
    """``aios.common.clock.Clock`` backed by the ``clock`` table (or the system time in real mode)."""

    def now(self) -> datetime:
        if clock_mode() == _REAL:
            return clock.SystemClock().now()
        with closing(db.connect_readonly()) as connection:
            return _read_sim_time(connection)


def initialize(at: datetime) -> None:
    """Set the first simulated time. Refused when a time exists already (time never goes back)."""
    if clock_mode() != _SIMULATED:
        raise ClockError("initialize is only possible with clock: simulated")
    text = _format(at)
    with closing(db.connect_readwrite()) as connection:
        connection.isolation_level = None
        connection.execute("BEGIN IMMEDIATE")
        try:
            if connection.execute("SELECT 1 FROM clock WHERE id = 1").fetchone() is not None:
                raise ClockError("the simulated clock is already set; only advance() moves it")
            connection.execute("INSERT INTO clock (id, sim_time) VALUES (1, ?)", (text,))
            connection.execute("COMMIT")
        finally:
            if connection.in_transaction:
                connection.execute("ROLLBACK")


def _due(connection: sqlite3.Connection, until: datetime) -> list[sqlite3.Row | tuple[Any, ...]]:
    """Unfired scheduled events with due_at <= until, in due-time order, ties by scheduling order."""
    rows = connection.execute(
        "SELECT seq, type, case_id, related_document_id, content, due_at, source "
        "FROM scheduled_events WHERE fired = 0"
    ).fetchall()
    due = [row for row in rows if _parse(row[5]) <= until]
    return sorted(due, key=lambda row: (_parse(row[5]), row[0]))


def advance(
    *, days: float = 0, hours: float = 0, minutes: float = 0, seconds: float = 0
) -> datetime:
    """Move the simulated time forward and write the events that became due; return the new time."""
    if clock_mode() != _SIMULATED:
        raise ClockError("advance is refused with clock: real")
    amounts = (days, hours, minutes, seconds)
    if any(isinstance(a, bool) or not isinstance(a, (int, float)) for a in amounts):
        raise ClockError(f"advance amounts must be int or float, got {amounts!r}")
    try:
        delta = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ClockError(f"invalid advance amount: {exc}") from exc
    if delta <= timedelta(0):
        raise ClockError(f"advance must move the time forward, got {delta}")
    with closing(db.connect_readwrite()) as connection:
        connection.isolation_level = None
        connection.execute("BEGIN IMMEDIATE")
        try:
            try:
                target = _read_sim_time(connection) + delta
            except OverflowError as exc:
                raise ClockError(f"advance moves the time past the supported range: {exc}") from exc
            for seq, type_, case_id, document_id, content, due_at, source in _due(connection, target):
                connection.execute(
                    "INSERT INTO events (type, case_id, related_document_id, content, occurred_at, source) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (type_, case_id, document_id, content, due_at, source),
                )
                connection.execute("UPDATE scheduled_events SET fired = 1 WHERE seq = ?", (seq,))
            connection.execute("UPDATE clock SET sim_time = ? WHERE id = 1", (_format(target),))
            connection.execute("COMMIT")
        finally:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
    return target


def schedule_event(
    connection: sqlite3.Connection,
    *,
    due_at: datetime,
    type: str,
    case_id: str | None = None,
    related_document_id: str | None = None,
    content: str | None = None,
    source: dict[str, Any],
) -> int:
    """Record an event that :func:`advance` writes to ``events`` once the time reaches ``due_at``.

    Runs on the caller's connection and transaction (it neither commits nor rolls back), so a
    write operation schedules atomically with its own change. Returns the scheduling order number.
    """
    if not isinstance(type, str) or not type.strip():
        raise ClockError(f"type must be a non-empty string, got {type!r}")
    if not isinstance(source, dict) or not source:
        raise ClockError(f"source must be a non-empty dict (docs/specs/mock-erp.md section 4), got {source!r}")
    try:
        source_text = json.dumps(source, sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ClockError(f"source must be JSON-serializable: {exc}") from exc
    cursor = connection.execute(
        "INSERT INTO scheduled_events (type, case_id, related_document_id, content, due_at, source) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (type, case_id, related_document_id, content, _format(due_at), source_text),
    )
    seq = cursor.lastrowid
    if seq is None:
        raise ClockError("the scheduled event was not recorded")
    return seq
