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
  ``TypeError`` before anything is written. A batch (the spool and work-item appends,
  XAIOS-362) is written under one lock, line by line, each line flushed to the OS, and forced
  to disk by one ``fsync`` before the lock is released and the call returns; if it fails half
  way, the lines already written stay on the chain and are forced to disk. A rerun that finds
  every record already there forces the file to disk too. A top-level ``data`` key named ``_masked`` or
  ``_blob`` is reserved for the platform (masking paths, blob reference) and raises
  ``ValueError`` before anything is written; nested keys of that name are ordinary data.
  Every call writes a new record; no deduplication.
- ``verify(case_id) -> ChainResult``. Reads all bytes under the lock, checks outside it,
  writes no evidence. Per line, in order: trailing newline, UTF-8 and JSON, canonical form,
  schema, hash, prev_hash, case_id and tenant_id. Reports the first failure.
- ``check_content(content, case_id, tenant, check_blob) -> ChainResult``. That check on the
  bytes of one chain file, which the caller has read; ``verify`` and the read-only console use
  it (XAIOS-349). It opens no file and takes no lock: ``check_blob(data)`` returns the reason a
  record's blob reference is bad, or None. Both callers pass ``blob_problem(data)``, which only
  reads the referenced blob file.
- ``read(case_id, kinds=None, step_id=None, limit=None) -> list[dict]``. Records in file order
  (oldest first); ``kinds`` (any of) and ``step_id`` (exact) are ANDed; ``limit=N`` keeps the
  latest N, still oldest first. ``limit <= 0`` or a kind not in the schema raises
  ``ValueError``; a missing file gives ``[]``; an unparsable line raises ``ChainBroken``. Blobs
  are not expanded and the chain is not verified. Bytes are read under the lock, parsed outside.
- ``full_data(record) -> dict``. The ``data`` of a record from ``read``, with a blob read back
  (XAIOS-297): its hash and size are checked and ``_masked`` is kept. A blob that is missing,
  unreadable, mismatching or not a JSON object raises ``ChainBroken``; it is never read as empty
  data. Every reader of ``data`` fields that an agent or a document can make long must use it.
- ``ChainResult``: frozen dataclass ``ok, records, first_break_at, break_line, reason``.
- ``ChainBroken``: ``ToolError`` with code ``CHAIN_BROKEN``.
- Masking (XAIOS-37): before canonicalisation and hashing, every dict key (recursing into
  dicts and lists) whose lowercase words (split on non-alphanumerics and camelCase) include
  ``token``, ``password``, ``secret`` or ``authorization``, or whose lowercased alphanumerics
  end with one of them, has its value replaced by ``"[MASKED]"``. ``data["_masked"]`` lists
  the sorted paths (``headers.Authorization``, ``items[0].client_secret``) and the paths (never
  values) are logged with ``logging.warning``. The caller's data is never mutated.
- Blobs (XAIOS-37): if the canonical JSON of the masked data (without ``_masked``) is longer
  than ``BLOB_THRESHOLD_BYTES`` bytes, it is stored content-addressed at
  ``<data_dir>/evidence/blobs/<sha256>`` (temp file, fsync, ``os.replace``) before the chain
  line is written, and ``data`` becomes ``{"_blob": {"sha256", "size"}}`` (plus ``_masked``).
  ``verify`` reports ``blob_mismatch`` / ``blob_missing`` for the referencing line.
- ``LOCK_TIMEOUT_SECONDS``: technical lock timeout, not a business threshold (principle 9).

Known limitation (XAIOS-38, decision option A): deleting the LAST record or the last few
records leaves a valid chain, so ``verify`` cannot detect it; the chain tail has no anchor
outside the file. Mitigation today is file permissions and guard G4 only. A tail anchor is a
later item; ``verify`` deliberately has no ``expected_head`` parameter.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import logging
import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

import yaml
from jsonschema import Draft202012Validator

from aios.common import clock
from aios.common.context import REPO_ROOT, get_context
from aios.common.errors import ToolError
from aios.common.filelock import FileLock
from aios.common.ids import canonical_json, new_ulid

__all__ = [
    "LOCK_TIMEOUT_SECONDS",
    "ChainBroken",
    "ChainResult",
    "append",
    "blob_problem",
    "check_content",
    "full_data",
    "read",
    "verify",
]

LOCK_TIMEOUT_SECONDS = 10
BLOB_THRESHOLD_BYTES = 8192
MASK_VALUE = "[MASKED]"
# Platform safety rule from docs/specs/evidence-service.md section 1, not a business threshold.
_SECRET_WORDS = frozenset({"token", "password", "secret", "authorization"})
_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
_RESERVED_KEYS = frozenset({"_masked", "_blob"})
_log = logging.getLogger(__name__)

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


