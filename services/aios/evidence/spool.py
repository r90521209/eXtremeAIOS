"""Spool ingest: turn hook spool lines into hash-chained evidence (evidence-service.md section 2).

Hooks append JSON lines to ``<data_dir>/spool/<run_id>.jsonl`` without locking or hashing.
:func:`ingest` converts every complete line into exactly one record, however often it is
called, whether it crashed half way, while a hook is still appending, or while another
process ingests the same run (principles 3 and 8).

Public API: ``ingest(run_id, *, final=False) -> IngestResult`` and ``IngestResult``.

How it works:

- The whole call holds ``FileLock`` on ``<spool>/<run_id>.jsonl`` (``LockTimeout`` propagates
  unchanged). The file is read as bytes and split on ``b"\\n"``; one trailing ``b"\\r"`` per line
  is dropped.
- The dedup key is the record's ref ``{"type": "file", "id": "spool/<run_id>.jsonl#L<n>",
  "sha256": <sha256 of the raw line bytes>}``. "Already ingested" lives on the chain only; the
  check and the append happen under the case lock (``chain._append_once_batch``).
- A last line without a newline is "still being written": skipped with ``final=False``
  (``pending_partial=True``), recorded as malformed ``truncated`` with ``final=True``.
- Only kinds a hook writes (``tool_call``, ``tool_intent``, ``guard_denial``) are accepted. Any
  line that is not a valid spool line is recorded as a ``kind=exception`` record on the ``_platform``
  chain (reason, line number, size; never the raw content) and ingestion goes on.
- Rename (``.ingested``) happens only with ``final=True``, after every line is on the chain
  and only if the file did not grow since it was read (up to 3 rounds, then
  ``ToolError("CONFLICT")``). Nothing is ever deleted or overwritten. Any failure propagates
  and leaves the file in place; the next call completes the work.
- With no spool file nothing is created. ``tenant`` comes only from the context.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aios.common import clock
from aios.common.context import get_context
from aios.common.errors import ToolError
from aios.common.filelock import FileLock
from aios.common.ids import canonical_json
from aios.evidence import chain

__all__ = ["IngestResult", "ingest"]

_RUN_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_FIELDS = frozenset({"ts", "tenant_id", "case_id", "run_id", "actor", "kind", "summary", "data"})
_KINDS = frozenset({"tool_call", "tool_intent", "guard_denial"})
_PLATFORM_CASE = "_platform"
_PLATFORM_ACTOR = {"type": "service", "id": "evidence-spool", "session_id": None}
_MAX_ROUNDS = 3
_RENAME_RETRY_SECONDS = 2.0


@dataclass(frozen=True, slots=True)
class IngestResult:
    run_id: str
    lines: int = 0
    appended: int = 0
    duplicates: int = 0
    malformed: int = 0
    pending_partial: bool = False
    renamed_to: Path | None = None


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def _timestamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _classify(raw: bytes, run_id: str, tenant: str) -> tuple[dict[str, Any] | None, str | None]:
    """Return (parsed spool line, None) or (None, reason code)."""
    if raw == b"":
        return None, "empty"
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None, "invalid_utf8"
    try:
        parsed = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return None, "invalid_json"
    if not isinstance(parsed, dict):
        return None, "not_object"
    if set(parsed) != _FIELDS:
        return None, "wrong_fields"
    if not isinstance(parsed["kind"], str) or parsed["kind"] not in _KINDS:
        return None, "bad_kind"
    if parsed["tenant_id"] != tenant:
        return None, "tenant_mismatch"
    if parsed["run_id"] != run_id:
        return None, "run_mismatch"
    case_id = parsed["case_id"]
    if not isinstance(case_id, str) or _RUN_RE.fullmatch(case_id) is None:
        return None, "bad_case_id"
    ts = parsed["ts"]
    try:
        moment = datetime.fromisoformat(ts) if isinstance(ts, str) else None
        if moment is None or moment.tzinfo is None or moment.utcoffset() is None:
            return None, "bad_ts"
        parsed["ts"] = _timestamp(moment.astimezone(UTC))
    except (ValueError, OverflowError):
        return None, "bad_ts"
    return parsed, None


def _schema_problem(parsed: dict[str, Any], ingested_at: str, ref: dict[str, Any]) -> bool:
    """True if the line would not make a valid record (schema, reserved keys, encoding)."""
    data = parsed["data"]
    if not isinstance(data, dict) or any(k in data for k in ("_masked", "_blob")):
        return True
    draft = {
        "record_id": "0" * 26,
        "ts": parsed["ts"],
        "tenant_id": parsed["tenant_id"],
        "case_id": parsed["case_id"],
        "step_id": None,
        "run_id": parsed["run_id"],
        "actor": parsed["actor"],
        "kind": parsed["kind"],
        "action_id": None,
        "summary": parsed["summary"],
        "data": {**data, "ingested_at": ingested_at},
        "refs": [ref],
        "prev_hash": "0" * 64,
        "hash": "0" * 64,
    }
    try:
        if chain._schema_error(draft) is not None:
            return True
        canonical_json(draft).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        return True
    return False


def _file_size(path: Path) -> int:
    return path.stat().st_size


def _rename(source: Path, target: Path) -> None:
    deadline = time.monotonic() + _RENAME_RETRY_SECONDS
    while True:
        try:
            os.rename(source, target)
        except PermissionError as exc:
            if sys.platform != "win32":
                raise
            if time.monotonic() >= deadline:
                raise ToolError("TIMEOUT", f"could not rename {source} (in use): {exc}") from exc
            time.sleep(0.05)
        else:
            return


def _free_target(path: Path) -> Path:
    target = path.with_name(path.name + ".ingested")
    k = 2
    while target.exists():
        target = path.with_name(f"{path.name}.{k}.ingested")
        k += 1
    return target


def _round(path: Path, run_id: str, final: bool, ingested_at: str) -> tuple[dict[str, Any], int]:
    """Read the file once and append what is missing; return (counts, bytes read)."""
    content = path.read_bytes()
    tenant = get_context().tenant
    parts = content.split(b"\n")
    tail = parts.pop()
    lines: list[tuple[bytes, bool]] = [(part, True) for part in parts]
    pending = False
    if tail:
        if final:
            lines.append((tail, False))
        else:
            pending = True
    groups: dict[str, list[dict[str, Any]]] = {}
    malformed_items: list[dict[str, Any]] = []
    valid = 0
    for number, (raw, terminated) in enumerate(lines, start=1):
        if raw.endswith(b"\r") and terminated:
            raw = raw[:-1]
        ref = {
            "type": "file",
            "id": f"spool/{path.name}#L{number}",
            "sha256": hashlib.sha256(raw).hexdigest(),
        }
        parsed, reason = _classify(raw, run_id, tenant) if terminated else (None, "truncated")
        if parsed is not None and _schema_problem(parsed, ingested_at, ref):
            parsed, reason = None, "schema_invalid"
        if parsed is None:
            malformed_items.append(
                {
                    "kind": "exception",
                    "actor": dict(_PLATFORM_ACTOR),
                    "summary": f"malformed spool line {run_id}:{number}: {reason}",
                    "data": {
                        "reason": reason,
                        "run_id": run_id,
                        "line": number,
                        "raw_size": len(raw),
                        "ingested_at": ingested_at,
                    },
                    "ts": ingested_at,
                    "run_id": run_id,
                    "refs": [ref],
                }
            )
            continue
        valid += 1
        groups.setdefault(parsed["case_id"], []).append(
            {
                "kind": parsed["kind"],
                "actor": parsed["actor"],
                "summary": parsed["summary"],
                "data": {**parsed["data"], "ingested_at": ingested_at},
                "ts": parsed["ts"],
                "run_id": run_id,
                "refs": [ref],
            }
        )
    appended = 0
    for case_id, items in groups.items():
        appended += sum(chain._append_once_batch(case_id, items))
    if malformed_items:
        chain._append_once_batch(_PLATFORM_CASE, malformed_items)
    counts = {
        "lines": len(lines),
        "valid": valid,
        "appended": appended,
        "malformed": len(malformed_items),
        "pending": pending,
    }
    return counts, len(content)


def ingest(run_id: str, *, final: bool = False) -> IngestResult:
    """Ingest the spool of ``run_id`` into the chains; rename the file only if ``final``."""
    if not isinstance(run_id, str) or _RUN_RE.fullmatch(run_id) is None:
        raise ValueError(f"invalid run_id {run_id!r}; allowed format: {_RUN_RE.pattern}")
    path = get_context().data_dir / "spool" / f"{run_id}.jsonl"
    empty = IngestResult(run_id=run_id)
    if not path.is_file():
        return empty
    with FileLock(path, timeout=chain.LOCK_TIMEOUT_SECONDS):
        if not path.is_file():  # another process renamed it while we waited
            return empty
        ingested_at = _timestamp(clock.now())
        appended_before = 0
        for _ in range(_MAX_ROUNDS):
            counts, size_read = _round(path, run_id, final, ingested_at)
            if not final or _file_size(path) == size_read:
                break
            appended_before += counts["appended"]
        else:
            raise ToolError(
                "CONFLICT",
                f"{path} kept growing during {_MAX_ROUNDS} ingest rounds; "
                "it was not renamed, retry the final ingest",
            )
        renamed_to: Path | None = None
        if final:
            renamed_to = _free_target(path)
            _rename(path, renamed_to)
        total_appended = appended_before + counts["appended"]
        return IngestResult(
            run_id=run_id,
            lines=counts["lines"],
            appended=total_appended,
            duplicates=counts["valid"] - total_appended,
            malformed=counts["malformed"],
            pending_partial=counts["pending"],
            renamed_to=renamed_to,
        )
