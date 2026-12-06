"""Append-only, hash-chained evidence files (docs/specs/evidence-service.md section 1).

One file per case: ``<data_dir>/evidence/<case_id>.jsonl`` (``data_dir`` is the tenant
directory from :func:`aios.common.context.get_context`, so ``AIOS_DATA_DIR`` applies). Every
line is one record: the canonical JSON (:func:`aios.common.ids.canonical_json`) of the whole
record including its ``hash``, UTF-8, then exactly ``b"\\n"`` (never CRLF). ``hash`` is the
SHA-256 (64 lowercase hex characters) of the canonical JSON of the record without ``hash``;
``prev_hash`` is the previous line's ``hash`` (64 zeros for the first line).

Public API (nothing else is public; there is no function that edits, deletes, truncates or
repairs evidence, principle 3):

- ``append(case_id, kind, actor, summary, data=None, step_id=None, action_id=None, refs=None)
  -> record_id``. There is no tenant, data directory or run id parameter (principle 7).
  Order: mkdir ``evidence/``, take ``FileLock`` (timeout ``LOCK_TIMEOUT_SECONDS``), read only
  the file tail for the last line, build the record, one write, flush, ``fsync``, release.
  ``LockTimeout`` (code TIMEOUT, retryable) propagates unchanged and nothing is written. If
  the last line has no trailing newline, cannot be parsed or has no ``hash``, ``ChainBroken``
  is raised and nothing is written, truncated or repaired. Invalid input (bad ``case_id``,
  schema violation, NaN/Infinity, non-serialisable data) raises ``ValueError`` or
  ``TypeError`` before anything is written. Every call writes a new record; no deduplication.
- ``verify(case_id) -> ChainResult``. Reads all bytes under the lock, checks outside it,
  writes no evidence. Per line, in order: trailing newline, UTF-8 and JSON, canonical form,
  schema, hash, prev_hash, case_id and tenant_id. Reports the first failure.
- ``ChainResult``: frozen dataclass ``ok, records, first_break_at, break_line, reason``.
- ``ChainBroken``: ``ToolError`` with code ``CHAIN_BROKEN``.
- ``LOCK_TIMEOUT_SECONDS``: technical lock timeout, not a business threshold (principle 9).

Known limitation (XAIOS-38, decision option A): deleting the LAST record or the last few
records leaves a valid chain, so ``verify`` cannot detect it; the chain tail has no anchor
outside the file. Mitigation today is file permissions and guard G4 only. A tail anchor is a
later item; ``verify`` deliberately has no ``expected_head`` parameter.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator

from aios.common import clock
from aios.common.context import REPO_ROOT, get_context
from aios.common.errors import ToolError
from aios.common.filelock import FileLock
from aios.common.ids import canonical_json, new_ulid

__all__ = ["LOCK_TIMEOUT_SECONDS", "ChainBroken", "ChainResult", "append", "verify"]

LOCK_TIMEOUT_SECONDS = 10

_ZERO_HASH = "0" * 64
_CASE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_SCHEMA_PATH = REPO_ROOT / "config" / "schemas" / "evidence-record.schema.yaml"
_TAIL_CHUNK = 8192


class ChainBroken(ToolError):
    """The chain file is damaged; nothing was written (evidence is never repaired)."""

    def __init__(self, message: str) -> None:
        super().__init__("CHAIN_BROKEN", message)


@dataclass(frozen=True, slots=True)
class ChainResult:
    ok: bool
    records: int
    first_break_at: str | None = None
    break_line: int | None = None
    reason: str | None = None


@functools.cache
def _validator() -> Draft202012Validator:
    schema = yaml.safe_load(_SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _schema_error(record: dict[str, Any]) -> str | None:
    errors = sorted(_validator().iter_errors(record), key=lambda e: list(map(str, e.path)))
    if not errors:
        return None
    first = errors[0]
    where = "/".join(str(p) for p in first.path) or "(record)"
    return f"{where}: {first.message}"


def _check_case_id(case_id: Any) -> str:
    if not isinstance(case_id, str) or _CASE_RE.fullmatch(case_id) is None:
        raise ValueError(f"invalid case_id {case_id!r}; allowed format: {_CASE_RE.pattern}")
    return case_id


def _hash_of(record_without_hash: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(record_without_hash).encode("utf-8")).hexdigest()


def _chain_path(case_id: str) -> Path:
    return get_context().data_dir / "evidence" / f"{case_id}.jsonl"


def _fsync_dir(directory: Path) -> None:
    if sys.platform == "win32":
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _line_count(path: Path) -> int:
    return path.read_bytes().count(b"\n")


def _last_line(path: Path) -> bytes | None:
    """Return the last line (without its newline) reading only the tail; None if empty."""
    with open(path, "rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        if size == 0:
            return None
        handle.seek(size - 1)
        if handle.read(1) != b"\n":
            raise ChainBroken(
                f"{path}: line {_line_count(path) + 1} has no trailing newline; "
                "the chain is not modified or repaired"
            )
        buf = b""
        pos = size
        while True:
            start = max(0, pos - _TAIL_CHUNK)
            handle.seek(start)
            buf = handle.read(pos - start) + buf
            pos = start
            idx = buf.rfind(b"\n", 0, len(buf) - 1)
            if idx != -1:
                return buf[idx + 1 : -1]
            if pos == 0:
                return buf[:-1]


def _tail_hash(path: Path) -> str:
    line = _last_line(path)
    if line is None:
        return _ZERO_HASH
    try:
        record = json.loads(line.decode("utf-8"))
    except (ValueError, RecursionError) as exc:  # ValueError includes UnicodeDecodeError
        raise ChainBroken(f"{path}: line {_line_count(path)} cannot be parsed ({exc})") from exc
    value = record.get("hash") if isinstance(record, dict) else None
    if not isinstance(value, str) or _HASH_RE.fullmatch(value) is None:
        raise ChainBroken(f"{path}: line {_line_count(path)} has no valid hash")
    return value


def _timestamp(moment: Any) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def append(
    case_id: str,
    kind: str,
    actor: dict[str, Any],
    summary: str,
    data: dict[str, Any] | None = None,
    step_id: str | None = None,
    action_id: str | None = None,
    refs: list[dict[str, Any]] | None = None,
) -> str:
    """Append one record to the case's chain and return its ``record_id``."""
    _check_case_id(case_id)
    ctx = get_context()
    record: dict[str, Any] = {
        "record_id": new_ulid(),
        "ts": _timestamp(clock.now()),
        "tenant_id": ctx.tenant,
        "case_id": case_id,
        "step_id": step_id,
        "run_id": ctx.run_id,
        "actor": actor,
        "kind": kind,
        "action_id": action_id,
        "summary": summary,
        "data": {} if data is None else data,
        "refs": [] if refs is None else refs,
        "prev_hash": _ZERO_HASH,
    }
    # Validate and hash a draft before touching the disk, so bad input never creates files.
    try:
        problem = _schema_error({**record, "hash": _ZERO_HASH})
        if problem is not None:
            raise ValueError(f"evidence record does not match the schema: {problem}")
        _hash_of(record)
    except RecursionError as exc:
        raise ValueError("evidence record is nested too deeply to be serialised") from exc

    path = _chain_path(case_id)
    directory = path.parent
    directory.mkdir(parents=True, exist_ok=True)
    with FileLock(path, timeout=LOCK_TIMEOUT_SECONDS):
        existed = path.exists()
        record["prev_hash"] = _tail_hash(path) if existed else _ZERO_HASH
        record["record_id"] = new_ulid()
        record["ts"] = _timestamp(clock.now())
        record["hash"] = _hash_of({k: v for k, v in record.items() if k != "hash"})
        line = canonical_json(record).encode("utf-8") + b"\n"
        with open(path, "ab") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        if not existed:
            _fsync_dir(directory)
    return str(record["record_id"])