def _is_secret_key(key: str) -> bool:
    words = [w.lower() for w in _WORD_RE.findall(re.sub(r"[^A-Za-z0-9]+", " ", key))]
    if any(w in _SECRET_WORDS for w in words):
        return True
    squashed = "".join(ch for ch in key.lower() if ch.isascii() and ch.isalnum())
    return squashed.endswith(tuple(_SECRET_WORDS))


def _mask(value: Any, path: str, hits: list[str]) -> Any:
    """Return a masked copy of dicts and lists; other values are returned as they are."""
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for key, item in value.items():
            where = f"{path}.{key}" if path else str(key)
            if isinstance(key, str) and _is_secret_key(key):
                hits.append(where)
                out[key] = MASK_VALUE
            else:
                out[key] = _mask(item, where, hits)
        return out
    if isinstance(value, list):
        return [_mask(item, f"{path}[{i}]", hits) for i, item in enumerate(value)]
    return value


def _blobs_dir() -> Path:
    return get_context().data_dir / "evidence" / "blobs"


def _write_blob(content: bytes, digest: str) -> None:
    """Store ``content`` at blobs/<digest> atomically; dedupe; never overwrite."""
    directory = _blobs_dir()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / digest
    if target.exists():
        if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            raise ChainBroken(f"{target}: existing blob does not match its name; not overwritten")
        return
    tmp = directory / f".tmp-{new_ulid()}-{os.getpid()}"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o644)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink()
    _fsync_dir(directory)


def _timestamp(moment: Any) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _build_record(
    case_id: str,
    kind: str,
    actor: dict[str, Any],
    summary: str,
    data: dict[str, Any] | None,
    step_id: str | None,
    action_id: str | None,
    refs: list[dict[str, Any]] | None,
    *,
    ts: str | None = None,
    run_id: str | None = None,
) -> tuple[dict[str, Any], bytes | None, str]:
    """Validate, mask and draft a record (no disk access); return (record, blob body, digest)."""
    _check_case_id(case_id)
    if isinstance(data, dict):
        reserved = sorted(k for k in data if k in _RESERVED_KEYS)
        if reserved:
            raise ValueError(
                f"data keys {reserved} are reserved for the platform and cannot be supplied"
            )
    ctx = get_context()
    hits: list[str] = []
    try:
        masked = _mask({} if data is None else data, "", hits)
    except RecursionError as exc:
        raise ValueError("evidence record is nested too deeply to be serialised") from exc
    if hits:
        hits.sort()
        _log.warning("evidence data masked for case %s: %s", case_id, ", ".join(hits))
    record: dict[str, Any] = {
        "record_id": new_ulid(),
        "ts": _timestamp(clock.now()) if ts is None else ts,
        "tenant_id": ctx.tenant,
        "case_id": case_id,
        "step_id": step_id,
        "run_id": ctx.run_id if run_id is None else run_id,
        "actor": actor,
        "kind": kind,
        "action_id": action_id,
        "summary": summary,
        "data": masked,
        "refs": [] if refs is None else refs,
        "prev_hash": _ZERO_HASH,
    }
    blob_body: bytes | None = None
    digest = ""
    # Validate and hash a draft before touching the disk, so bad input never creates files.
    try:
        problem = _schema_error({**record, "hash": _ZERO_HASH})
        if problem is not None:
            raise ValueError(f"evidence record does not match the schema: {problem}")
        body = canonical_json(masked).encode("utf-8")
        if isinstance(masked, dict) and len(body) > BLOB_THRESHOLD_BYTES:
            blob_body = body
            digest = hashlib.sha256(body).hexdigest()
            blob_data: dict[str, Any] = {"_blob": {"sha256": digest, "size": len(body)}}
            if hits:
                blob_data["_masked"] = hits
            record["data"] = blob_data
        elif hits and isinstance(masked, dict):
            masked["_masked"] = hits
        _hash_of(record)
    except RecursionError as exc:
        raise ValueError("evidence record is nested too deeply to be serialised") from exc
    return record, blob_body, digest


