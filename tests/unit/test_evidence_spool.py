"""XAIOS-30: spool ingest (docs/specs/evidence-service.md section 2)."""

from __future__ import annotations

import hashlib
import json
import multiprocessing
import re
from pathlib import Path
from typing import Any

import pytest
from aios.common.errors import ToolError
from aios.evidence import chain, spool

TS = "2026-01-02T03:04:05.123+00:00"
CHAIN_TS = "2026-01-02T03:04:05.123000Z"


@pytest.fixture
def tenant_dir(evidence_env: Path) -> Path:
    return evidence_env


def spool_path(tenant_dir: Path, run: str = "r1") -> Path:
    return tenant_dir / "spool" / f"{run}.jsonl"


def line(i: int = 0, **override: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ts": TS,
        "tenant_id": "t-test",
        "case_id": "C-1",
        "run_id": "r1",
        "actor": {"type": "agent", "id": "o2c-sales", "session_id": "s1"},
        "kind": "tool_call",
        "summary": f"mcp__erp__get {i}",
        "data": {"n": i},
    }
    base.update(override)
    return base


def enc(obj: dict[str, Any], eol: bytes = b"\n") -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8") + eol


def put(tenant_dir: Path, chunks: list[bytes], run: str = "r1") -> Path:
    path = spool_path(tenant_dir, run)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"".join(chunks))
    return path


def add(path: Path, data: bytes) -> None:
    with open(path, "ab") as handle:
        handle.write(data)


def records(case: str = "C-1") -> list[dict[str, Any]]:
    return chain.read(case)


def test_mapping_of_spool_lines(tenant_dir: Path) -> None:
    raw = [enc(line(0)), enc(line(1), b"\r\n"), enc(line(2, data={"password": "x", "n": 2}))]
    put(tenant_dir, raw)
    result = spool.ingest("r1")
    assert (result.lines, result.appended, result.duplicates, result.malformed) == (3, 3, 0, 0)
    assert result.renamed_to is None and result.pending_partial is False
    recs = records()
    assert [r["summary"] for r in recs] == ["mcp__erp__get 0", "mcp__erp__get 1", "mcp__erp__get 2"]
    assert chain.verify("C-1").ok
    ids = {r["record_id"] for r in recs}
    assert len(ids) == 3 and all(re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", i) for i in ids)
    stamps = {r["data"]["ingested_at"] for r in recs}
    assert len(stamps) == 1 and re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:]{8}\.\d{6}Z", stamps.pop())
    for number, (r, chunk) in enumerate(zip(recs, raw, strict=True), start=1):
        assert r["ts"] == CHAIN_TS and r["tenant_id"] == "t-test" and r["run_id"] == "r1"
        assert r["case_id"] == "C-1" and r["kind"] == "tool_call"
        assert r["step_id"] is None and r["action_id"] is None
        assert r["actor"] == {"type": "agent", "id": "o2c-sales", "session_id": "s1"}
        stripped = chunk[:-1].removesuffix(b"\r")
        assert r["refs"] == [
            {
                "type": "file",
                "id": f"spool/r1.jsonl#L{number}",
                "sha256": hashlib.sha256(stripped).hexdigest(),
            }
        ]
    assert recs[2]["data"]["password"] == "[MASKED]"
    assert recs[2]["data"]["_masked"] == ["password"]


def test_repeated_ingest_is_idempotent(tenant_dir: Path) -> None:
    path = put(tenant_dir, [enc(line(i)) for i in range(3)])
    assert spool.ingest("r1").appended == 3
    for final in (False, False, True):
        result = spool.ingest("r1", final=final)
        assert (result.appended, result.duplicates) == (0, 3)
        assert len(records()) == 3
    assert not path.exists()
    again = spool.ingest("r1", final=True)
    assert (again.lines, again.appended, again.duplicates, again.malformed) == (0, 0, 0, 0)
    assert again.renamed_to is None
    assert not path.exists() and len(records()) == 3
    assert {p.name for p in path.parent.iterdir()} == {"r1.jsonl.ingested", "r1.jsonl.lock"}


