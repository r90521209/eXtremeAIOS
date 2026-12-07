"""aios.evidence.chain: append, verify, concurrency (XAIOS-29)."""

from __future__ import annotations

import hashlib
import inspect
import json
import multiprocessing
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from aios.common import clock, filelock, ids
from aios.common.errors import ERROR_CODES
from aios.evidence import chain
from aios.evidence.chain import ChainBroken, ChainResult, append, verify

CTX = multiprocessing.get_context("spawn")
ACTOR = {"type": "agent", "id": "a1"}
FIELDS = {
    "record_id", "ts", "tenant_id", "case_id", "step_id", "run_id", "actor", "kind",
    "action_id", "summary", "data", "refs", "prev_hash", "hash",
}  # fmt: skip

GOLDEN_ULID = "01KGOLDEN0000000000000000A"
GOLDEN_HASH = "0b1dfde8d05d59f616b5888ef9d6cf46fff2846d1abf4b684f58e81f3acce6f9"
GOLDEN = (
    b'{"action_id":null,"actor":{"id":"a1","type":"agent"},"case_id":"C-1","data":{"x":"\xe4\xb8\xad\xe6\x96\x87"},"hash":"0b1dfde8d05d59f616b5888ef9d6cf46fff2846d1abf4b684f58e81f3acce6f9","kind":"decision","prev_hash":"0000000000000000000000000000000000000000000000000000000000000000","record_id":"01KGOLDEN0000000000000000A","refs":[],"run_id":"run-1","step_id":null,"summary":"\xe6\x91\x98\xe8\xa6\x81","tenant_id":"t-test","ts":"2026-12-06T01:02:03.456789Z"}\n'
)


@pytest.fixture
def fixed_clock():
    fc = clock.FixedClock(datetime(2026, 12, 6, 1, 2, 3, 456789, tzinfo=UTC))
    with clock.use_clock(fc):
        yield fc


def _path(env: Path, case: str = "C-1") -> Path:
    return env / "evidence" / f"{case}.jsonl"


def _lines(env: Path, case: str = "C-1") -> list[bytes]:
    return _path(env, case).read_bytes().split(b"\n")[:-1]


def _make_chain(n: int = 5, case: str = "C-1") -> None:
    for i in range(n):
        append(case, "decision", ACTOR, f"s{i}", data={"i": i, "t": "中文"})


def _rehash(record: dict) -> bytes:
    """Recompute the hash and return the canonical line without its newline."""
    body = {k: v for k, v in record.items() if k != "hash"}
    record["hash"] = hashlib.sha256(ids.canonical_json(body).encode("utf-8")).hexdigest()
    return ids.canonical_json(record).encode("utf-8")


def _write(env: Path, lines: list[bytes], case: str = "C-1") -> None:
    _path(env, case).write_bytes(b"\n".join(lines) + b"\n")


# --- scenario: record fields and path -----------------------------------------------------


def test_record_fields_and_path(evidence_env):
    rid = append("C-1", "decision", ACTOR, "摘要", data={"x": "中文"})
    lines = _lines(evidence_env)
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert set(rec) == FIELDS
    assert rec["record_id"] == rid
    assert rec["step_id"] is None and rec["action_id"] is None and rec["refs"] == []
    assert rec["tenant_id"] == "t-test" and rec["run_id"] == "run-1" and rec["case_id"] == "C-1"
    assert rec["data"] == {"x": "中文"}
    assert rec["prev_hash"] == "0" * 64


def test_defaults_for_data(evidence_env):
    append("C-1", "decision", ACTOR, "s")
    assert json.loads(_lines(evidence_env)[0])["data"] == {}


def test_ts_format_and_ulid_from_clock(evidence_env, fixed_clock):
    rid = append("C-1", "decision", ACTOR, "s")
    rec = json.loads(_lines(evidence_env)[0])
    assert rec["ts"] == "2026-12-06T01:02:03.456789Z"
    assert ids.ulid_timestamp_ms(rid) == int(fixed_clock.now().timestamp() * 1000)


def test_ts_microseconds_zero_padded(evidence_env):
    with clock.use_clock(clock.FixedClock(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))):
        append("C-1", "decision", ACTOR, "s")
    assert json.loads(_lines(evidence_env)[0])["ts"] == "2026-01-02T03:04:05.000000Z"