@contextlib.contextmanager
def _chain_writer(path: Path, *, restamp: bool) -> Iterator[Callable[[dict[str, Any]], None]]:
    """Yield ``write(record)``, which links a record to the chain and appends its line.

    The caller holds the case lock. The tail is read and the file opened at the first record.
    Each line is flushed to the OS as it is written; the file is forced to disk once, when the
    block ends, also when it ends with an exception. An existing file is forced to disk also when
    nothing was written: a run that was killed half way may have left lines only in the OS cache,
    and the caller is about to report those records as being on the chain.
    """
    handle: BinaryIO | None = None
    prev_hash = _ZERO_HASH

    def write(record: dict[str, Any]) -> None:
        nonlocal handle, prev_hash
        if handle is None:
            existed = path.exists()
            if existed:
                prev_hash = _tail_hash(path)
            handle = open(path, "ab")  # noqa: SIM115 - closed when the block ends
            if not existed:
                _fsync_dir(path.parent)  # now, not at the end: a rerun cannot tell that it is missing
        record["prev_hash"] = prev_hash
        record["record_id"] = new_ulid()
        if restamp:
            record["ts"] = _timestamp(clock.now())
        record["hash"] = _hash_of({k: v for k, v in record.items() if k != "hash"})
        handle.write(canonical_json(record).encode("utf-8") + b"\n")
        handle.flush()
        prev_hash = record["hash"]

    try:
        yield write
    finally:
        if handle is None and path.exists():
            handle = open(path, "ab")  # noqa: SIM115 - closed just below
        if handle is not None:
            with handle:
                os.fsync(handle.fileno())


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
    record, blob_body, digest = _build_record(
        case_id, kind, actor, summary, data, step_id, action_id, refs
    )
    path = _chain_path(case_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    if blob_body is not None:
        _write_blob(blob_body, digest)
    with FileLock(path, timeout=LOCK_TIMEOUT_SECONDS), _chain_writer(path, restamp=True) as write:
        write(record)
    return str(record["record_id"])


def _spool_keys(path: Path) -> set[tuple[str, str]]:
    """Return the (id, sha256) of every ``spool/`` file ref already on the chain."""
    keys: set[tuple[str, str]] = set()
    if not path.exists():
        return keys
    for raw in path.read_bytes().split(b"\n"):
        if b'"spool/' not in raw:
            continue
        try:
            record = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            continue
        refs = record.get("refs") if isinstance(record, dict) else None
        for ref in refs if isinstance(refs, list) else []:
            if isinstance(ref, dict) and ref.get("type") == "file":
                ident, digest = ref.get("id"), ref.get("sha256")
                if isinstance(ident, str) and ident.startswith("spool/") and isinstance(digest, str):
                    keys.add((ident, digest))
    return keys


def _append_once_batch(case_id: str, items: list[dict[str, Any]]) -> list[bool]:
    """Append the items whose spool ref is not on the chain yet, in order, under one lock.

    Each item carries ``kind``, ``actor``, ``summary``, ``data``, ``ts`` (chain format),
    ``run_id`` and ``refs`` (its first ref is the dedup key). Everything is validated before
    the lock is taken. Returns, per item, whether it was appended (False = already there).
    """
    drafts = [
        _build_record(
            case_id,
            item["kind"],
            item["actor"],
            item["summary"],
            item["data"],
            None,
            None,
            item["refs"],
            ts=item["ts"],
            run_id=item["run_id"],
        )
        for item in items
    ]
    path = _chain_path(case_id)
    results: list[bool] = []
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(path, timeout=LOCK_TIMEOUT_SECONDS):
        seen = _spool_keys(path)
        with _chain_writer(path, restamp=False) as write:
            for item, (record, blob_body, digest) in zip(items, drafts, strict=True):
                key = (item["refs"][0]["id"], item["refs"][0]["sha256"])
                if key in seen:
                    results.append(False)
                    continue
                if blob_body is not None:
                    _write_blob(blob_body, digest)
                write(record)
                seen.add(key)
                results.append(True)
    return results


def _work_item_keys(path: Path) -> set[tuple[str, str]]:
    """Return (kind, canonical first ref) of every record whose first ref is a work item."""
    keys: set[tuple[str, str]] = set()
    if not path.exists():
        return keys
    for raw in path.read_bytes().split(b"\n"):
        if b'"work_item"' not in raw:
            continue
        try:
            record = json.loads(raw.decode("utf-8"))
            ref = record["refs"][0]
            if ref["type"] == "work_item":
                keys.add((record["kind"], canonical_json(ref)))
        except (ValueError, RecursionError, KeyError, IndexError, TypeError):
            continue
    return keys


def _append_missing(case_id: str, items: list[dict[str, Any]]) -> None:
    """Append, in order and under one lock, the work-item records that are not on the chain yet.

    Each item carries ``kind``, ``actor``, ``summary``, ``data``, ``step_id`` and ``refs``; the
    kind plus the first ref (type ``work_item``) is the dedup key. Everything is validated
    before the lock is taken. If a write fails, the records before it stay on the chain.
    """
    drafts = [
        _build_record(
            case_id,
            item["kind"],
            item["actor"],
            item["summary"],
            item["data"],
            item["step_id"],
            None,
            item["refs"],
        )
        for item in items
    ]
    path = _chain_path(case_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(path, timeout=LOCK_TIMEOUT_SECONDS):
        seen = _work_item_keys(path)
        with _chain_writer(path, restamp=True) as write:
            for record, blob_body, digest in drafts:
                if (record["kind"], canonical_json(record["refs"][0])) in seen:
                    continue
                if blob_body is not None:
                    _write_blob(blob_body, digest)
                write(record)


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
    raw: bytes,
    terminated: bool,
    expected_prev: str,
    case_id: str,
    tenant: str,
    check_blob: Callable[[Any], str | None],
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
    blob_reason = check_blob(record["data"])
    if blob_reason is not None:
        return blob_reason, None
    return None, claimed


def _is_blob_ref(data: Any) -> bool:
    return isinstance(data, dict) and "_blob" in data and not set(data) - _RESERVED_KEYS


def _load_blob(ref: Any) -> tuple[str | None, bytes]:
    """Read the blob of a ``_blob`` reference; return (problem, content), problem None if fine."""
    digest = ref.get("sha256") if isinstance(ref, dict) else None
    if not isinstance(digest, str) or _HASH_RE.fullmatch(digest) is None:
        return "blob_mismatch", b""
    try:
        content = (_blobs_dir() / digest).read_bytes()
    except FileNotFoundError:
        return "blob_missing", b""
    if hashlib.sha256(content).hexdigest() != digest or len(content) != ref.get("size"):
        return "blob_mismatch", b""
    return None, content


def blob_problem(data: Any) -> str | None:
    """Check the blob a record references (hash already proven authentic); None if fine.

    Reads the blob file of the context's tenant; takes no lock and writes nothing.
    """
    return _load_blob(data["_blob"])[0] if _is_blob_ref(data) else None


def full_data(record: Mapping[str, Any]) -> dict[str, Any]:
    """The record's ``data`` with a blob read back; a damaged blob is an error, never empty data."""
    data = record.get("data")
    if not isinstance(data, dict):
        return {}
    if not _is_blob_ref(data):
        return data
    where = f"record {record.get('record_id')}"
    try:
        problem, content = _load_blob(data["_blob"])
        if problem is not None:
            raise ChainBroken(f"{where}: {problem}")
        loaded = json.loads(content.decode("utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ChainBroken(f"{where}: the blob cannot be read ({type(exc).__name__})") from exc
    if not isinstance(loaded, dict):
        raise ChainBroken(f"{where}: the blob is not a JSON object")
    return {**loaded, "_masked": data["_masked"]} if "_masked" in data else loaded


def verify(case_id: str) -> ChainResult:
    """Check the whole chain of ``case_id``; report the first break, if any."""
    _check_case_id(case_id)
    path = _chain_path(case_id)
    if not path.exists():
        return ChainResult(ok=True, records=0)
    with FileLock(path, timeout=LOCK_TIMEOUT_SECONDS):
        content = path.read_bytes()
    return check_content(content, case_id, get_context().tenant, blob_problem)


def check_content(
    content: bytes, case_id: str, tenant: str, check_blob: Callable[[Any], str | None]
) -> ChainResult:
    """Check the bytes of one whole chain file; report the first break, if any. Opens no file."""
    parts = content.split(b"\n")
    tail = parts.pop()  # bytes after the last newline; b"" when the file ends properly
    lines = [(part, True) for part in parts]
    if tail:
        lines.append((tail, False))
    previous = _ZERO_HASH
    for number, (raw, terminated) in enumerate(lines, start=1):
        reason, claimed = _check_line(raw, terminated, previous, case_id, tenant, check_blob)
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


def read(
    case_id: str,
    kinds: list[str] | tuple[str, ...] | set[str] | None = None,
    step_id: str | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Return the case's records, oldest first, filtered; blobs are not expanded."""
    _check_case_id(case_id)
    wanted: set[str] | None = None
    if kinds is not None:
        if isinstance(kinds, str):
            raise ValueError("kinds must be a list of kinds, not a string")
        known = set(_validator().schema["properties"]["kind"]["enum"])
        wanted = set(kinds)
        unknown = sorted(str(k) for k in wanted - known)
        if unknown:
            raise ValueError(f"unknown evidence kind(s) {unknown}; allowed: {sorted(known)}")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0):
        raise ValueError(f"limit must be a positive integer, got {limit!r}")
    path = _chain_path(case_id)
    if not path.exists():
        return []
    with FileLock(path, timeout=LOCK_TIMEOUT_SECONDS):
        content = path.read_bytes()
    parts = content.split(b"\n")
    tail = parts.pop()
    if tail:
        raise ChainBroken(f"{path}: line {len(parts) + 1} has no trailing newline")
    result: list[dict[str, Any]] = []
    for number, raw in enumerate(parts, start=1):
        try:
            record = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError) as exc:
            raise ChainBroken(f"{path}: line {number} cannot be parsed ({exc})") from exc
        if not isinstance(record, dict):
            raise ChainBroken(f"{path}: line {number} is not a JSON object")
        if wanted is not None and record.get("kind") not in wanted:
            continue
        if step_id is not None and record.get("step_id") != step_id:
            continue
        result.append(record)
    return result if limit is None else result[-limit:]
