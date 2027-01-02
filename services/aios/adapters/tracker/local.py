"""Local work-tracker adapter: one SQLite file per tenant (tracker-service.md section 5).

The database is ``<data_dir>/tracker.sqlite`` (``data_dir`` is the tenant directory from
:func:`aios.common.context.get_context`, so ``AIOS_DATA_DIR`` applies), with tables ``items``,
``comments`` and ``changes``. Every write (create, update, transition, set_facts, comment) is
one ``BEGIN IMMEDIATE`` transaction: the idempotency or version check, the item row and the
``changes`` row commit together or not at all, and writers in other processes wait.
``create`` and ``transition`` can also require, in that same transaction, that the item's case is
``open`` (``require_open_case``, D36). Each write
adds one to the item's ``version``. A new connection is opened per call; no state is kept in
memory, so a process may be stopped and restarted at any time.

Human roles come from the tenant's ``adapters/work-tracker.local.yaml``
``identities.human_users``.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import yaml

from aios.adapters.tracker.base import (
    INITIAL_STATUS,
    TYPE_FIELDS,
    CaseNotOpen,
    Change,
    ChangeSet,
    CreateResult,
    TrackerAdapter,
)
from aios.common import clock
from aios.common.context import REPO_ROOT, get_context
from aios.common.errors import ToolError
from aios.common.ids import canonical_json, new_ulid

__all__ = ["DB_FILENAME", "LocalTrackerAdapter"]

DB_FILENAME = "tracker.sqlite"
BUSY_TIMEOUT_SECONDS = 10  # technical lock timeout, not a business threshold
MAX_SQLITE_INTEGER = 2**63 - 1

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS items (
        id TEXT PRIMARY KEY,
        idempotency_key TEXT NOT NULL UNIQUE,
        type TEXT NOT NULL,
        status TEXT NOT NULL,
        case_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        version INTEGER NOT NULL,
        fields TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS comments (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        id TEXT NOT NULL UNIQUE,
        item_id TEXT NOT NULL REFERENCES items(id),
        author TEXT NOT NULL,
        body TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS changes (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id TEXT NOT NULL,
        case_id TEXT,
        version INTEGER NOT NULL,
        changed_at TEXT NOT NULL
    )""",
)
# Fields a caller may set besides TYPE_FIELDS; the rest of the common fields are the store's.
_TEXT_FIELDS = ("process_id", "title", "summary_md")


def _invalid(message: str) -> ToolError:
    return ToolError("SCHEMA_VIOLATION", message)


def _timestamp(value: datetime) -> str:
    """Fixed-width UTC text, so that string order is time order."""
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _dump(value: Any) -> str:
    try:
        return canonical_json(value)
    except (TypeError, ValueError) as exc:
        raise _invalid(f"value cannot be stored as JSON: {exc}") from exc