@pytest.mark.parametrize("bad", ["../x", "", "a/b", "a\\b", ".x", "x" * 129, None])
def test_bad_case_id(evidence_env, bad):
    with pytest.raises(ValueError):
        append(bad, "decision", ACTOR, "s")
    with pytest.raises(ValueError):
        verify(bad)
    assert not (evidence_env / "evidence").exists()


def test_platform_case_id_allowed(evidence_env):
    append("_platform", "decision", ACTOR, "s")
    assert _path(evidence_env, "_platform").exists()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"kind": "nope"},
        {"actor": {"type": "robot", "id": "x"}},
        {"actor": {"type": "agent"}},
        {"summary": "x" * 501},
        {"summary": 5},
        {"data": []},
        {"refs": [{"type": "bad", "id": "1"}]},
    ],
)
def test_schema_violation_writes_nothing(evidence_env, kwargs):
    args = {"kind": "decision", "actor": ACTOR, "summary": "s", "data": None, "refs": None}
    args.update(kwargs)
    with pytest.raises(ValueError, match="schema"):
        append("C-1", args["kind"], args["actor"], args["summary"], args["data"], refs=args["refs"])
    assert not (evidence_env / "evidence").exists()


# --- scenario: canonicalisation and hash --------------------------------------------------


def test_hash_prev_hash_and_bytes(evidence_env):
    _make_chain(3)
    prev = "0" * 64
    for raw in _lines(evidence_env):
        rec = json.loads(raw)
        assert rec["prev_hash"] == prev
        body = {k: v for k, v in rec.items() if k != "hash"}
        expect = hashlib.sha256(ids.canonical_json(body).encode("utf-8")).hexdigest()
        assert rec["hash"] == expect
        assert raw == ids.canonical_json(rec).encode("utf-8")
        prev = rec["hash"]
    data = _path(evidence_env).read_bytes()
    assert b"\r" not in data
    assert data.endswith(b"\n")


def test_golden_bytes(evidence_env, fixed_clock, monkeypatch):
    monkeypatch.setattr(chain, "new_ulid", lambda: GOLDEN_ULID)
    append("C-1", "decision", ACTOR, "摘要", data={"x": "中文"})
    raw = _path(evidence_env).read_bytes()
    assert raw == GOLDEN
    assert json.loads(raw)["hash"] == GOLDEN_HASH


@pytest.mark.parametrize(
    "data", [{"n": float("nan")}, {"n": float("inf")}, {"s": {1, 2}}, {1: "x"}, {"t": (1,)}]
)
def test_unserialisable_data(evidence_env, data):
    with pytest.raises((ValueError, TypeError)):
        append("C-1", "decision", ACTOR, "s", data=data)
    assert not (evidence_env / "evidence").exists()


# --- scenario: append order, lock, tail ---------------------------------------------------


def test_creates_directory_and_fsyncs(evidence_env, monkeypatch):
    calls = []
    real = chain.os.fsync

    def spy(fd):
        calls.append(fd)
        real(fd)

    monkeypatch.setattr(chain.os, "fsync", spy)
    append("C-1", "decision", ACTOR, "s")
    assert len(calls) == (1 if sys.platform == "win32" else 2)  # file, plus directory on POSIX
    calls.clear()
    append("C-1", "decision", ACTOR, "s")
    assert len(calls) == 1


def test_lock_timeout_propagates(evidence_env, monkeypatch):
    _make_chain(1)
    before = _path(evidence_env).read_bytes()
    monkeypatch.setattr(chain, "LOCK_TIMEOUT_SECONDS", 0)
    with filelock.FileLock(_path(evidence_env), timeout=1), pytest.raises(filelock.LockTimeout) as err:
        append("C-1", "decision", ACTOR, "s")
    assert err.value.code == "TIMEOUT"
    assert err.value.retryable
    assert _path(evidence_env).read_bytes() == before


def test_lock_timeout_constant():
    assert chain.LOCK_TIMEOUT_SECONDS == 10


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b[:-1],  # no trailing newline
        lambda b: b + b"not json\n",
        lambda b: b + b'{"a":1}\n',  # no hash
        lambda b: b + b"\xff\xfe\n",
        lambda b: b + b"[1]\n",
    ],
)
def test_damaged_tail_refuses_append(evidence_env, mutate):
    _make_chain(2)
    _path(evidence_env).write_bytes(mutate(_path(evidence_env).read_bytes()))
    before = _path(evidence_env).read_bytes()
    with pytest.raises(ChainBroken) as err:
        append("C-1", "decision", ACTOR, "s")
    assert err.value.code == "CHAIN_BROKEN"
    assert str(_path(evidence_env)) in str(err.value)
    assert "line" in str(err.value)
    assert _path(evidence_env).read_bytes() == before


