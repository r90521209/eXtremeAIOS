"""aios.evidence.chain: append, verify, concurrency (XAIOS-29)."""

from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest
from aios.common import ids
from aios.common.filelock import FileLock, LockTimeout
from aios.evidence import chain
from aios.evidence.chain import ChainResult, append, verify
from aios.evidence.spool import ingest

ACTOR = {"type": "agent", "id": "a1"}


def _path(env: Path, case: str = "C-1") -> Path:
    return env / "evidence" / f"{case}.jsonl"


def _lines(env: Path, case: str = "C-1") -> list[bytes]:
    return _path(env, case).read_bytes().split(b"\n")[:-1]


def _make_chain(n: int = 5, case: str = "C-1") -> None:
    for i in range(n):
        append(case, "decision", ACTOR, f"s{i}", data={"i": i, "t": "中文"})


# --- scenario: verify first break ---------------------------------------------------------


def test_verify_valid_and_missing(evidence_env):
    assert verify("C-1") == ChainResult(ok=True, records=0, first_break_at=None, break_line=None, reason=None)
    _make_chain(5)
    result = verify("C-1")
    assert result == ChainResult(True, 5, None, None, None)
    with pytest.raises(AttributeError):
        result.ok = False  # type: ignore[misc]  # frozen


def _spool(env: Path, run_id: str, count: int, big: int | None = None) -> None:
    lines = [
        {"ts": "2026-01-01T00:00:00+00:00", "tenant_id": "t-test", "case_id": "C-1", "run_id": run_id,
         "actor": ACTOR, "kind": "tool_call", "summary": f"{run_id}:{i}",
         "data": {"i": i, "text": "x" * (10_000 if i == big else 1)}}
        for i in range(count)
    ]
    path = env / "spool" / f"{run_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes("".join(json.dumps(line) + "\n" for line in lines).encode())


def test_xaios362_a_batch_is_forced_to_disk_once_and_does_not_block_a_reader(evidence_env, monkeypatch):
    append("C-1", "decision", ACTOR, "first")  # the chain file exists: no directory sync below
    _spool(evidence_env, "run-1", 300)
    monkeypatch.setattr(chain, "LOCK_TIMEOUT_SECONDS", 2)
    synced: list[int] = []  # lines on the chain at each fsync of the chain file (not of blobs)
    syncing = threading.Event()
    real_fsync = os.fsync

    def slow_fsync(fd: int) -> None:
        if os.path.samestat(os.fstat(fd), _path(evidence_env).stat()):
            with pytest.raises(LockTimeout), FileLock(_path(evidence_env), timeout=0):
                pass  # the case lock is held while forcing to disk
            synced.append(len(_lines(evidence_env)))
            syncing.set()
        time.sleep(0.05)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", slow_fsync)

    def read_during_the_batch() -> list[dict]:
        assert syncing.wait(30)
        return chain.read("C-1")

    with ThreadPoolExecutor(1) as pool:
        reader = pool.submit(read_during_the_batch)
        assert ingest("run-1").appended == 300
        assert len(reader.result()) == 301  # within LOCK_TIMEOUT_SECONDS
        assert synced == [301]  # once, with the last line written, before ingest returned

    again = ingest("run-1")
    assert (again.appended, again.duplicates) == (0, 300)
    assert synced == [301, 301]  # a killed run may have left these lines in the OS cache only

    _spool(evidence_env, "run-2", 5, big=2)  # the third record needs a blob, and writing it fails
    with monkeypatch.context() as broken:
        broken.setattr(chain, "_write_blob", Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError, match="disk full"):
            ingest("run-2")
    assert synced == [301, 301, 303]
    assert verify("C-1") == ChainResult(True, 303, None, None, None)
    assert ingest("run-2").appended == 3
    assert synced == [301, 301, 303, 306]
    assert verify("C-1") == ChainResult(True, 306, None, None, None)
    assert [r["summary"] for r in chain.read("C-1")] == [
        "first", *(f"run-1:{i}" for i in range(300)), *(f"run-2:{i}" for i in range(5))]


def _break(env, mutate, line, reason):
    _make_chain(5)
    new = mutate(_lines(env))
    _path(env).write_bytes(new if isinstance(new, bytes) else b"\n".join(new) + b"\n")
    result = verify("C-1")
    assert (result.ok, result.break_line, result.reason) == (False, line, reason)
    assert result.records == line - 1
    return result


def test_hash_field_changed(evidence_env):
    def mutate(lines):
        rec = json.loads(lines[2])
        rec["hash"] = ("1" if rec["hash"][0] != "1" else "2") + rec["hash"][1:]
        lines[2] = ids.canonical_json(rec).encode()
        return lines

    result = _break(evidence_env, mutate, 3, "hash_mismatch")
    assert result.first_break_at == json.loads(_lines(evidence_env)[2])["record_id"]
