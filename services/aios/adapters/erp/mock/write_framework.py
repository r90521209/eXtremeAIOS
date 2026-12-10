"""The one way the mock ERP changes data (docs/specs/mock-erp.md sections 3 and 6). CONTROL CHAIN.

Called only through :mod:`aios.adapters.erp.mock.writes`, which only the gateway uses; no MCP
server may import either module (tests/unit/test_erp_write_unreachable.py).

:func:`execute` runs one write operation in a single ``BEGIN IMMEDIATE`` transaction, so the
idempotency lookup, the business change, the checks and the idempotency record are atomic and
concurrent writers are serialized:

1. idempotency: a key already recorded for the same operation and request returns the stored
   result without writing; the same key for anything else is an :class:`IdempotencyConflict`;
2. the operation's own business change;
3. self-checks on the resulting database: foreign keys, non-negative stock, balanced journals;
4. fault injection, then the idempotency record and the commit.

With ``preview=True`` steps 2 and 3 run unchanged and the transaction is rolled back; the
idempotency table is neither read nor written and no fault is injected. Every failure rolls the
whole transaction back.

While an operation runs, SQLite's authorizer denies every transaction and savepoint statement,
which covers ``commit()``, ``rollback()``, ``with connection:``, ``executescript()`` and
``isolation_level = None``. A write in which any statement was refused fails, even if the
operation caught the refusal. This guards against mistakes in operations, not against code that
removes the guard or opens its own connection.

The authorizer does not see a rollback made by SQLite's ROLLBACK conflict resolution (a conflict
clause, or ``RAISE`` in a trigger). The write then fails, and statements prepared afterwards are
denied. The two ways to keep writing without being authorized again are closed by the protected
connection (``db.GuardedConnection``, active exactly while the authorizer is installed):
``executemany()`` expands its parameters first, so a rollback swallowed inside a generator happens
before any statement runs, and ``blobopen()`` and foreign cursor factories are refused and recorded
as refusals. The write framework refuses to run on any other connection. ERP sources still must
not use ROLLBACK conflict resolution (tests/unit/test_erp_write_hardening.py); the source scan is
kept as defence in depth.

Any ``sqlite3`` error is reported as an :class:`ErpWriteError` with the original as
``__cause__``: a constraint violation as :class:`IntegrityRejected`, everything else (lock
timeout, missing database, a denied statement) as :class:`DatabaseFailure`. A failure caused by
``sqlite3.OperationalError`` is also an instance of that class, so callers that tell a locked
database apart by its sqlite3 type keep working.

Fault injection is read from ``fault_injection`` of the ERP adapter config::

    fault_injection:
      write_failure_rate: 0.0        # not implemented yet: must stay 0
      duplicate_event_rate: 0.0      # not implemented yet: must stay 0
      delayed_response_ms: 0         # not implemented yet: must stay 0
      operations: {create_quotation: {fail_times: 2}}

``fail_times: N`` makes the next N real writes of that operation fail with
:class:`InjectedFailure`, after which it recovers. The remaining count lives in the
:class:`FaultInjector` instance. Anything not understood is a :class:`FaultConfigError` that
names the field.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Collection, Mapping
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from aios.adapters.erp.mock import db
from aios.common.ids import canonical_json, idempotency_key

__all__ = [
    "DatabaseFailure",
    "ErpWriteError",
    "FaultConfigError",
    "FaultInjector",
    "IdempotencyConflict",
    "InjectedFailure",
    "IntegrityRejected",
    "execute",
    "parse_fault_config",
]

_CENT = Decimal("0.01")
_NOT_IMPLEMENTED_FAULTS = ("write_failure_rate", "duplicate_event_rate", "delayed_response_ms")


class ErpWriteError(Exception):
    """A write was refused or failed; nothing was changed.

    A rollback made by a ROLLBACK conflict clause is handled by the protected connection; see the
    module docstring.
    """


class IntegrityRejected(ErpWriteError):
    """The ERP refuses the transaction because the data would not be valid.

    ``check`` says which rule refused it: ``input``, ``reference``, ``state``, ``foreign_key``,
    ``inventory``, ``balance`` or ``constraint`` (a constraint of the database itself).
    """

    def __init__(self, check: str, message: str) -> None:
        super().__init__(f"{check}: {message}")
        self.check = check


class IdempotencyConflict(ErpWriteError):
    """The idempotency key was already used for another operation or another request."""


class InjectedFailure(ErpWriteError):
    """A configured, deliberate write failure."""


class DatabaseFailure(ErpWriteError):
    """The database could not carry out the write, or refused a statement of the operation."""


class _OperationalFailure(DatabaseFailure, sqlite3.OperationalError):
    """A :class:`DatabaseFailure` (lock timeout, missing file) that keeps its sqlite3 category."""


class FaultConfigError(Exception):
    """The ``fault_injection`` configuration cannot be used."""


def parse_fault_config(section: Any, known: Collection[str]) -> dict[str, int]:
    """Return operation name to ``fail_times`` from a ``fault_injection`` section (None: no faults)."""
    if section is None:
        return {}
    if not isinstance(section, Mapping):
        raise FaultConfigError(f"fault_injection must be a mapping, got {section!r}")
    for name, value in section.items():
        if name in _NOT_IMPLEMENTED_FAULTS:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value != 0:
                raise FaultConfigError(f"fault_injection.{name} is not implemented and must be 0, got {value!r}")
        elif name != "operations":
            raise FaultConfigError(f"fault_injection.{name} is not a known setting")
    operations = section.get("operations", {})
    if not isinstance(operations, Mapping):
        raise FaultConfigError(f"fault_injection.operations must be a mapping, got {operations!r}")
    result: dict[str, int] = {}
    for operation, entry in operations.items():
        field = f"fault_injection.operations.{operation}"
        if operation not in known:
            raise FaultConfigError(f"{field}: no such write operation; known: {', '.join(sorted(known))}")
        if not isinstance(entry, Mapping) or set(entry) != {"fail_times"}:
            raise FaultConfigError(f"{field} must be exactly {{fail_times: <integer>}}, got {entry!r}")
        times = entry["fail_times"]
        if isinstance(times, bool) or not isinstance(times, int) or times < 0:
            raise FaultConfigError(f"{field}.fail_times must be a non-negative integer, got {times!r}")
        result[operation] = times
    return result


class FaultInjector:
    """Counts down the configured failures of each operation."""

    def __init__(self, fail_times: Mapping[str, int]) -> None:
        self._remaining = dict(fail_times)

    def check(self, operation: str) -> None:
        """Raise :class:`InjectedFailure` while ``operation`` still has failures to serve."""
        if self._remaining.get(operation, 0) > 0:
            self._remaining[operation] -= 1
            raise InjectedFailure(f"injected write failure in {operation}")


def _check_foreign_keys(connection: sqlite3.Connection) -> None:
    broken = connection.execute("PRAGMA foreign_key_check").fetchall()
    if broken:
        found = ", ".join(f"{row[0]} row {row[1]} -> {row[2]}" for row in broken)
        raise IntegrityRejected("foreign_key", f"broken references: {found}")


def _check_inventory(connection: sqlite3.Connection) -> None:
    for product_id, on_hand, reserved in connection.execute(
        "SELECT product_id, on_hand, reserved FROM inventory"
    ):
        if Decimal(str(on_hand)) < 0 or Decimal(str(reserved)) < 0:
            raise IntegrityRejected(
                "inventory", f"negative stock for {product_id}: on_hand={on_hand}, reserved={reserved}"
            )


def _cents(value: Any) -> Decimal:
    return Decimal(str(value)).quantize(_CENT, ROUND_HALF_UP)


def _check_balance(connection: sqlite3.Connection) -> None:
    """Debits equal credits per entry_no; amounts are summed in Decimal, rounded to cents."""
    difference: dict[str, Decimal] = {}
    for entry_no, debit, credit in connection.execute("SELECT entry_no, debit, credit FROM gl_entries"):
        try:
            line = _cents(debit) - _cents(credit)
        except InvalidOperation as exc:
            raise IntegrityRejected("balance", f"journal {entry_no} has an unusable amount") from exc
        difference[entry_no] = difference.get(entry_no, Decimal(0)) + line
    unbalanced = sorted(entry_no for entry_no, value in difference.items() if value != 0)
    if unbalanced:
        raise IntegrityRejected("balance", f"debits differ from credits in journal(s): {', '.join(unbalanced)}")


def _self_check(connection: sqlite3.Connection) -> None:
    _check_foreign_keys(connection)
    _check_inventory(connection)
    _check_balance(connection)


def _fingerprint(operation: str, request: dict[str, Any]) -> str:
    try:
        return idempotency_key(operation, request)
    except (TypeError, ValueError, RecursionError) as exc:
        raise IntegrityRejected("input", f"the request is not plain JSON data: {exc}") from exc


def _replay(connection: sqlite3.Connection, key: str, operation: str, fingerprint: str) -> dict[str, Any] | None:
    row = connection.execute("SELECT operation, result FROM idempotency WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    if row[0] != operation:
        raise IdempotencyConflict(f"key {key!r} was already used for {row[0]}, not {operation}")
    try:
        stored = json.loads(row[1])
        same, result = stored["request"] == fingerprint, stored["result"]
    except (TypeError, ValueError, KeyError) as exc:
        raise IdempotencyConflict(f"the record of key {key!r} cannot be read; not executing again") from exc
    if not same:
        raise IdempotencyConflict(f"key {key!r} was already used for {operation} with a different request")
    return result


def _guard_transaction(connection: db.GuardedConnection) -> list[int]:
    """Until the authorizer is removed, nothing may end, open or run outside the transaction.

    The returned list receives the action code of every refusal.
    """
    refused: list[int] = []

    def authorize(action: int, *_: str | None) -> int:
        if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_SAVEPOINT) or not connection.in_transaction:
            refused.append(action)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    # executescript() commits first only when isolation_level is not None. Setting a non-None level
    # executes nothing; with it every executescript() attempts a COMMIT, which is denied.
    connection.isolation_level = "DEFERRED"
    connection.set_authorizer(authorize)
    connection.protect(refused)  # ends together with the authorizer: set_authorizer(None)
    return refused


def execute(
    operation: str,
    key: str,
    request: dict[str, Any],
    apply: Callable[[sqlite3.Connection], dict[str, Any]],
    *,
    preview: bool = False,
    faults: FaultInjector | None = None,
) -> dict[str, Any]:
    """Run ``apply`` as the write ``operation``; return its JSON result.

    ``request`` is everything that determines the change; it identifies the request behind
    ``key``. ``apply`` makes the change on the given connection and returns the result.
    """
    if not isinstance(key, str) or not key.strip():
        raise IntegrityRejected("input", f"idempotency_key must be a non-empty string, got {key!r}")
    fingerprint = _fingerprint(operation, request)
    try:
        connection = db.connect_readwrite()
        try:
            connection.isolation_level = None  # the transaction below is explicit
            connection.execute("BEGIN IMMEDIATE")
            if not preview:
                previous = _replay(connection, key, operation, fingerprint)
                if previous is not None:
                    return previous
            if not isinstance(connection, db.GuardedConnection):  # fail closed
                raise DatabaseFailure(f"{operation} needs a protected connection (db.connect_readwrite)")
            refused = _guard_transaction(connection)
            result = apply(connection)
            connection.set_authorizer(None)
            if not connection.in_transaction:
                raise DatabaseFailure(f"the transaction of {operation} was ended while it ran")
            _self_check(connection)
            if refused:  # the operation swallowed the refusal; it may believe it undid something
                raise DatabaseFailure(f"{operation} attempted a refused transaction statement")
            encoded = canonical_json(result)
            if preview:
                return json.loads(encoded)  # the finally clause rolls everything back
            if faults is not None:
                faults.check(operation)
            record = canonical_json({"request": fingerprint, "result": result})
            connection.execute(
                "INSERT INTO idempotency (key, operation, result) VALUES (?, ?, ?)", (key, operation, record)
            )
            connection.execute("COMMIT")
            return json.loads(encoded)
        finally:
            try:
                connection.set_authorizer(None)
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
            finally:
                connection.close()
    except sqlite3.IntegrityError as exc:
        raise IntegrityRejected("constraint", str(exc)) from exc
    except sqlite3.Error as exc:
        failure = _OperationalFailure if isinstance(exc, sqlite3.OperationalError) else DatabaseFailure
        raise failure(f"{operation} failed in the database: {exc}") from exc
