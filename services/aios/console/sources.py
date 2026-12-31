"""Read-only access to the systems of record (spec section 4). Nothing here writes a file or a row.

- Tracker: the local adapter with every connection opened ``mode=ro`` and every write method refused, behind the
  tracker rules layer (``get_case`` is the rules layer's own). The rules layer's one write on a read (a
  ``guard_denial`` record for an invalid decision) is switched off here.
- Gateway: ``actions.sqlite`` opened ``mode=ro`` (``ActionStore`` creates tables on construction, so it is not
  used).
- Evidence: the case's JSONL file read without taking the chain lock (taking it writes the lock file); a last line
  that is not terminated yet (a writer is in the middle of an append) is not shown.
- ERP: ``connect_readonly`` of the mock ERP (SQLite refuses every write).
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from aios.adapters.erp.mock import db as erp_db
from aios.adapters.tracker.local import DB_FILENAME, LocalTrackerAdapter
from aios.common.context import REPO_ROOT, get_context
from aios.common.errors import ToolError
from aios.gateway.store import DB_NAME as GATEWAY_DB
from aios.tracker.rules import TrackerRules

__all__ = [
    "CASE_ID_RE",
    "ReadOnlyRules",
    "ReadOnlyTracker",
    "SourceUnavailable",
    "erp_events",
    "erp_outbox",
    "evidence_records",
    "gateway_actions",
    "gateway_history_since",
    "parse_time",
]

CASE_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")  # the evidence chain's case id format
_BUSY_MS = 5000
_DATA_LIMIT = 4000  # characters of one evidence ``data`` shown; longer data is cut (spec section 6)


class SourceUnavailable(Exception):
    """A data source cannot be read; the page still shows the others and names this one."""

    def __init__(self, source: str, why: str) -> None:
        super().__init__(f"{source}: {why}")
        self.source = source


def parse_time(text: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _open_ro(path: Path, source: str) -> sqlite3.Connection:
    if not path.exists():
        raise SourceUnavailable(source, "the database does not exist yet")
    db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=_BUSY_MS / 1000)
    db.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    return db


class ReadOnlyTracker(LocalTrackerAdapter):
    """The local tracker adapter with read-only connections; creating one touches no file."""

    def __init__(self) -> None:  # deliberately not calling super().__init__ (it creates tables)
        context = get_context()
        self._tenant = context.tenant
        self._path = context.data_dir / DB_FILENAME

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        try:
            db = _open_ro(self._path, "tracker")
        except SourceUnavailable:
            raise
        except sqlite3.Error as exc:
            raise SourceUnavailable("tracker", str(exc)) from exc
        try:
            db.row_factory = sqlite3.Row
            yield db
        except sqlite3.Error as exc:
            raise SourceUnavailable("tracker", str(exc)) from exc
        finally:
            db.close()

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        raise PermissionError("the console never writes to the tracker")
        yield  # pragma: no cover - makes this a generator like the method it replaces


class ReadOnlyRules(TrackerRules):
    """The rules layer for reads; a read here never appends evidence."""

    @staticmethod
    def _record_invalid_decision(approval: Mapping[str, Any], tool: str, reason: str) -> None:
        return None


def case_view(rules: TrackerRules, case_id: str) -> dict[str, Any] | None:
    """``get_case`` of the rules layer, or None if there is no such case."""
    try:
        return rules.get_case(case_id)
    except ToolError as exc:
        if exc.code in {"NOT_FOUND", "SCHEMA_VIOLATION"}:
            return None
        raise


# --- gateway ---------------------------------------------------------------------------------------


def _gateway_path() -> Path:
    return get_context().data_dir / "gateway" / GATEWAY_DB


def gateway_actions(case_id: str | None = None) -> list[dict[str, Any]]:
    """Action requests (all states), oldest first; of one case when ``case_id`` is given."""
    try:
        with closing(_open_ro(_gateway_path(), "gateway")) as db:
            rows = db.execute("SELECT record FROM action_requests ORDER BY rowid").fetchall()
    except sqlite3.Error as exc:
        raise SourceUnavailable("gateway", str(exc)) from exc
    records = [json.loads(row[0]) for row in rows]
    return records if case_id is None else [r for r in records if r.get("case_id") == case_id]


def gateway_history_since(since: datetime) -> list[tuple[str | None, str]]:
    """(from_state, to_state) of every state change recorded at or after ``since``."""
    try:
        with closing(_open_ro(_gateway_path(), "gateway")) as db:
            rows = db.execute("SELECT from_state, to_state, at FROM state_history ORDER BY seq").fetchall()
    except sqlite3.Error as exc:
        raise SourceUnavailable("gateway", str(exc)) from exc
    out = []
    for from_state, to_state, at in rows:
        moment = parse_time(at)
        if moment is not None and moment >= since:
            out.append((from_state, to_state))
    return out


# --- evidence --------------------------------------------------------------------------------------


def _shorten(record: dict[str, Any]) -> dict[str, Any]:
    """Cut a long ``data``. Callers clean (mask) the record first: a preview of a cleaned text cannot split an account."""
    data = record.get("data")
    text = json.dumps(data, ensure_ascii=False, default=str)
    if len(text) <= _DATA_LIMIT:
        return record
    preview = text[:_DATA_LIMIT]
    for cut in range(len(preview) - 1, max(len(preview) - 64, 0), -1):  # end at a separator, not inside a word
        if preview[cut] in ' ,"':
            preview = preview[:cut]
            break
    return {**record, "data": {"truncated": True, "length": len(text), "preview": preview}}


def chain_lines(path: Path) -> list[dict[str, Any]]:
    """Every complete record of one chain file, oldest first; no lock, no file is created."""
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise SourceUnavailable("evidence", str(exc)) from exc
    complete = content[: content.rfind(b"\n") + 1] if content else b""
    records = []
    for raw in complete.split(b"\n"):
        if not raw:
            continue
        try:
            record = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise SourceUnavailable("evidence", f"{path.name} has a line that cannot be parsed") from exc
        if isinstance(record, dict):
            records.append(record)
    return records


def evidence_records(
    case_id: str, clean: Callable[[Any], Any], step: str | None = None, kinds: list[str] | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """The case's evidence, newest first, filtered, each record cleaned by ``clean`` and then cut (``data`` over the limit)."""
    path = get_context().data_dir / "evidence" / f"{case_id}.jsonl"
    records = chain_lines(path)
    if step is not None:
        records = [r for r in records if r.get("step_id") == step]
    if kinds:
        records = [r for r in records if r.get("kind") in kinds]
    records.reverse()
    if limit is not None:
        records = records[:limit]
    return [_shorten(clean(r)) for r in records]


