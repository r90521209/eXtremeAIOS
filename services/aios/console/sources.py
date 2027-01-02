"""Read-only access to the systems of record (spec section 4). Nothing here writes a file or a row.

- Tracker: the local adapter with every connection opened ``mode=ro`` and every write method refused, behind the
  tracker rules layer (``get_case`` is the rules layer's own). The rules layer's one write on a read (a
  ``guard_denial`` record for an invalid decision) is switched off here.
- Gateway: ``actions.sqlite`` opened ``mode=ro`` (``ActionStore`` creates tables on construction, so it is not
  used).
- Evidence: the case's JSONL file read without taking the chain lock (taking it writes the lock file); a last line
  that is not terminated yet (a writer is in the middle of an append) is not shown. The chain is checked by the
  evidence library's own function (``chain.check_content``) on the bytes read here.
- ERP: ``connect_readonly`` of the mock ERP (SQLite refuses every write).
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml

from aios.adapters.erp.mock import db as erp_db
from aios.adapters.tracker.local import DB_FILENAME, LocalTrackerAdapter
from aios.common import sqlite_ro
from aios.common.context import REPO_ROOT, get_context
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.gateway.store import DB_NAME as GATEWAY_DB
from aios.tracker.rules import TrackerRules

__all__ = [
    "CASE_ID_RE",
    "ReadOnlyRules",
    "ReadOnlyTracker",
    "SourceUnavailable",
    "erp_events",
    "erp_outbox",
    "erp_supplier_notes",
    "evidence_records",
    "gateway_actions",
    "gateway_history_since",
    "parse_time",
]

CASE_ID_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")  # the evidence chain's case id format
# How long a read of the tracker or the gateway waits for a writer. Several cases at once on a slow disk need more than
# 5 seconds; it stays below the 20 seconds after which the product page gives a request up, so the page learns which
# source it was (XAIOS-368).
_BUSY_SECONDS = 15.0
_DATA_LIMIT = 4000  # characters of one evidence ``data`` shown; longer data is cut (spec section 6)
_REREAD_AFTER_S = 0.2  # technical wait before a last line that looks half written is read again


class SourceUnavailable(Exception):
    """A data source cannot be read; the page still shows the others and names this one."""

    def __init__(self, source: str, why: str) -> None:
        super().__init__(f"{source}: {why}")
        self.source = source


def _unreadable(source: str, exc: Exception) -> SourceUnavailable:
    """The error to raise for ``exc``; the console's window gets the source and the kind of error, no text and no path."""
    kind = getattr(exc, "sqlite_errorname", None) or type(exc).__name__
    print(f"console: {source} could not be read ({kind})", file=sys.stderr, flush=True)
    return SourceUnavailable(source, str(exc))