def test_long_last_line_tail_read(evidence_env):
    append("C-1", "decision", ACTOR, "s", data={"big": "x" * 30000})
    append("C-1", "decision", ACTOR, "s2")
    assert verify("C-1") == ChainResult(ok=True, records=2)


def test_empty_existing_file(evidence_env):
    _path(evidence_env).parent.mkdir(parents=True)
    _path(evidence_env).write_bytes(b"")
    append("C-1", "decision", ACTOR, "s")
    assert verify("C-1").ok


# --- scenario: verify first break ---------------------------------------------------------


def test_verify_valid_and_missing(evidence_env):
    assert verify("C-1") == ChainResult(ok=True, records=0, first_break_at=None, break_line=None, reason=None)
    _make_chain(5)
    result = verify("C-1")
    assert result == ChainResult(True, 5, None, None, None)
    with pytest.raises(AttributeError):
        result.ok = False  # type: ignore[misc]  # frozen


def test_every_byte_of_line_3_detected(evidence_env):
    _make_chain(5)
    original = _path(evidence_env).read_bytes()
    lines = original.split(b"\n")[:-1]
    start = len(lines[0]) + len(lines[1]) + 2
    end = start + len(lines[2]) + 1  # include the newline
    seen = set()
    for pos in range(start, end):
        mutated = bytearray(original)
        mutated[pos] = ord("X") if mutated[pos] != ord("X") else ord("Y")
        _path(evidence_env).write_bytes(bytes(mutated))
        result = verify("C-1")
        assert not result.ok, pos
        assert result.break_line == 3, pos
        assert result.reason, pos
        assert result.records == 2, pos
        seen.add(result.reason)
    assert {"hash_mismatch", "unparseable"} <= seen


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


def test_prev_hash_changed_and_rehashed(evidence_env):
    def mutate(lines):
        rec = json.loads(lines[2])
        rec["prev_hash"] = "f" * 64
        lines[2] = _rehash(rec)
        return lines

    _break(evidence_env, mutate, 3, "prev_hash_mismatch")


@pytest.mark.parametrize("idx", [0, 2])
def test_delete_line(evidence_env, idx):
    _break(evidence_env, lambda lines: lines[:idx] + lines[idx + 1 :], idx + 1, "prev_hash_mismatch")


@pytest.mark.parametrize(("a", "b", "line"), [(1, 3, 2), (3, 4, 4)])
def test_swap_lines(evidence_env, a, b, line):
    def mutate(lines):
        lines[a], lines[b] = lines[b], lines[a]
        return lines

    _break(evidence_env, mutate, line, "prev_hash_mismatch")


def test_missing_final_newline(evidence_env):
    _break(evidence_env, lambda lines: b"\n".join(lines), 5, "truncated")