def gateway_denials_since(since: datetime) -> int:
    """``guard_denial`` records written by the gateway's own tools at or after ``since``.

    Refusals that change no request state (wrong actor, not in the roster, expired autonomy, case not open,
    submission rules) leave only this record. Hook denials and the tracker's ``invalid_decision`` records
    are not the gateway's: their ``data.tool`` is not a tool of ``contracts/gateway.tools.yaml``.
    """
    contract = yaml.safe_load((REPO_ROOT / "contracts" / "gateway.tools.yaml").read_text(encoding="utf-8"))
    tools = set(contract["tools"])
    count = 0
    for record in evidence_dir_records():
        data = record.get("data")
        when = parse_time(record.get("ts"))
        if (record.get("kind") == "guard_denial" and isinstance(data, dict) and data.get("tool") in tools
                and when is not None and when >= since):
            count += 1
    return count


def evidence_dir_records() -> Iterator[dict[str, Any]]:
    directory = get_context().data_dir / "evidence"
    if directory.is_dir():
        for path in sorted(directory.glob("*.jsonl")):
            yield from chain_lines(path)


# --- ERP -------------------------------------------------------------------------------------------


def _erp_rows(query: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    try:
        with closing(erp_db.connect_readonly()) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(query, params).fetchall()]
    except (sqlite3.Error, erp_db.StorageConfigError) as exc:
        raise SourceUnavailable("erp", str(exc)) from exc


def erp_events(case_id: str) -> list[dict[str, Any]]:
    """Customer, supplier and bank responses of the case, oldest first."""
    rows = _erp_rows("SELECT * FROM events WHERE case_id = ? ORDER BY seq", (case_id,))
    for row in rows:
        for name in ("content", "source"):
            try:
                row[name] = json.loads(row[name]) if isinstance(row[name], str) else row[name]
            except ValueError:
                pass
    return rows


def erp_outbox() -> list[dict[str, Any]]:
    """Every mail of the outbox, newest first. The outbox has no time column: the order is the write order."""
    return _erp_rows("SELECT rowid AS seq, * FROM outbox ORDER BY rowid DESC")