def parse_time(text: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _open_ro(path: Path, source: str) -> sqlite3.Connection:
    if not path.exists():
        raise SourceUnavailable(source, "the database does not exist yet")
    return sqlite_ro.connect_readonly(path, timeout=_BUSY_SECONDS)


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
            raise _unreadable("tracker", exc) from exc
        try:
            db.row_factory = sqlite3.Row
            yield db
        except sqlite3.Error as exc:
            raise _unreadable("tracker", exc) from exc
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
        raise _unreadable("gateway", exc) from exc
    records = [json.loads(row[0]) for row in rows]
    return records if case_id is None else [r for r in records if r.get("case_id") == case_id]


def gateway_history_since(since: datetime) -> list[tuple[str | None, str]]:
    """(from_state, to_state) of every state change recorded at or after ``since``."""
    try:
        with closing(_open_ro(_gateway_path(), "gateway")) as db:
            rows = db.execute("SELECT from_state, to_state, at FROM state_history ORDER BY seq").fetchall()
    except sqlite3.Error as exc:
        raise _unreadable("gateway", exc) from exc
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


def _chain_bytes(path: Path) -> bytes:
    """The bytes of one chain file (empty while there is none); no lock, no file is created."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""
    except OSError as exc:
        raise _unreadable("evidence", exc) from exc


def _parse_lines(content: bytes, name: str, *, skip_bad: bool = False) -> list[dict[str, Any]]:
    """Every complete record in ``content``, oldest first; a line that cannot be parsed is an error unless skipped."""
    complete = content[: content.rfind(b"\n") + 1] if content else b""
    records = []
    for raw in complete.split(b"\n"):
        if not raw:
            continue
        try:
            record = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            if skip_bad:
                continue
            raise _unreadable("evidence", exc) from exc
        if isinstance(record, dict):
            records.append(record)
    return records


def chain_lines(path: Path) -> list[dict[str, Any]]:
    """Every complete record of one chain file, oldest first; no lock, no file is created."""
    return _parse_lines(_chain_bytes(path), path.name)


def _checked_chain(case_id: str, path: Path) -> tuple[bytes, chain.ChainResult]:
    """The chain's bytes and the verdict on all of them; a half written last line is read once more."""
    tenant = get_context().tenant
    try:
        content = _chain_bytes(path)
        verdict = chain.check_content(content, case_id, tenant, chain.blob_problem)
        if verdict.reason == "truncated":  # a writer may be in the middle of an append
            time.sleep(_REREAD_AFTER_S)
            content = _chain_bytes(path)
            verdict = chain.check_content(content, case_id, tenant, chain.blob_problem)
    except OSError as exc:  # a blob that exists and cannot be read
        raise _unreadable("evidence", exc) from exc
    return content, verdict


def evidence_records(
    case_id: str, clean: Callable[[Any], Any], step: str | None = None, kinds: list[str] | None = None,
    limit: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The case's evidence and the check of its whole chain.

    The records are newest first, filtered, each cleaned by ``clean`` and then cut (``data`` over the limit); a
    line that cannot be parsed is left out, and the check reports it. The filters and ``limit`` do not narrow
    the check.
    """
    path = get_context().data_dir / "evidence" / f"{case_id}.jsonl"
    content, verdict = _checked_chain(case_id, path)
    records = _parse_lines(content, path.name, skip_bad=True)
    if step is not None:
        records = [r for r in records if r.get("step_id") == step]
    if kinds:
        records = [r for r in records if r.get("kind") in kinds]
    records.reverse()
    if limit is not None:
        records = records[:limit]
    check = {"ok": verdict.ok, "records": verdict.records, "break_line": verdict.break_line, "reason": verdict.reason}
    return [_shorten(clean(r)) for r in records], check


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
        if not erp_db.database_path().exists():  # before the first round: nothing is wrong, so nothing is printed
            raise SourceUnavailable("erp", "the database does not exist yet")
        with closing(erp_db.connect_readonly()) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute(query, params).fetchall()]
    except (sqlite3.Error, erp_db.StorageConfigError) as exc:
        raise _unreadable("erp", exc) from exc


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


def erp_supplier_notes(case_id: str) -> list[dict[str, Any]]:
    """What suppliers wrote on the quotes and the invoices of the case (outside text); empty notes are left out."""
    notes: list[dict[str, Any]] = []
    for kind, table in (("quote", "supplier_quotes"), ("invoice", "inbound_invoices")):  # fixed names, not input
        rows = _erp_rows(
            f"SELECT d.supplier_id, s.name AS supplier_name, d.note FROM {table} d "
            "LEFT JOIN suppliers s ON s.id = d.supplier_id WHERE d.case_id = ? ORDER BY d.rowid",
            (case_id,),
        )
        notes.extend({"kind": kind, **row} for row in rows if str(row["note"] or "").strip())
    return notes


def erp_outbox() -> list[dict[str, Any]]:
    """Every mail of the outbox, newest first. The outbox has no time column: the order is the write order."""
    return _erp_rows("SELECT rowid AS seq, * FROM outbox ORDER BY rowid DESC")
