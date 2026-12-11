"""aios.evidence.chain: append, verify, concurrency (XAIOS-29)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from aios.common import ids
from aios.evidence.chain import ChainResult, append, verify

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