def _require_text(name: str, value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise _invalid(f"{name} must be a non-blank string")
    return value


def _check_fields(item_type: str, fields: Mapping[str, Any], extra: tuple[str, ...]) -> dict[str, Any]:
    allowed = {*_TEXT_FIELDS, *TYPE_FIELDS[item_type], *extra}
    unknown = sorted(set(fields) - allowed)
    if unknown:
        raise _invalid(f"fields not allowed here for type {item_type}: {', '.join(unknown)}")
    return dict(fields)


class LocalTrackerAdapter(TrackerAdapter):
    def __init__(self) -> None:
        context = get_context()
        self._tenant = context.tenant
        self._path = context.data_dir / DB_FILENAME
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._transaction() as db:
            for statement in _SCHEMA:
                db.execute(statement)

    # --- connections -------------------------------------------------------------------
    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        try:
            db = sqlite3.connect(self._path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None)
            try:
                db.row_factory = sqlite3.Row
                yield db
            finally:
                db.close()  # closing rolls back an open transaction
        except sqlite3.OperationalError as exc:
            raise ToolError("TRACKER_UNAVAILABLE", f"local tracker database is unavailable: {exc}") from exc
        except sqlite3.Error as exc:
            raise ToolError("INTERNAL_ERROR", f"local tracker database error: {exc}") from exc

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """A write transaction that holds the database write lock from the first read."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.execute("COMMIT")

    # --- rows --------------------------------------------------------------------------
    def _item(self, row: sqlite3.Row) -> dict[str, Any]:
        stored = json.loads(row["fields"])
        item = {name: stored.get(name) for name in (*_TEXT_FIELDS, *TYPE_FIELDS[row["type"]])}
        for name in ("id", "type", "status", "case_id", "created_at", "updated_at", "version"):
            item[name] = row[name]
        item["tenant_id"] = self._tenant
        if row["type"] == "case" and item["facts"] is None:
            item["facts"] = {}
        return item

    def _row(self, db: sqlite3.Connection, item_id: str) -> sqlite3.Row:
        row = db.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise _invalid(f"no item with id {item_id!r}")
        return row

    def _case_row(self, db: sqlite3.Connection, case_id: str) -> sqlite3.Row:
        row = self._row(db, case_id)
        if row["type"] != "case":
            raise _invalid(f"item {case_id!r} is a {row['type']}, not a case")
        return row

    def _require_open_case(self, db: sqlite3.Connection, case_id: Any) -> None:
        """Fail closed unless the case exists, is a case and is exactly ``open``.

        Runs on the caller's connection, inside its ``BEGIN IMMEDIATE`` transaction, so the
        write lock is held from this read to the write.
        """
        row = None
        if isinstance(case_id, str):
            row = db.execute("SELECT type, status FROM items WHERE id = ?", (case_id,)).fetchone()
        if row is None or row["type"] != "case" or row["status"] != "open":
            raise CaseNotOpen()

    @staticmethod
    def _record_change(db: sqlite3.Connection, item_id: str) -> None:
        db.execute(
            "INSERT INTO changes (item_id, case_id, version, changed_at) "
            "SELECT id, case_id, version, updated_at FROM items WHERE id = ?",
            (item_id,),
        )

    def _write(
        self,
        db: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        status: str | None = None,
        fields: Mapping[str, Any] | None = None,
    ) -> None:
        """Store a new version of ``row`` and its change record (inside the caller's transaction)."""
        stored = json.loads(row["fields"])
        stored.update(fields or {})
        db.execute(
            "UPDATE items SET status = ?, fields = ?, updated_at = ?, version = version + 1 WHERE id = ?",
            (status or row["status"], _dump(stored), _timestamp(clock.now()), row["id"]),
        )
        self._record_change(db, row["id"])

    @staticmethod
    def _check_version(row: sqlite3.Row, expected_version: int) -> None:
        if type(expected_version) is not int:
            raise _invalid("expected_version must be an integer")
        if row["version"] != expected_version:
            raise ToolError(
                "CONFLICT",
                f"item {row['id']} is at version {row['version']}, not {expected_version}; "
                "read it again before deciding whether the change is still needed",
            )

    # --- interface ---------------------------------------------------------------------
    def get(self, item_id: str) -> dict[str, Any]:
        with self._connect() as db:
            return self._item(self._row(db, item_id))

    def search(
        self,
        type: str | None = None,
        status: Sequence[str] | None = None,
        case_id: str | None = None,
        role: str | None = None,
        updated_since: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[str] = []
        if type is not None:
            clauses.append("type = ?")
            values.append(type)
        if status is not None:
            if isinstance(status, str):
                raise _invalid("status must be a list of statuses")
            clauses.append(f"status IN ({', '.join('?' * len(status))})")
            values.extend(status)
        if case_id is not None:
            clauses.append("case_id = ?")
            values.append(case_id)
        if updated_since is not None:
            try:
                since = datetime.fromisoformat(updated_since)
            except (TypeError, ValueError) as exc:
                raise _invalid(f"updated_since is not an ISO 8601 time: {updated_since!r}") from exc
            if since.tzinfo is None:
                raise _invalid("updated_since needs a timezone")
            clauses.append("updated_at >= ?")
            values.append(_timestamp(since))
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as db:
            rows = db.execute(f"SELECT * FROM items{where} ORDER BY rowid", values).fetchall()
        items = [self._item(row) for row in rows]
        return items if role is None else [item for item in items if item.get("role") == role]

    def create(
        self,
        type: str,
        fields: Mapping[str, Any],
        idempotency_key: str,
        *,
        require_open_case: bool = False,
    ) -> CreateResult:
        if type not in TYPE_FIELDS:
            raise _invalid(f"unknown item type {type!r}; use one of {', '.join(TYPE_FIELDS)}")
        _require_text("idempotency_key", idempotency_key)
        # A case is its own case, so its case_id is never given by the caller.
        stored = _check_fields(type, fields, ("status",) if type == "case" else ("status", "case_id"))
        status = _require_text("status", stored.pop("status", INITIAL_STATUS[type]))
        case_id = stored.pop("case_id", None)
        with self._transaction() as db:
            if require_open_case:  # before the idempotency lookup: a closed case refuses a replay too
                self._require_open_case(db, case_id)
            existing = db.execute("SELECT * FROM items WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            if existing is not None:
                result = CreateResult(self._item(existing), created=False)
            else:
                item_id = new_ulid()
                now = _timestamp(clock.now())
                db.execute(
                    "INSERT INTO items (id, idempotency_key, type, status, case_id, created_at, updated_at, "
                    "version, fields) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
                    (item_id, idempotency_key, type, status, item_id if type == "case" else case_id, now, now,
                     _dump(stored)),
                )
                self._record_change(db, item_id)
                result = CreateResult(self._item(self._row(db, item_id)), created=True)
        return result

    def update(self, item_id: str, fields: Mapping[str, Any], expected_version: int) -> dict[str, Any]:
        with self._transaction() as db:
            row = self._row(db, item_id)
            self._check_version(row, expected_version)
            self._write(db, row, fields=_check_fields(row["type"], fields, ()))
            item = self._item(self._row(db, item_id))
        return item

    def transition(
        self,
        item_id: str,
        to_status: str,
        expected_version: int,
        fields: Mapping[str, Any] | None = None,
        *,
        require_open_case: bool = False,
    ) -> dict[str, Any]:
        _require_text("to_status", to_status)
        if fields is not None and not isinstance(fields, Mapping):
            raise _invalid("fields must be an object")
        with self._transaction() as db:
            row = self._row(db, item_id)
            if require_open_case:
                self._require_open_case(db, row["case_id"])
            self._check_version(row, expected_version)
            self._write(db, row, status=to_status, fields=_check_fields(row["type"], fields or {}, ()))
            item = self._item(self._row(db, item_id))
        return item

    def comment(self, item_id: str, body: str, *, author: str) -> str:
        _require_text("body", body)
        _require_text("author", author)
        comment_id = new_ulid()
        with self._transaction() as db:
            row = self._row(db, item_id)
            db.execute(
                "INSERT INTO comments (id, item_id, author, body, created_at) VALUES (?, ?, ?, ?, ?)",
                (comment_id, item_id, author, body, _timestamp(clock.now())),
            )
            self._write(db, row)
        return comment_id

    def get_comments(self, item_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            self._row(db, item_id)
            rows = db.execute(
                "SELECT id, item_id, author, body, created_at FROM comments WHERE item_id = ? ORDER BY seq",
                (item_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_facts(self, case_id: str) -> dict[str, Any]:
        with self._connect() as db:
            return self._item(self._case_row(db, case_id))["facts"]

    def set_facts(self, case_id: str, facts: Mapping[str, Any], expected_version: int) -> dict[str, Any]:
        if not isinstance(facts, Mapping):
            raise _invalid("facts must be an object")
        with self._transaction() as db:
            row = self._case_row(db, case_id)
            self._check_version(row, expected_version)
            self._write(db, row, fields={"facts": dict(facts)})
            item = self._item(self._row(db, case_id))
        return item

    def resolve_human(self, user_ref: str) -> frozenset[str]:
        path = REPO_ROOT / "config" / "tenants" / self._tenant / "adapters" / "work-tracker.local.yaml"
        try:  # "cannot be read" must not look like "has no role" (XAIOS-321)
            config = yaml.safe_load(path.read_text(encoding="utf-8"))
            for user in (config.get("identities") or {}).get("human_users") or []:
                if user.get("id") == user_ref:
                    return frozenset(user.get("roles") or [])
        except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError) as exc:
            raise ToolError(
                "TRACKER_UNAVAILABLE", f"the human identities of tenant {self._tenant} cannot be read: {exc}"
            ) from exc
        return frozenset()

    def changes_since(self, cursor: str | None) -> ChangeSet:
        if cursor is None:
            after = 0
        else:
            try:
                after = int(cursor)
            except (TypeError, ValueError) as exc:
                raise _invalid(f"not a cursor of this tracker: {cursor!r}") from exc
            if not -MAX_SQLITE_INTEGER - 1 <= after <= MAX_SQLITE_INTEGER:
                raise _invalid("not a cursor of this tracker: the number is out of range")
        with self._connect() as db:
            rows = db.execute("SELECT seq, item_id, case_id FROM changes WHERE seq > ? ORDER BY seq", (after,)).fetchall()
        changes = [Change(item_id=row["item_id"], case_id=row["case_id"]) for row in rows]
        return ChangeSet(changes=changes, cursor=str(rows[-1]["seq"] if rows else after))

    def item_url(self, item_id: str) -> str | None:
        return None
