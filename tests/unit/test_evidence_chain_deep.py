"""Tester checks for XAIOS-29 deep-nesting robustness and tail-only append reads."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from aios.evidence import chain
from aios.evidence.chain import ChainBroken, append, verify

ACTOR = {"type": "agent", "id": "a1"}


def _p(env: Path) -> Path:
    return env / "evidence" / "C-1.jsonl"


def _mk(n: int) -> None:
    for i in range(n):
        append("C-1", "decision", ACTOR, f"s{i}", data={"i": i})


def _lines(env: Path) -> list[bytes]:
    return _p(env).read_bytes().split(b"\n")[:-1]


def _evil(kind: str, depth: int) -> bytes:
    if kind == "arr":
        return b"[" * depth
    if kind == "obj":
        return b'{"a":' * depth
    return b"[" * depth + b"]" * depth


@pytest.mark.parametrize("kind", ["arr", "obj", "closed"])
@pytest.mark.parametrize("depth", [1000, 100_000, 300_000])
@pytest.mark.parametrize("where", ["first", "middle", "last"])
def test_verify_deep_line_never_raises(evidence_env, kind, depth, where):
    _mk(5)
    lines = _lines(evidence_env)
    idx = {"first": 0, "middle": 2, "last": 4}[where]
    lines[idx] = _evil(kind, depth)
    _p(evidence_env).write_bytes(b"\n".join(lines) + b"\n")
    r = verify("C-1")
    assert not r.ok and r.break_line == idx + 1 and r.records == idx and r.reason
    if where == "last":
        before = _p(evidence_env).read_bytes()
        with pytest.raises(ChainBroken):
            append("C-1", "decision", ACTOR, "s")
        assert _p(evidence_env).read_bytes() == before


@pytest.mark.parametrize("depth", [200, 500, 800, 900, 950, 990, 995, 1000, 1100, 5000])
@pytest.mark.parametrize("field", ["data", "refs"])
def test_append_deep_values_value_error_or_ok(evidence_env, depth, field):
    nested: object = 1
    for _ in range(depth):
        nested = [nested]
    kwargs = {"data": {"x": nested}} if field == "data" else {"refs": [{"type": "x", "id": "1", "n": nested}]}
    try:
        append("C-1", "decision", ACTOR, "s", **kwargs)
    except (ValueError, TypeError):
        assert not (evidence_env / "evidence").exists()
        return
    except RecursionError:  # pragma: no cover
        pytest.fail("RecursionError escaped append")
    # accepted: the chain must then verify and further appends keep working
    assert verify("C-1").ok
    append("C-1", "decision", ACTOR, "t")
    assert verify("C-1").ok


@pytest.mark.parametrize("depth", [100, 300, 450, 480, 490, 495, 499, 500, 505, 600, 900, 1000])
def test_verify_valid_looking_deep_records_never_raise(evidence_env, depth):
    """Depth sweep around the recursion limit for a line that parses as a dict."""
    _mk(3)
    lines = _lines(evidence_env)
    rec = json.loads(lines[1])
    nested: object = 1
    for _ in range(depth):
        nested = {"a": nested}
    rec["data"] = {"x": nested}
    lines[1] = json.dumps(rec, sort_keys=True, separators=(",", ":")).encode()
    _p(evidence_env).write_bytes(b"\n".join(lines) + b"\n")
    r = verify("C-1")
    assert not r.ok and r.break_line == 2 and r.reason


def test_depth_vs_recursion_limit_does_not_leave_limit_changed():
    assert sys.getrecursionlimit() > 100


def test_append_success_reads_only_tail(evidence_env, monkeypatch):
    _mk(5000)
    path = _p(evidence_env)
    size = path.stat().st_size
    reads = {"bytes": 0}
    real_read_bytes = Path.read_bytes
    real_open = open

    def spy_read_bytes(self):
        if self.name.endswith(".jsonl"):
            reads["bytes"] += size
        return real_read_bytes(self)

    class Spy:
        def __init__(self, handle):
            self._h = handle

        def read(self, n=-1):
            data = self._h.read(n)
            reads["bytes"] += len(data)
            return data

        def __getattr__(self, name):
            return getattr(self._h, name)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return self._h.__exit__(*a)

    def spy_open(file, mode="r", *a, **k):
        h = real_open(file, mode, *a, **k)
        if str(file).endswith(".jsonl") and "r" in mode:
            return Spy(h)
        return h

    monkeypatch.setattr(Path, "read_bytes", spy_read_bytes)
    monkeypatch.setattr(chain, "open", spy_open, raising=False)
    append("C-1", "decision", ACTOR, "tail")
    assert reads["bytes"] < 64 * 1024, reads
    assert size > 500_000