def test_running_ingest_skips_partial_line_and_never_renames(tenant_dir: Path) -> None:
    full = [enc(line(i)) for i in range(3)]
    fourth = enc(line(3))
    path = put(tenant_dir, [*full, fourth[:-1]])
    before = path.read_bytes()
    result = spool.ingest("r1")
    assert (result.appended, result.malformed, result.pending_partial) == (3, 0, True)
    assert result.renamed_to is None
    assert path.read_bytes() == before and not path.with_name("r1.jsonl.ingested").exists()
    assert chain.read("_platform") == []
    add(path, b"\n" + enc(line(4)))
    result = spool.ingest("r1")
    assert (result.appended, result.duplicates, result.pending_partial) == (2, 3, False)
    assert [r["summary"] for r in records()] == [f"mcp__erp__get {i}" for i in range(5)]
    assert path.exists()


def test_final_ingest_renames_and_records_truncated_tail(tenant_dir: Path) -> None:
    raw = [enc(line(i)) for i in range(5)]
    path = put(tenant_dir, raw)
    original = path.read_bytes()
    assert spool.ingest("r1").appended == 5
    result = spool.ingest("r1", final=True)
    assert result.renamed_to == path.with_name("r1.jsonl.ingested")
    assert result.renamed_to.read_bytes() == original and not path.exists()
    assert len(records()) == 5

    tail = enc(line(1, run_id="r2"))[:-1]
    path2 = put(tenant_dir, [enc(line(0, run_id="r2")), tail], run="r2")
    result = spool.ingest("r2", final=True)
    assert (result.appended, result.malformed, result.pending_partial) == (1, 1, False)
    assert not path2.exists() and path2.with_name("r2.jsonl.ingested").read_bytes().endswith(tail)
    bad = chain.read("_platform")
    assert len(bad) == 1 and bad[0]["data"]["reason"] == "truncated" and bad[0]["data"]["line"] == 2


def _grow_once_per_call(path: Path, monkeypatch: pytest.MonkeyPatch, times: int) -> None:
    real = chain._append_once_batch
    state = {"n": 0}

    def wrapper(case_id: str, items: list[dict[str, Any]]) -> list[bool]:
        out = real(case_id, items)
        if state["n"] < times:
            state["n"] += 1
            add(path, enc(line(100 + state["n"])))
        return out

    monkeypatch.setattr(chain, "_append_once_batch", wrapper)