def test_half_last_line(evidence_env):
    def mutate(lines):
        return b"\n".join(lines[:4]) + b"\n" + lines[4][: len(lines[4]) // 2]

    result = _break(evidence_env, mutate, 5, "truncated")
    assert result.first_break_at == "line:5"


def test_crlf_and_extra_space(evidence_env):
    _break(evidence_env, lambda lines: [lines[0], lines[1] + b"\r", *lines[2:]], 2, "non_canonical")
    _break(
        evidence_env,
        lambda lines: [lines[0], lines[1].replace(b'{"', b'{ "', 1), *lines[2:]],
        2,
        "non_canonical",
    )


def test_schema_invalid(evidence_env):
    def mutate(lines):
        rec = json.loads(lines[1])
        rec["kind"] = "bogus"
        lines[1] = _rehash(rec)
        return lines

    _break(evidence_env, mutate, 2, "schema_invalid")


def test_nan_in_file_is_unparseable(evidence_env):
    _break(evidence_env, lambda lines: [lines[0], b'{"a":NaN}', *lines[2:]], 2, "unparseable")


@pytest.mark.parametrize("field", ["case_id", "tenant_id"])
def test_wrong_case_or_tenant(evidence_env, field):
    _make_chain(5)
    _make_chain(2, case="C-2")
    rec = json.loads(_lines(evidence_env, "C-2")[1])
    lines = _lines(evidence_env)
    rec["prev_hash"] = json.loads(lines[1])["hash"]
    if field == "tenant_id":
        rec["case_id"] = "C-1"
        rec["tenant_id"] = "other"
    lines[2] = _rehash(rec)
    _write(evidence_env, lines)
    result = verify("C-1")
    assert (result.ok, result.break_line, result.reason) == (False, 3, "wrong_case")
    assert result.records == 2


def test_verify_does_not_modify(evidence_env):
    _make_chain(3)
    before = _path(evidence_env).read_bytes()
    verify("C-1")
    assert _path(evidence_env).read_bytes() == before
    names = sorted(p.name for p in _path(evidence_env).parent.iterdir())
    assert names == ["C-1.jsonl", "C-1.jsonl.lock"]


# --- scenario: concurrency ----------------------------------------------------------------


def test_two_processes_append_1000_each(evidence_env):
    from _evidence_workers import append_many

    procs = [
        CTX.Process(target=append_many, args=(str(evidence_env.parent), w, 1000, "C-1")) for w in (1, 2)
    ]
    for p in procs:
        p.start()
    try:
        for p in procs:
            p.join(180)
        for p in procs:
            assert p.exitcode == 0, "worker failed or timed out"
    finally:
        for p in procs:
            if p.is_alive():
                p.kill()
    assert verify("C-1") == ChainResult(ok=True, records=2000)
    records = [json.loads(line) for line in _lines(evidence_env)]
    assert len(records) == 2000
    assert len({r["record_id"] for r in records}) == 2000
    for w in (1, 2):
        assert [r["data"]["i"] for r in records if r["data"]["w"] == w] == list(range(1000))


# --- scenario: append only ----------------------------------------------------------------


def test_public_surface_is_append_only():
    assert set(chain.__all__) == {
        "LOCK_TIMEOUT_SECONDS", "ChainBroken", "ChainResult", "append", "read", "verify",
    }  # fmt: skip
    assert len(chain.__all__) == 6
    public = {
        name
        for name, obj in vars(chain).items()
        if not name.startswith("_")
        and (inspect.isfunction(obj) or inspect.isclass(obj))
        and getattr(obj, "__module__", None) == chain.__name__
    }
    assert public == {"append", "read", "verify", "ChainResult", "ChainBroken"}
    forbidden = ("delete", "remove", "truncate", "repair", "edit", "update")
    assert not [n for n in vars(chain) if any(w in n.lower() for w in forbidden)]


def test_error_codes_include_chain_codes():
    assert {"CHAIN_BROKEN", "TIMEOUT"} <= ERROR_CODES


# --- review fixes: deep nesting and tail-only read ------------------------------------------

DEEP = b"[" * 100_000


def test_verify_deeply_nested_line_reports_break(evidence_env):
    def mutate(lines):
        return [lines[0], DEEP, *lines[2:]]

    result = _break(evidence_env, mutate, 2, "unparseable")
    assert result.first_break_at == "line:2"


def test_verify_deeply_nested_object_value_reports_break(evidence_env):
    deep = b'{"a":' + b"[" * 5000 + b"]" * 5000 + b"}"
    _break(evidence_env, lambda lines: [lines[0], deep, *lines[2:]], 2, "unparseable")


def test_append_refuses_deeply_nested_last_line(evidence_env):
    _make_chain(2)
    with open(_path(evidence_env), "ab") as handle:
        handle.write(DEEP + b"\n")
    before = _path(evidence_env).read_bytes()
    with pytest.raises(ChainBroken):
        append("C-1", "decision", ACTOR, "s")
    assert _path(evidence_env).read_bytes() == before


def test_append_deeply_nested_data_fails_cleanly(evidence_env):
    data: dict = {}
    node = data
    for _ in range(5000):
        node["k"] = {}
        node = node["k"]
    with pytest.raises(ValueError, match="nested"):
        append("C-1", "decision", ACTOR, "s", data=data)
    assert not (evidence_env / "evidence").exists()


def test_append_success_path_does_not_read_whole_file(evidence_env, monkeypatch):
    _make_chain(20)

    def boom(path):
        raise AssertionError("whole-file line count on the success path")

    monkeypatch.setattr(chain, "_line_count", boom)
    append("C-1", "decision", ACTOR, "s")
    assert verify("C-1").records == 21