def _record_id_of(raw: bytes, number: int) -> str:
    try:
        value = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return f"line:{number}"
    if isinstance(value, dict) and isinstance(value.get("record_id"), str):
        return value["record_id"]
    return f"line:{number}"


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite number {name}")


def _check_line(
    raw: bytes, terminated: bool, expected_prev: str, case_id: str, tenant: str
) -> tuple[str | None, str | None]:
    """Return (reason, hash) for one line; reason is None when the line is valid."""
    if not terminated:
        return "truncated", None
    try:
        record = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        return "unparseable", None
    if not isinstance(record, dict):
        return "unparseable", None
    try:
        canonical = canonical_json(record).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return "non_canonical", None
    if canonical != raw:
        return "non_canonical", None
    if _schema_error(record) is not None:
        return "schema_invalid", None
    claimed = record["hash"]
    if _hash_of({k: v for k, v in record.items() if k != "hash"}) != claimed:
        return "hash_mismatch", None
    if record["prev_hash"] != expected_prev:
        return "prev_hash_mismatch", None
    if record["case_id"] != case_id or record["tenant_id"] != tenant:
        return "wrong_case", None
    return None, claimed


def verify(case_id: str) -> ChainResult:
    """Check the whole chain of ``case_id``; report the first break, if any."""
    _check_case_id(case_id)
    path = _chain_path(case_id)
    if not path.exists():
        return ChainResult(ok=True, records=0)
    with FileLock(path, timeout=LOCK_TIMEOUT_SECONDS):
        content = path.read_bytes()
    tenant = get_context().tenant
    parts = content.split(b"\n")
    tail = parts.pop()  # bytes after the last newline; b"" when the file ends properly
    lines = [(part, True) for part in parts]
    if tail:
        lines.append((tail, False))
    previous = _ZERO_HASH
    for number, (raw, terminated) in enumerate(lines, start=1):
        reason, claimed = _check_line(raw, terminated, previous, case_id, tenant)
        if reason is not None:
            return ChainResult(
                ok=False,
                records=number - 1,
                first_break_at=_record_id_of(raw, number),
                break_line=number,
                reason=reason,
            )
        previous = claimed or previous
    return ChainResult(ok=True, records=len(lines))