def test_hook_appends_during_ingest(tenant_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = put(tenant_dir, [enc(line(0))])
    _grow_once_per_call(path, monkeypatch, 1)
    result = spool.ingest("r1")
    assert result.appended == 1 and path.exists()
    assert spool.ingest("r1").appended == 1
    assert len(records()) == 2

    path = put(tenant_dir, [enc(line(0, run_id="r3"))], run="r3")
    monkeypatch.undo()
    state = {"n": 0}
    real = chain._append_once_batch

    def wrapper(case_id: str, items: list[dict[str, Any]]) -> list[bool]:
        out = real(case_id, items)
        if state["n"] == 0:
            state["n"] = 1
            add(path, enc(line(1, run_id="r3")))
        return out

    monkeypatch.setattr(chain, "_append_once_batch", wrapper)
    result = spool.ingest("r3", final=True)
    assert (result.lines, result.appended, result.duplicates) == (2, 2, 0)
    assert not path.exists() and path.with_name("r3.jsonl.ingested").exists()
    assert len(records()) == 4


def test_endless_growth_raises_conflict_without_rename(
    tenant_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = put(tenant_dir, [enc(line(0))])
    _grow_once_per_call(path, monkeypatch, 99)
    with pytest.raises(ToolError) as info:
        spool.ingest("r1", final=True)
    assert info.value.code == "CONFLICT"
    assert path.exists() and not path.with_name("r1.jsonl.ingested").exists()
    kept = len(records())
    assert kept >= 3
    monkeypatch.undo()
    result = spool.ingest("r1", final=True)
    assert result.renamed_to is not None and not path.exists()
    assert len(records()) == len(path.with_name("r1.jsonl.ingested").read_bytes().splitlines())
    assert chain.verify("C-1").ok


BAD_CASES = [
    ("invalid_utf8", b"\xff\xfe not utf8"),
    ("invalid_json", b"{"),
    ("invalid_json", b'{"a": NaN}'),
    ("not_object", b"[]"),
    ("empty", b""),
    ("wrong_fields", enc(line(), b"")[:-1] + b""),  # replaced below
    ("bad_kind", enc(line(kind="approval"), b"")),
    ("bad_kind", enc(line(kind="independent_review"), b"")),
    ("bad_kind", enc(line(kind=["x"]), b"")),
    ("tenant_mismatch", enc(line(tenant_id="other"), b"")),
    ("run_mismatch", enc(line(run_id="r9"), b"")),
    ("bad_case_id", enc(line(case_id="../x"), b"")),
    ("bad_ts", enc(line(ts="yesterday"), b"")),
    ("bad_ts", enc(line(ts="2026-01-02T03:04:05"), b"")),
    ("bad_ts", enc(line(ts=5), b"")),
    ("schema_invalid", enc(line(actor={"type": "robot", "id": "x", "session_id": None}), b"")),
    ("schema_invalid", enc(line(summary="x" * 501), b"")),
    ("schema_invalid", enc(line(data={"_blob": 1}), b"")),
    ("schema_invalid", enc(line(data=[1]), b"")),
    ("schema_invalid", (b'{"ts":"2026-01-02T03:04:05+00:00","tenant_id":"t-test","case_id":"C-1",'
     b'"run_id":"r1","actor":{"type":"agent","id":"a"},"kind":"tool_call","summary":"\\ud800",'
     b'"data":{}}')),
]
_extra = line()
_extra["extra"] = 1
_missing = line()
del _missing["data"]
BAD_CASES[5] = ("wrong_fields", enc(_extra, b""))
BAD_CASES.append(("wrong_fields", enc(_missing, b"")))


@pytest.mark.parametrize(("reason", "raw"), BAD_CASES)
def test_malformed_line_is_recorded_not_dropped(tenant_dir: Path, reason: str, raw: bytes) -> None:
    path = put(tenant_dir, [enc(line(0)), raw + b"\n", enc(line(2))])
    result = spool.ingest("r1", final=True)
    assert (result.appended, result.malformed) == (2, 1)
    assert [r["summary"] for r in records()] == ["mcp__erp__get 0", "mcp__erp__get 2"]
    bad = chain.read("_platform")
    assert len(bad) == 1
    rec = bad[0]
    assert rec["kind"] == "exception"
    assert rec["actor"] == {"type": "service", "id": "evidence-spool", "session_id": None}
    assert rec["summary"] == f"malformed spool line r1:2: {reason}"
    assert rec["run_id"] == "r1"
    data = rec["data"]
    assert (data["reason"], data["run_id"], data["line"], data["raw_size"]) == (reason, "r1", 2, len(raw))
    assert set(data) == {"reason", "run_id", "line", "raw_size", "ingested_at"}
    assert rec["refs"] == [
        {"type": "file", "id": "spool/r1.jsonl#L2", "sha256": hashlib.sha256(raw).hexdigest()}
    ]
    kept = path.with_name("r1.jsonl.ingested").read_bytes().split(b"\n")[1]
    assert hashlib.sha256(kept).hexdigest() == rec["refs"][0]["sha256"]
    assert not path.exists()
    again = spool.ingest("r1", final=True)
    assert again.lines == 0 and len(chain.read("_platform")) == 1
    assert chain.verify("_platform").ok and chain.verify("C-1").ok


def test_malformed_rerun_before_rename_adds_nothing(tenant_dir: Path) -> None:
    put(tenant_dir, [enc(line(0)), b"{\n"])
    spool.ingest("r1")
    again = spool.ingest("r1")
    assert (again.appended, again.duplicates, again.malformed) == (0, 1, 1)
    assert len(chain.read("_platform")) == 1 and len(records()) == 1


def test_crash_midway_does_not_rename_and_retry_completes(
    tenant_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = put(tenant_dir, [enc(line(i)) for i in range(5)])
    real = chain._commit_record
    state = {"n": 0}

    def flaky(p: Path, record: dict[str, Any], *, restamp: bool) -> None:
        if state["n"] == 2:
            raise OSError("simulated crash")
        state["n"] += 1
        real(p, record, restamp=restamp)

    monkeypatch.setattr(chain, "_commit_record", flaky)
    with pytest.raises(OSError, match="simulated crash"):
        spool.ingest("r1", final=True)
    assert path.exists() and len(records()) == 2 and chain.verify("C-1").ok
    monkeypatch.undo()
    result = spool.ingest("r1", final=True)
    assert (result.appended, result.duplicates) == (3, 2)
    assert [r["summary"] for r in records()] == [f"mcp__erp__get {i}" for i in range(5)]
    assert not path.exists() and chain.verify("C-1").ok


def test_rename_failure_then_retry_only_renames(tenant_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = put(tenant_dir, [enc(line(i)) for i in range(2)])

    def boom(source: Path, target: Path) -> None:
        raise OSError("simulated crash before rename")

    monkeypatch.setattr(spool, "_rename", boom)
    with pytest.raises(OSError, match="before rename"):
        spool.ingest("r1", final=True)
    assert path.exists() and len(records()) == 2
    monkeypatch.undo()
    result = spool.ingest("r1", final=True)
    assert (result.appended, result.duplicates) == (0, 2) and result.renamed_to is not None
    assert not path.exists() and len(records()) == 2


def test_platform_append_failure_does_not_rename(tenant_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = put(tenant_dir, [enc(line(0)), b"{\n"])
    real = chain._append_once_batch

    def flaky(case_id: str, items: list[dict[str, Any]]) -> list[bool]:
        if case_id == "_platform":
            raise OSError("platform write failed")
        return real(case_id, items)

    monkeypatch.setattr(chain, "_append_once_batch", flaky)
    with pytest.raises(OSError, match="platform write failed"):
        spool.ingest("r1", final=True)
    assert path.exists()
    monkeypatch.undo()
    result = spool.ingest("r1", final=True)
    assert result.malformed == 1 and not path.exists()
    assert len(chain.read("_platform")) == 1 and len(records()) == 1


def test_two_processes_ingest_the_same_run(tenant_dir: Path, tmp_path: Path) -> None:
    raw = [enc(line(i)) for i in range(300)]
    put(tenant_dir, raw)
    ctx = multiprocessing.get_context("spawn")
    import _spool_workers

    procs = [ctx.Process(target=_spool_workers.ingest_final, args=(str(tmp_path), "r1")) for _ in range(2)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(180)
    assert [p.exitcode for p in procs] == [0, 0]
    recs = records()
    assert [r["summary"] for r in recs] == [f"mcp__erp__get {i}" for i in range(300)]
    assert chain.verify("C-1").ok
    assert sorted(p.name for p in spool_path(tenant_dir).parent.glob("*.ingested")) == ["r1.jsonl.ingested"]
    assert not spool_path(tenant_dir).exists()


def test_rename_never_overwrites(tenant_dir: Path) -> None:
    old = put(tenant_dir, [enc(line(0))])
    spool.ingest("r1", final=True)
    kept = old.with_name("r1.jsonl.ingested")
    before = kept.read_bytes()
    put(tenant_dir, [enc(line(0)), enc(line(7))])
    result = spool.ingest("r1", final=True)
    assert result.renamed_to == old.with_name("r1.jsonl.2.ingested")
    assert kept.read_bytes() == before and not old.exists()
    put(tenant_dir, [enc(line(0)), enc(line(7)), enc(line(8))])
    assert spool.ingest("r1", final=True).renamed_to == old.with_name("r1.jsonl.3.ingested")


def test_no_spool_creates_nothing(tenant_dir: Path, tmp_path: Path) -> None:
    for final in (False, True):
        result = spool.ingest("r1", final=final)
        assert result == spool.IngestResult(run_id="r1")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("bad", ["", "../x", "a/b", "-x", "x" * 129, "r 1", None, 5])
def test_invalid_run_id(tenant_dir: Path, bad: Any) -> None:
    with pytest.raises(ValueError, match="invalid run_id"):
        spool.ingest(bad)


def test_ingest_never_changes_spool_files_while_running(tenant_dir: Path) -> None:
    path = put(tenant_dir, [enc(line(0)), b"{\n", enc(line(1))[:-1]])
    before = path.read_bytes()
    spool.ingest("r1")
    assert path.read_bytes() == before
    assert sorted(p.name for p in path.parent.iterdir()) == ["r1.jsonl", "r1.jsonl.lock"]


def test_cases_are_split_across_chains(tenant_dir: Path) -> None:
    put(tenant_dir, [enc(line(0)), enc(line(1, case_id="C-2")), enc(line(2))])
    result = spool.ingest("r1", final=True)
    assert result.appended == 3
    assert [r["summary"] for r in records("C-1")] == ["mcp__erp__get 0", "mcp__erp__get 2"]
    assert [r["summary"] for r in records("C-2")] == ["mcp__erp__get 1"]


def test_large_data_goes_to_blob_and_guard_denial_kind(tenant_dir: Path) -> None:
    put(tenant_dir, [enc(line(0, kind="guard_denial", data={"big": "x" * 9000}))])
    spool.ingest("r1")
    rec = records()[0]
    assert rec["kind"] == "guard_denial" and "_blob" in rec["data"]
    assert chain.verify("C-1").ok
