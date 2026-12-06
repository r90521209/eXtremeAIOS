"""Independent tester checks for XAIOS-29 (hashlib/json golden, tamper sweeps, concurrency)."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
from datetime import UTC, datetime
from pathlib import Path

import pytest
from aios.common import clock, filelock
from aios.evidence import chain
from aios.evidence.chain import ChainBroken, append, verify

CTX = multiprocessing.get_context("spawn")
ACTOR = {"type": "agent", "id": "a1"}


def _canon(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _p(env: Path, case: str = "C-1") -> Path:
    return env / "evidence" / f"{case}.jsonl"


def _mk(n: int, case: str = "C-1") -> None:
    for i in range(n):
        append(case, "decision", ACTOR, f"摘要{i}", data={"i": i, "z": "中文 é \U0001f600", "a": [1, 2.5, None]})


def test_independent_recompute_matches_chain_bytes(evidence_env):
    fc = clock.FixedClock(datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=UTC))
    with clock.use_clock(fc):
        _mk(4)
    data = _p(evidence_env).read_bytes()
    assert b"\r" not in data and data.endswith(b"\n")
    prev = "0" * 64
    for raw in data.split(b"\n")[:-1]:
        rec = json.loads(raw)
        assert len(rec) == 14
        body = {k: v for k, v in rec.items() if k != "hash"}
        h = hashlib.sha256(_canon(body)).hexdigest()
        assert rec["hash"] == h and rec["prev_hash"] == prev
        assert _canon(rec) == raw  # byte-identical; keys sorted, so key order is irrelevant
        prev = h
    assert "中文" in data.decode("utf-8")  # not \u-escaped
    assert rec["ts"] == "2026-01-02T03:04:05.000006Z"


def test_every_byte_of_every_line_first_break(evidence_env):
    _mk(5)
    orig = _p(evidence_env).read_bytes()
    lines = orig.split(b"\n")[:-1]
    off = 0
    for n, line in enumerate(lines, start=1):
        for pos in range(off, off + len(line) + 1):
            m = bytearray(orig)
            m[pos] = ord("~") if m[pos] != ord("~") else ord("}")
            _p(evidence_env).write_bytes(bytes(m))
            r = verify("C-1")
            assert not r.ok and r.break_line == n and r.records == n - 1 and r.reason, (n, pos)
        off += len(line) + 1
    start = sum(len(x) + 1 for x in lines[:3])
    for pos in range(start, start + len(lines[3]) + 1):
        for m in (orig[:pos] + orig[pos + 1 :], orig[:pos] + b" " + orig[pos:]):
            _p(evidence_env).write_bytes(m)
            r = verify("C-1")
            assert not r.ok and r.break_line == 4, pos


def test_duplicate_reorder_and_first_break_wins(evidence_env):
    _mk(5)
    lines = _p(evidence_env).read_bytes().split(b"\n")[:-1]
    _p(evidence_env).write_bytes(b"\n".join(lines[:3] + [lines[2]] + lines[3:]) + b"\n")
    r = verify("C-1")
    assert (r.ok, r.break_line, r.reason) == (False, 4, "prev_hash_mismatch")
    bad = [lines[0], lines[2], lines[1], lines[3].replace(b'"i":3', b'"i":9'), lines[4]]
    _p(evidence_env).write_bytes(b"\n".join(bad) + b"\n")
    assert verify("C-1").break_line == 2
    _p(evidence_env).write_bytes(b"\n".join(reversed(lines)) + b"\n")
    assert verify("C-1").break_line == 1


def test_blank_lines(evidence_env):
    _mk(3)
    lines = _p(evidence_env).read_bytes().split(b"\n")[:-1]
    _p(evidence_env).write_bytes(b"\n".join([lines[0], b"", *lines[1:]]) + b"\n")
    r = verify("C-1")
    assert not r.ok and r.break_line == 2
    _p(evidence_env).write_bytes(b"\n".join(lines) + b"\n\n")
    r = verify("C-1")
    assert not r.ok and r.break_line == 4 and r.records == 3


@pytest.mark.parametrize("tok", [b"NaN", b"Infinity", b"-Infinity"])
def test_nonfinite_in_data_field_detected(evidence_env, tok):
    _mk(3)
    lines = _p(evidence_env).read_bytes().split(b"\n")[:-1]
    assert b'"i":1' in lines[1]
    lines[1] = lines[1].replace(b'"i":1', b'"i":' + tok, 1)
    _p(evidence_env).write_bytes(b"\n".join(lines) + b"\n")
    r = verify("C-1")
    assert (r.ok, r.break_line, r.reason) == (False, 2, "unparseable")


def test_bom_and_crlf_whole_file(evidence_env):
    _mk(3)
    raw = _p(evidence_env).read_bytes()
    _p(evidence_env).write_bytes(raw.replace(b"\n", b"\r\n"))
    r = verify("C-1")
    assert not r.ok and r.break_line == 1
    _p(evidence_env).write_bytes(b"\xef\xbb\xbf" + raw)
    r = verify("C-1")
    assert not r.ok and r.break_line == 1


def test_bad_input_creates_no_files(evidence_env, tmp_path):
    for bad in ({"x": float("nan")}, {"x": float("inf")}, {"x": float("-inf")}, {"x": object()}):
        with pytest.raises((ValueError, TypeError)):
            append("C-1", "decision", ACTOR, "s", data=bad)
    with pytest.raises(ValueError):
        append("C-1", "nonsense", ACTOR, "s")
    assert not list(tmp_path.rglob("*.jsonl")) and not list(tmp_path.rglob("*.lock"))
    assert not (evidence_env / "evidence").exists()


def test_lock_held_by_other_leaves_file_unchanged(evidence_env, monkeypatch):
    _mk(2)
    before = _p(evidence_env).read_bytes()
    monkeypatch.setattr(chain, "LOCK_TIMEOUT_SECONDS", 0.05)
    with filelock.FileLock(_p(evidence_env), timeout=1), pytest.raises(filelock.LockTimeout):
        append("C-1", "decision", ACTOR, "s")
    assert _p(evidence_env).read_bytes() == before
    append("C-1", "decision", ACTOR, "after")
    assert verify("C-1").records == 3


def test_ts_and_record_id_taken_under_lock(evidence_env, monkeypatch):
    events = []
    real_acquire = filelock.FileLock.acquire
    real_now = clock.now

    def acq(self):
        real_acquire(self)
        events.append("locked")

    def now():
        events.append("now")
        return real_now()

    monkeypatch.setattr(filelock.FileLock, "acquire", acq)
    monkeypatch.setattr(chain.clock, "now", now)
    append("C-1", "decision", ACTOR, "s")
    assert events[-1] == "now" and "locked" in events and events.index("locked") < len(events) - 1


def test_fsync_before_lock_release(evidence_env, monkeypatch):
    events = []
    real_fsync = chain.os.fsync
    real_release = filelock.FileLock.release

    def fs(fd):
        events.append("fsync")
        real_fsync(fd)

    def rel(self):
        events.append("release")
        real_release(self)

    monkeypatch.setattr(chain.os, "fsync", fs)
    monkeypatch.setattr(filelock.FileLock, "release", rel)
    append("C-1", "decision", ACTOR, "s")
    assert events.index("fsync") < events.index("release")


def test_verify_takes_lock_and_writes_nothing(evidence_env, monkeypatch):
    _mk(2)
    names = {p.name for p in _p(evidence_env).parent.iterdir()}
    before = _p(evidence_env).read_bytes()
    monkeypatch.setattr(chain, "LOCK_TIMEOUT_SECONDS", 0.05)
    with filelock.FileLock(_p(evidence_env), timeout=1), pytest.raises(filelock.LockTimeout):
        verify("C-1")
    assert verify("C-1").ok
    assert names == {p.name for p in _p(evidence_env).parent.iterdir()}
    assert before == _p(evidence_env).read_bytes()


def test_long_last_line_and_lone_newline(evidence_env):
    append("C-1", "decision", ACTOR, "s", data={"big": "中" * 20000})
    append("C-1", "decision", ACTOR, "s2")
    assert verify("C-1").records == 2
    _p(evidence_env).write_bytes(b"\n")
    with pytest.raises(ChainBroken):
        append("C-1", "decision", ACTOR, "s")
    assert _p(evidence_env).read_bytes() == b"\n"


def test_append_checks_only_tail_verify_flags_middle(evidence_env):
    _mk(3)
    lines = _p(evidence_env).read_bytes().split(b"\n")[:-1]
    lines[1] = lines[1].replace(b'"i":1', b'"i":7', 1)
    _p(evidence_env).write_bytes(b"\n".join(lines) + b"\n")
    append("C-1", "decision", ACTOR, "s")
    assert verify("C-1").break_line == 2


def test_four_processes_300_each(evidence_env):
    from _evidence_workers_tester import append_many

    procs = [CTX.Process(target=append_many, args=(str(evidence_env.parent), w, 300, "C-1")) for w in range(4)]
    for p in procs:
        p.start()
    try:
        for p in procs:
            p.join(180)
        assert all(p.exitcode == 0 for p in procs)
    finally:
        for p in procs:
            if p.is_alive():
                p.kill()
    r = verify("C-1")
    assert (r.ok, r.records) == (True, 1200)
    recs = [json.loads(x) for x in _p(evidence_env).read_bytes().split(b"\n")[:-1]]
    assert len({x["record_id"] for x in recs}) == 1200
    for w in range(4):
        assert [x["data"]["i"] for x in recs if x["data"]["w"] == w] == list(range(300))


def test_process_killed_midwrite_flagged_and_append_refuses(evidence_env):
    from _evidence_workers_tester import append_then_die_midwrite

    p = CTX.Process(target=append_then_die_midwrite, args=(str(evidence_env.parent), "C-1"))
    p.start()
    p.join(60)
    assert not p.is_alive()
    r = verify("C-1")
    assert (r.ok, r.records, r.break_line, r.reason) == (False, 1, 2, "truncated")
    before = _p(evidence_env).read_bytes()
    with pytest.raises(ChainBroken):
        append("C-1", "decision", ACTOR, "s")
    assert _p(evidence_env).read_bytes() == before
