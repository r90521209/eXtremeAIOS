"""Tester-owned tests for XAIOS-30 (spool ingest), written from the spec."""

from __future__ import annotations

import hashlib
import itertools
import json
import multiprocessing as mp
import os
import re
import shutil
import subprocess
import sys
import time
import types
from datetime import datetime
from pathlib import Path

import _spool_workers_tester as workers
import pytest
from aios.common import context
from aios.common.errors import ToolError
from aios.evidence import chain, spool

REPO = Path(__file__).resolve().parents[2]
ACTOR = {"type": "agent", "id": "a1", "session_id": "s1"}


def line_obj(i=1, case="C-1", run="r1", **over):
    obj = {
        "ts": f"2026-01-02T03:04:05.{i:03d}+00:00",
        "tenant_id": "t-test",
        "case_id": case,
        "run_id": run,
        "actor": dict(ACTOR),
        "kind": "tool_call",
        "summary": f"call {i}",
        "data": {"n": i},
    }
    obj.update(over)
    return obj


def enc(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


@pytest.fixture
def env(evidence_env):
    return evidence_env


def spool_path(env, run="r1") -> Path:
    return env / "spool" / f"{run}.jsonl"


def put(env, lines, run="r1", eol=b"\n", tail=b""):
    p = spool_path(env, run)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(eol.join(lines) + (eol if lines else b"") + tail)
    return p


def records(env, case="C-1"):
    p = env / "evidence" / f"{case}.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_bytes().split(b"\n") if x]


def good(n, **kw):
    return [enc(line_obj(i, **kw)) for i in range(1, n + 1)]


def test_mapping_fields_crlf_refs(env):
    lines = good(3)
    p = spool_path(env)
    p.parent.mkdir(parents=True)
    p.write_bytes(lines[0] + b"\n" + lines[1] + b"\r\n" + lines[2] + b"\n")
    res = spool.ingest("r1")
    assert (res.lines, res.appended, res.duplicates, res.malformed) == (3, 3, 0, 0)
    assert res.renamed_to is None and res.pending_partial is False
    recs = records(env)
    assert len(recs) == 3 and chain.verify("C-1").ok
    ids = set()
    for n, (rec, raw) in enumerate(zip(recs, lines, strict=True), start=1):
        src = json.loads(raw)
        assert re.fullmatch(r"[0-9A-HJKMNP-TV-Z]{26}", rec["record_id"])
        ids.add(rec["record_id"])
        assert rec["ts"] == f"2026-01-02T03:04:05.{n:03d}000Z"
        for k in ("tenant_id", "case_id", "run_id", "actor", "kind", "summary"):
            assert rec[k] == src[k]
        ing = rec["data"].pop("ingested_at")
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", ing)
        assert rec["data"] == src["data"]
        assert rec["step_id"] is None and rec["action_id"] is None
        assert rec["refs"] == [
            {"type": "file", "id": f"spool/r1.jsonl#L{n}", "sha256": hashlib.sha256(raw).hexdigest()}
        ]
    assert len(ids) == 3
    # one ingested_at per call


def test_ts_offset_converted_same_instant(env):
    put(env, [enc(line_obj(1, ts="2026-01-02T11:04:05.5+08:00"))])
    spool.ingest("r1")
    assert records(env)[0]["ts"] == "2026-01-02T03:04:05.500000Z"


def test_single_ingested_at_per_call(env):
    put(env, good(3))
    spool.ingest("r1")
    assert len({r["data"]["ingested_at"] for r in records(env)}) == 1


def test_idempotent_reingest_and_final_cycle(env):
    put(env, good(3))
    assert spool.ingest("r1").appended == 3
    for _ in range(2):
        r = spool.ingest("r1")
        assert (r.appended, r.duplicates) == (0, 3)
    r = spool.ingest("r1", final=True)
    assert (r.appended, r.duplicates) == (0, 3)
    assert r.renamed_to == env / "spool" / "r1.jsonl.ingested"
    assert not spool_path(env).exists()
    n_files = sorted(os.listdir(env / "spool"))
    r = spool.ingest("r1", final=True)
    assert (r.lines, r.appended, r.duplicates, r.malformed) == (0, 0, 0, 0)
    assert r.renamed_to is None
    assert sorted(os.listdir(env / "spool")) == n_files
    assert len(records(env)) == 3
    assert chain.verify("C-1").ok


def test_same_line_twice_in_file_not_deduplicated_across_line_numbers(env):
    raw = good(1)[0]
    put(env, [raw, raw])
    r = spool.ingest("r1")
    assert (r.appended, r.duplicates) == (2, 0)
    assert len(records(env)) == 2
    assert spool.ingest("r1").duplicates == 2
    assert len(records(env)) == 2


def test_partial_tail_final_false_then_completed(env):
    lines = good(5)
    p = put(env, lines[:3], tail=lines[3][:20])
    before = p.read_bytes()
    r = spool.ingest("r1")
    assert (r.appended, r.malformed, r.pending_partial, r.renamed_to) == (3, 0, True, None)
    assert p.read_bytes() == before
    assert not (env / "spool" / "r1.jsonl.ingested").exists()
    assert records(env, "_platform") == []
    p.write_bytes(b"\n".join(lines) + b"\n")
    r = spool.ingest("r1")
    assert (r.appended, r.duplicates, r.pending_partial) == (2, 3, False)
    recs = records(env)
    assert [x["summary"] for x in recs] == [f"call {i}" for i in range(1, 6)]
    assert p.exists()


def test_final_true_partial_tail_truncated_then_renamed(env):
    lines = good(2)
    p = put(env, lines, tail=lines[0][:30])
    content = p.read_bytes()
    r = spool.ingest("r1", final=True)
    assert (r.appended, r.malformed, r.pending_partial) == (2, 1, False)
    assert r.renamed_to is not None and r.renamed_to.read_bytes() == content
    plat = records(env, "_platform")
    assert len(plat) == 1 and plat[0]["data"]["reason"] == "truncated"
    assert plat[0]["summary"] == "malformed spool line r1:3: truncated"


def test_final_true_after_partial_false_completes(env):
    lines = good(5)
    put(env, lines[:3])
    spool.ingest("r1")
    put(env, lines)
    r = spool.ingest("r1", final=True)
    assert (r.appended, r.duplicates) == (2, 3)
    assert len(records(env)) == 5 and r.renamed_to.exists()


BAD = {
    "invalid_utf8": b"\xff\xfe{",
    "invalid_json": b"{",
    "not_object": b"[]",
    "empty": b"",
    "bad_kind": enc(line_obj(9, kind="approval")),
    "bad_kind2": enc(line_obj(9, kind="independent_review")),
    "kind_nonstring": enc(line_obj(9, kind=["tool_call"])),
    "tenant_mismatch": enc(line_obj(9, tenant_id="other")),
    "run_mismatch": enc(line_obj(9, run="r2")),
    "bad_case_id": enc(line_obj(9, case="../x")),
    "bad_ts": enc(line_obj(9, ts="yesterday")),
    "bad_ts_nozone": enc(line_obj(9, ts="2026-01-02T03:04:05")),
    "schema_invalid": enc(line_obj(9, actor={"type": "robot", "id": "x", "session_id": None})),
    "schema_long": enc(line_obj(9, summary="x" * 501)),
    "wrong_fields_missing": enc({k: v for k, v in line_obj(9).items() if k != "data"}),
    "wrong_fields_extra": enc({**line_obj(9), "extra": 1}),
    "nan": b'{"ts":"2026-01-02T03:04:05+00:00","tenant_id":"t-test","case_id":"C-1","run_id":"r1",'
    b'"actor":{"type":"agent","id":"a","session_id":null},"kind":"tool_call","summary":"s","data":{"x":NaN}}',
    "reserved_masked": enc(line_obj(9, data={"_masked": ["a"]})),
    "reserved_blob": enc(line_obj(9, data={"_blob": 1})),
    "data_not_object": enc(line_obj(9, data=[1])),
    "data_null": enc(line_obj(9, data=None)),
    "case_nonstring": enc(line_obj(9, case=5)),
    "lone_surrogate": b'{"ts":"2026-01-02T03:04:05+00:00","tenant_id":"t-test","case_id":"C-1","run_id":"r1",'
    b'"actor":{"type":"agent","id":"a","session_id":null},"kind":"tool_call","summary":"\\ud800","data":{}}',
}
REASON = {
    "invalid_utf8": "invalid_utf8", "invalid_json": "invalid_json", "not_object": "not_object",
    "empty": "empty", "bad_kind": "bad_kind", "bad_kind2": "bad_kind", "kind_nonstring": "bad_kind",
    "tenant_mismatch": "tenant_mismatch", "run_mismatch": "run_mismatch", "bad_case_id": "bad_case_id",
    "bad_ts": "bad_ts", "bad_ts_nozone": "bad_ts", "schema_invalid": "schema_invalid",
    "schema_long": "schema_invalid", "wrong_fields_missing": "wrong_fields",
    "wrong_fields_extra": "wrong_fields", "nan": "invalid_json", "reserved_masked": "schema_invalid",
    "reserved_blob": "schema_invalid", "data_not_object": "schema_invalid",
    "data_null": "schema_invalid", "case_nonstring": "bad_case_id", "lone_surrogate": None,
}  # fmt: skip


@pytest.mark.parametrize("name", sorted(BAD))
def test_malformed_goes_to_platform(env, name):
    bad = BAD[name]
    l1, l3 = good(3)[0], good(3)[2]
    p = put(env, [l1, bad, l3])
    content = p.read_bytes()
    r = spool.ingest("r1", final=True)
    assert r.lines == 3
    assert r.appended + r.duplicates + r.malformed == r.lines
    plat = records(env, "_platform")
    if REASON[name] is None:  # lone surrogate: must be either a valid record or reported, never lost
        assert len(records(env)) + len(plat) == 3
        assert chain.verify("C-1").ok
        return
    assert r.malformed == 1 and r.appended == 2
    assert len(records(env)) == 2
    assert len(plat) == 1
    rec = plat[0]
    assert rec["kind"] == "exception"
    assert rec["actor"] == {"type": "service", "id": "evidence-spool", "session_id": None}
    assert rec["summary"] == f"malformed spool line r1:2: {REASON[name]}"
    d = rec["data"]
    assert d.pop("ingested_at")
    assert d == {"reason": REASON[name], "run_id": "r1", "line": 2, "raw_size": len(bad)}
    assert rec["refs"] == [
        {"type": "file", "id": "spool/r1.jsonl#L2", "sha256": hashlib.sha256(bad).hexdigest()}
    ]
    assert rec["run_id"] == "r1"
    # no raw content in the record
    blob = json.dumps(rec)
    if len(bad) > 12 and bad.isascii():
        assert bad.decode() not in blob
    assert (env / "spool" / "r1.jsonl.ingested").read_bytes() == content
    assert not p.exists()
    assert chain.verify("_platform").ok and chain.verify("C-1").ok
    assert len(records(env, "_platform")) == 1


def test_malformed_rerun_no_extra_record(env):
    put(env, [good(1)[0], b"{", good(3)[2]])
    spool.ingest("r1")
    spool.ingest("r1")
    r = spool.ingest("r1", final=True)
    assert r.malformed == 1
    assert len(records(env, "_platform")) == 1 and len(records(env)) == 2


def test_malformed_with_secret_keys_never_stores_raw(env):
    bad = b'{"password":"hunter2-supersecret","token":"abc'
    put(env, [bad])
    spool.ingest("r1", final=True)
    raw = (env / "evidence" / "_platform.jsonl").read_text()
    assert "hunter2" not in raw


def test_secret_keys_in_valid_line_masked(env):
    put(env, [enc(line_obj(1, data={"password": "hunter2", "Authorization": "Bearer zzz", "ok": 1}))])
    spool.ingest("r1")
    raw = (env / "evidence" / "C-1.jsonl").read_text()
    assert "hunter2" not in raw and "zzz" not in raw
    d = records(env)[0]["data"]
    assert d["password"] == "[MASKED]" and d["ok"] == 1 and d["_masked"]
    assert chain.verify("C-1").ok


def test_huge_line_goes_to_blob(env):
    big = {"blob": "x" * 20000}
    raw = enc(line_obj(1, data=big))
    put(env, [raw, good(2)[1]])
    r = spool.ingest("r1")
    assert r.appended == 2
    rec = records(env)[0]
    assert "_blob" in rec["data"] and rec["data"]["_blob"]["size"] > 8192
    assert chain.verify("C-1").ok
    r = spool.ingest("r1")
    assert r.duplicates == 2
    assert chain.read("C-1")  # read path still works


def test_unicode_chinese_roundtrip(env):
    obj = line_obj(1, summary="呼叫 ERP 查詢客戶", data={"客戶": "台灣製造股份有限公司", "e": "😀"})
    put(env, [enc(obj)])
    spool.ingest("r1")
    rec = records(env)[0]
    assert rec["summary"] == obj["summary"] and rec["data"]["客戶"] == "台灣製造股份有限公司"
    assert chain.verify("C-1").ok


def test_unicode_ascii_escaped_line(env):
    obj = line_obj(1, summary="中文")
    put(env, [json.dumps(obj, ensure_ascii=True).encode()])
    spool.ingest("r1")
    assert records(env)[0]["summary"] == "中文"


def test_lone_surrogate_never_lost_or_crashes(env):
    put(env, [BAD["lone_surrogate"], good(2)[1]])
    r = spool.ingest("r1", final=True)
    assert r.appended + r.malformed == 2
    assert chain.verify("C-1").ok
    assert chain.verify("_platform").ok if (env / "evidence" / "_platform.jsonl").exists() else True


def test_multiple_cases_order_per_case(env):
    objs = [
        line_obj(1, case="C-1"),
        line_obj(2, case="C-2"),
        line_obj(3, case="C-1"),
        line_obj(4, case="C-3"),
        line_obj(5, case="C-2"),
    ]
    put(env, [enc(o) for o in objs])
    r = spool.ingest("r1", final=True)
    assert r.appended == 5
    assert [x["summary"] for x in records(env, "C-1")] == ["call 1", "call 3"]
    assert [x["summary"] for x in records(env, "C-2")] == ["call 2", "call 5"]
    assert [x["summary"] for x in records(env, "C-3")] == ["call 4"]
    for c in ("C-1", "C-2", "C-3"):
        assert chain.verify(c).ok


def test_case_id_validity_and_traversal_never_escape(env):
    cases = ["../x", "..", "a/b", "a\\b", "", "x" * 129, "-lead", ".hid", "a b", "C:evil", "A\x00B"]
    lines = [enc(line_obj(i + 1, case=c)) for i, c in enumerate(cases)]
    put(env, lines)
    r = spool.ingest("r1", final=True)
    assert r.malformed == len(cases) and r.appended == 0
    assert not (env.parent / "x.jsonl").exists()
    created = {p.name for p in (env / "evidence").glob("*.jsonl")}
    assert created == {"_platform.jsonl"}
    assert len(records(env, "_platform")) == len(cases)


@pytest.mark.parametrize("case", ["CON", "NUL", "aux", "trailing.", "COM1", "x.jsonl"])
def test_windows_odd_case_ids_do_not_crash_or_lose_lines(env, case):
    put(env, [enc(line_obj(1, case=case)), good(2)[1]])
    try:
        r = spool.ingest("r1", final=True)
    except Exception as exc:  # noqa: BLE001  a crash here means the run can never be finalised
        pytest.fail(f"ingest crashed on case_id {case!r}: {exc!r}")
    assert r.appended + r.malformed == 2
    assert r.renamed_to is not None
    assert len(records(env)) == 1


def test_case_id_platform_allowed_but_verifies(env):
    put(env, [enc(line_obj(1, case="_platform"))])
    assert spool.ingest("r1").appended == 1
    assert chain.verify("_platform").ok


def test_run_id_validation(env):
    for bad in ["", "../r1", "a/b", ".x", "x" * 129, "a b", "r1\n"]:
        with pytest.raises(ValueError):
            spool.ingest(bad)
    with pytest.raises(ValueError):
        spool.ingest(None)  # type: ignore[arg-type]
    assert not (env / "spool").exists()


def test_no_spool_nothing_created(env, tmp_path):
    before = sorted(str(p) for p in tmp_path.rglob("*"))
    for final in (False, True):
        r = spool.ingest("r1", final=final)
        assert (r.lines, r.appended, r.duplicates, r.malformed, r.pending_partial) == (0, 0, 0, 0, False)
        assert r.renamed_to is None
    assert sorted(str(p) for p in tmp_path.rglob("*")) == before


def test_empty_file_and_only_newlines(env):
    p = spool_path(env)
    p.parent.mkdir(parents=True)
    p.write_bytes(b"")
    r = spool.ingest("r1", final=True)
    assert r.lines == 0 and r.renamed_to is not None and r.renamed_to.exists()
    p.write_bytes(b"\n\n\n")
    r = spool.ingest("r1", final=True)
    assert r.lines == 3 and r.malformed == 3 and r.appended == 0
    assert r.renamed_to == env / "spool" / "r1.jsonl.2.ingested"
    assert [x["data"]["reason"] for x in records(env, "_platform")] == ["empty"] * 3


def test_only_newlines_final_false(env):
    put(env, [b"", b"", b""])
    r = spool.ingest("r1")
    assert r.malformed == 3 and spool_path(env).exists()
    assert spool.ingest("r1").malformed == 3
    assert len(records(env, "_platform")) == 3


def test_crlf_whole_file(env):
    lines = good(3)
    p = put(env, lines, eol=b"\r\n")
    spool.ingest("r1", final=True)
    recs = records(env)
    assert [r["refs"][0]["sha256"] for r in recs] == [hashlib.sha256(x).hexdigest() for x in lines]
    assert (env / "spool" / "r1.jsonl.ingested").exists() and not p.exists()


def test_crlf_and_lf_same_line_same_dedup_key(env):
    lines = good(2)
    p = put(env, lines, eol=b"\n")
    spool.ingest("r1")
    p.write_bytes(b"\r\n".join(lines) + b"\r\n")
    assert spool.ingest("r1").duplicates == 2
    assert len(records(env)) == 2


def test_final_renames_bytes_unchanged_nothing_deleted(env):
    p = put(env, good(2))
    content = p.read_bytes()
    r = spool.ingest("r1", final=True)
    assert r.renamed_to.read_bytes() == content
    assert sorted(x for x in os.listdir(env / "spool") if not x.endswith(".lock")) == ["r1.jsonl.ingested"]


def test_other_run_files_untouched(env):
    put(env, good(1), run="r2")
    p1 = put(env, good(1))
    b = spool_path(env, "r2").read_bytes()
    spool.ingest("r1", final=True)
    assert spool_path(env, "r2").read_bytes() == b and not p1.exists()


def test_rename_never_overwrites(env):
    old = env / "spool" / "r1.jsonl.ingested"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"OLD")
    (env / "spool" / "r1.jsonl.2.ingested").write_bytes(b"OLD2")
    put(env, good(2))
    r = spool.ingest("r1", final=True)
    assert r.renamed_to == env / "spool" / "r1.jsonl.3.ingested"
    assert old.read_bytes() == b"OLD" and (env / "spool" / "r1.jsonl.2.ingested").read_bytes() == b"OLD2"


def test_rename_to_2_when_ingested_exists(env):
    old = env / "spool" / "r1.jsonl.ingested"
    old.parent.mkdir(parents=True)
    old.write_bytes(b"OLD")
    put(env, good(2))
    r = spool.ingest("r1", final=True)
    assert r.renamed_to == env / "spool" / "r1.jsonl.2.ingested"
    assert old.read_bytes() == b"OLD"


def test_reused_run_id_new_content_ingested(env):
    put(env, good(2))
    spool.ingest("r1", final=True)
    put(env, [enc(line_obj(7)), enc(line_obj(8))])  # different content on L1, L2
    r = spool.ingest("r1", final=True)
    assert r.appended == 2 and len(records(env)) == 4
    assert chain.verify("C-1").ok


# ---------------- crash / failure injection ----------------


def test_crash_after_second_append_then_resume(env, monkeypatch):
    lines = good(5)
    p = put(env, lines)
    real = chain._commit_record
    n = {"c": 0}

    def flaky(path, record, *, restamp):
        if n["c"] == 2:
            raise OSError("disk gone")
        n["c"] += 1
        real(path, record, restamp=restamp)

    monkeypatch.setattr(chain, "_commit_record", flaky)
    with pytest.raises(OSError, match="disk gone"):
        spool.ingest("r1", final=True)
    assert p.exists() and not (env / "spool" / "r1.jsonl.ingested").exists()
    assert len(records(env)) == 2 and chain.verify("C-1").ok
    monkeypatch.undo()
    r = spool.ingest("r1", final=True)
    assert r.appended == 3 and r.duplicates == 2
    assert [x["summary"] for x in records(env)] == [f"call {i}" for i in range(1, 6)]
    assert chain.verify("C-1").ok and not p.exists()


def test_crash_at_every_commit_point(env, monkeypatch):
    """Fail at every k-th commit across two cases + platform; rerun converges to exactly-once."""
    base = [
        enc(line_obj(1, case="C-1")),
        enc(line_obj(2, case="C-2")),
        b"{",
        enc(line_obj(4, case="C-1")),
        enc(line_obj(5, case="C-2")),
    ]
    total = 5
    for k in range(total):
        sub = env.parent / f"k{k}"
        (sub / "t-test").mkdir(parents=True)
        monkeypatch.setenv("AIOS_DATA_DIR", str(sub))
        context._reset_for_tests()
        e = sub / "t-test"
        p = put(e, base)
        real = chain._commit_record
        n = {"c": 0}

        def flaky(path, record, *, restamp, real=real, n=n, k=k):
            if n["c"] == k:
                raise OSError("boom")
            n["c"] += 1
            real(path, record, restamp=restamp)

        monkeypatch.setattr(chain, "_commit_record", flaky)
        with pytest.raises(OSError):
            spool.ingest("r1", final=True)
        assert p.exists(), f"renamed after crash at {k}"
        monkeypatch.undo()
        monkeypatch.setenv("AIOS_TENANT", "t-test")
        monkeypatch.setenv("AIOS_DATA_DIR", str(sub))
        context._reset_for_tests()
        r = spool.ingest("r1", final=True)
        assert r.renamed_to is not None
        assert [x["summary"] for x in records(e, "C-1")] == ["call 1", "call 4"]
        assert [x["summary"] for x in records(e, "C-2")] == ["call 2", "call 5"]
        assert len(records(e, "_platform")) == 1
        for c in ("C-1", "C-2", "_platform"):
            assert chain.verify(c).ok


def test_rename_failure_then_retry_no_new_records(env, monkeypatch):
    p = put(env, good(3))

    def boom(*a, **k):
        raise OSError("rename failed")

    monkeypatch.setattr(spool.os, "rename", boom)
    with pytest.raises(OSError):
        spool.ingest("r1", final=True)
    assert p.exists() and len(records(env)) == 3
    monkeypatch.undo()
    r = spool.ingest("r1", final=True)
    assert (r.appended, r.duplicates) == (0, 3) and r.renamed_to.exists()
    assert len(records(env)) == 3


def test_platform_append_failure_blocks_rename(env, monkeypatch):
    p = put(env, [good(1)[0], b"{", good(3)[2]])
    real = chain._append_once_batch

    def fail_platform(case_id, items):
        if case_id == "_platform":
            raise OSError("platform down")
        return real(case_id, items)

    monkeypatch.setattr(chain, "_append_once_batch", fail_platform)
    with pytest.raises(OSError):
        spool.ingest("r1", final=True)
    assert p.exists() and not (env / "spool" / "r1.jsonl.ingested").exists()
    monkeypatch.undo()
    r = spool.ingest("r1", final=True)
    assert r.malformed == 1 and r.renamed_to is not None
    assert len(records(env, "_platform")) == 1 and len(records(env)) == 2


def test_hard_kill_midway_then_resume(env):
    lines = good(6)
    p = put(env, lines)
    ctx = mp.get_context("spawn")
    proc = ctx.Process(target=workers.ingest_then_die, args=(str(env.parent), "r1", 3, True))
    proc.start()
    proc.join(180)
    assert proc.exitcode == 9
    assert p.exists() and len(records(env)) == 3 and chain.verify("C-1").ok
    r = spool.ingest("r1", final=True)
    assert (r.appended, r.duplicates) == (3, 3)
    assert [x["summary"] for x in records(env)] == [f"call {i}" for i in range(1, 7)]
    assert chain.verify("C-1").ok and r.renamed_to.exists()


def test_hard_kill_before_rename_then_resume(env):
    p = put(env, good(3))
    ctx = mp.get_context("spawn")
    proc = ctx.Process(target=workers.die_before_rename, args=(str(env.parent), "r1"))
    proc.start()
    proc.join(180)
    assert proc.exitcode == 9
    assert p.exists() and len(records(env)) == 3
    r = spool.ingest("r1", final=True)
    assert (r.appended, r.duplicates) == (0, 3) and r.renamed_to.exists()
    assert len(records(env)) == 3


def test_windows_permission_error_retry(env, monkeypatch):
    put(env, good(1))
    real = os.rename
    n = {"c": 0}

    def flaky(a, b):
        n["c"] += 1
        if n["c"] < 3:
            raise PermissionError("in use")
        real(a, b)

    monkeypatch.setattr(spool, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(spool.os, "rename", flaky)
    monkeypatch.setattr(
        spool, "time", types.SimpleNamespace(monotonic=time.monotonic, sleep=lambda s: None)
    )
    r = spool.ingest("r1", final=True)
    assert n["c"] == 3 and r.renamed_to.exists()


def test_windows_permission_error_gives_timeout_and_keeps_file(env, monkeypatch):
    p = put(env, good(1))

    def deny(a, b):
        raise PermissionError("in use")

    clock_t = {"t": 0.0}

    def mono():
        clock_t["t"] += 1.0
        return clock_t["t"]

    monkeypatch.setattr(spool, "sys", types.SimpleNamespace(platform="win32"))
    monkeypatch.setattr(spool.os, "rename", deny)
    monkeypatch.setattr(spool, "time", types.SimpleNamespace(monotonic=mono, sleep=lambda s: None))
    with pytest.raises(ToolError) as ei:
        spool.ingest("r1", final=True)
    assert "TIMEOUT" in repr(ei.value) or getattr(ei.value, "code", "") == "TIMEOUT"
    assert p.exists() and len(records(env)) == 1
    monkeypatch.undo()
    assert spool.ingest("r1", final=True).renamed_to.exists()
    assert len(records(env)) == 1


# ---------------- growth detection ----------------


def _grow_once(monkeypatch, path, extra, times=1):
    """After the first batch append (i.e. after the file was read), a hook appends."""
    real = chain._append_once_batch
    state = {"n": 0, "lines": list(extra)}

    def wrapped(case_id, items):
        out = real(case_id, items)
        if state["n"] < times and state["lines"]:
            state["n"] += 1
            with open(path, "ab") as fh:
                fh.write(state["lines"].pop(0) + b"\n")
        return out

    monkeypatch.setattr(chain, "_append_once_batch", wrapped)
    return state


def test_growth_during_nonfinal_ingest(env, monkeypatch):
    lines = good(4)
    p = put(env, lines[:3])
    _grow_once(monkeypatch, p, [lines[3]])
    r = spool.ingest("r1")
    assert r.appended == 3 and p.exists() and r.renamed_to is None
    assert len(records(env)) == 3
    monkeypatch.undo()
    r = spool.ingest("r1")
    assert (r.appended, r.duplicates) == (1, 3)
    assert len(records(env)) == 4


def test_growth_during_final_ingest_reingested_then_renamed(env, monkeypatch):
    lines = good(4)
    p = put(env, lines[:3])
    _grow_once(monkeypatch, p, [lines[3]])
    r = spool.ingest("r1", final=True)
    assert len(records(env)) == 4
    assert [x["summary"] for x in records(env)] == [f"call {i}" for i in range(1, 5)]
    assert r.renamed_to is not None and not p.exists()
    assert r.renamed_to.read_bytes().count(b"\n") == 4
    assert r.appended == 4 and r.duplicates == 0
    assert r.lines == 4
    assert r.appended + r.duplicates + r.malformed == r.lines
    assert chain.verify("C-1").ok


def test_growth_two_rounds_still_ok(env, monkeypatch):
    lines = good(5)
    p = put(env, lines[:3])
    _grow_once(monkeypatch, p, lines[3:], times=2)
    r = spool.ingest("r1", final=True)
    assert len(records(env)) == 5 and r.renamed_to is not None


def test_growth_three_rounds_conflict_no_rename_then_retry(env, monkeypatch):
    lines = good(8)
    p = put(env, lines[:3])
    _grow_once(monkeypatch, p, lines[3:], times=3)
    with pytest.raises(ToolError) as ei:
        spool.ingest("r1", final=True)
    assert "CONFLICT" in repr(ei.value) or getattr(ei.value, "code", "") == "CONFLICT"
    assert p.exists() and not (env / "spool" / "r1.jsonl.ingested").exists()
    got = len(records(env))
    assert got >= 3 and chain.verify("C-1").ok
    # the last-grown line is not on the chain yet; a file is never renamed with un-ingested lines
    monkeypatch.undo()
    r = spool.ingest("r1", final=True)
    assert len(records(env)) == 6 and r.renamed_to is not None
    assert [x["summary"] for x in records(env)] == [f"call {i}" for i in range(1, 7)]


def test_growth_with_partial_line_appended_during_final(env, monkeypatch):
    lines = good(3)
    p = put(env, lines[:2])
    real = chain._append_once_batch
    done = {"x": False}

    def wrapped(case_id, items):
        out = real(case_id, items)
        if not done["x"]:
            done["x"] = True
            with open(p, "ab") as fh:
                fh.write(lines[2][:15])  # hook mid-write
        return out

    monkeypatch.setattr(chain, "_append_once_batch", wrapped)
    r = spool.ingest("r1", final=True)
    # second round sees a non-terminated tail at final=True: reported as truncated, not lost
    assert r.renamed_to is not None
    assert len(records(env)) == 2
    assert [x["data"]["reason"] for x in records(env, "_platform")] == ["truncated"]


# ---------------- concurrency ----------------


def test_two_processes_ingest_300_lines(env):
    lines = good(300)
    p = put(env, lines)
    ctx = mp.get_context("spawn")
    procs = [ctx.Process(target=workers.ingest_final, args=(str(env.parent), "r1")) for _ in range(2)]
    for x in procs:
        x.start()
    for x in procs:
        x.join(180)
    assert [x.exitcode for x in procs] == [0, 0]
    recs = records(env)
    assert [r["summary"] for r in recs] == [f"call {i}" for i in range(1, 301)]
    assert len({r["refs"][0]["id"] for r in recs}) == 300
    assert chain.verify("C-1").ok
    assert not p.exists()
    assert [x for x in os.listdir(env / "spool") if x.endswith(".ingested")] == ["r1.jsonl.ingested"]


def test_ingest_concurrent_with_chain_append_same_case(env):
    lines = good(120)
    put(env, lines)
    ctx = mp.get_context("spawn")
    a = ctx.Process(target=workers.ingest_final, args=(str(env.parent), "r1"))
    b = ctx.Process(target=workers.append_other, args=(str(env.parent), "C-1", 60))
    a.start()
    b.start()
    a.join(180)
    b.join(180)
    assert a.exitcode == 0 and b.exitcode == 0
    recs = records(env)
    assert len(recs) == 180 and chain.verify("C-1").ok
    spooled = [r["summary"] for r in recs if r["refs"]]
    assert spooled == [f"call {i}" for i in range(1, 121)]
    assert spool.ingest("r1", final=True).appended == 0
    assert len(records(env)) == 180


# ---------------- chain regression ----------------


def test_chain_append_unchanged_behaviour(env):
    a = {"type": "service", "id": "s"}
    ids = [chain.append("K-1", "decision", a, f"s{i}", {"i": i}) for i in range(5)]
    recs = records(env, "K-1")
    assert [r["record_id"] for r in recs] == ids
    assert recs[0]["prev_hash"] == "0" * 64
    for prev, cur in itertools.pairwise(recs):
        assert cur["prev_hash"] == prev["hash"]
    for r in recs:
        r.pop("hash")
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", r["ts"])
    assert chain.verify("K-1").ok


def test_chain_append_invalid_input_creates_nothing(env):
    a = {"type": "service", "id": "s"}
    with pytest.raises(ValueError):
        chain.append("../x", "decision", a, "s")
    with pytest.raises(ValueError):
        chain.append("K-2", "decision", a, "s", {"_masked": 1})
    with pytest.raises(ValueError):
        chain.append("K-2", "nonsense-kind-" + "x" * 100, a, "s" * 600)
    deep: dict = {}
    cur = deep
    for _ in range(3000):
        cur["a"] = {}
        cur = cur["a"]
    with pytest.raises(ValueError):
        chain.append("K-2", "decision", a, "s", deep)
    assert not (env / "evidence").exists() or not list((env / "evidence").glob("K-2*"))
    assert not (env / "evidence").exists() or not list((env / "evidence").glob("*x*"))


def test_chain_append_corrupt_tail_raises_chainbroken(env):
    a = {"type": "service", "id": "s"}
    chain.append("K-3", "decision", a, "one")
    p = env / "evidence" / "K-3.jsonl"
    with open(p, "ab") as fh:
        fh.write(b'{"half')
    before = p.read_bytes()
    with pytest.raises(chain.ChainBroken):
        chain.append("K-3", "decision", a, "two")
    assert p.read_bytes() == before


def test_batch_path_chain_on_corrupt_tail_refuses(env):
    put(env, good(2))
    spool.ingest("r1")
    p = env / "evidence" / "C-1.jsonl"
    with open(p, "ab") as fh:
        fh.write(b'{"half')
    put(env, good(3))
    with pytest.raises(chain.ChainBroken):
        spool.ingest("r1", final=True)
    assert spool_path(env).exists()


def test_mixed_batch_and_append_verifies(env):
    a = {"type": "service", "id": "s"}
    chain.append("C-1", "decision", a, "pre")
    put(env, good(3))
    spool.ingest("r1")
    chain.append("C-1", "decision", a, "post")
    assert chain.verify("C-1").ok and len(records(env)) == 5


def test_public_surface_unchanged():
    assert set(spool.__all__) == {"IngestResult", "ingest"}
    assert "_append_once_batch" not in chain.__all__
    res = spool.IngestResult(run_id="x")
    with pytest.raises((AttributeError, TypeError)):
        res.appended = 3  # frozen


def test_ingest_result_identity_across_reruns(env):
    put(env, [good(1)[0], b"{", good(3)[2], b"[]"])
    for final in (False, False, True, True):
        r = spool.ingest("r1", final=final)
        if r.lines:
            assert r.appended + r.duplicates + r.malformed == r.lines


def test_tenant_only_from_context(env, monkeypatch):
    put(env, [enc(line_obj(1, tenant_id="t-other"))])
    r = spool.ingest("r1", final=True)
    assert r.malformed == 1 and r.appended == 0
    assert not (env.parent / "t-other").exists()


@pytest.mark.parametrize("case", ["CON", "NUL", "trailing."])
def test_reserved_device_case_ids_do_not_silently_lose_evidence(env, case):
    """Windows device names / trailing dots: append must either refuse or really persist."""
    a = {"type": "service", "id": "s"}
    try:
        chain.append(case, "decision", a, "x")
    except Exception:  # noqa: BLE001 - refusing is acceptable
        return
    assert chain.verify(case).ok
    assert len(chain.read(case)) == 1


# ---------------- real hooks ----------------


def test_real_hook_output_ingests(tmp_path, monkeypatch):
    proj = tmp_path / "proj"
    (proj / "config" / "agents").mkdir(parents=True)
    shutil.copytree(REPO / ".claude" / "hooks", proj / ".claude" / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(REPO / "config" / "agents" / "roster.yaml", proj / "config" / "agents" / "roster.yaml")
    base = {
        **os.environ,
        "CLAUDE_PROJECT_DIR": str(proj),
        "AIOS_MODE": "runtime",
        "AIOS_TENANT": "t-test",
        "AIOS_RUN_ID": "r1",
        "AIOS_CASE_ID": "C-1",
        "AIOS_DATA_DIR": str(proj / "var"),
        "PYTHONIOENCODING": "utf-8",
    }
    post = {
        "tool_name": "mcp__erp__read_customer",
        "tool_use_id": "tu1",
        "tool_input": {"case_id": "C-1", "備註": "中文內容"},
        "tool_response": {"名稱": "台灣製造"},
        "session_id": "s9",
    }
    pre = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "session_id": "s9", "agent_type": "order-agent"}
    hooks = proj / ".claude" / "hooks"
    p1 = subprocess.run(
        [sys.executable, str(hooks / "posttool_trace.py")],
        input=json.dumps(post, ensure_ascii=False).encode("utf-8"),
        env=base, capture_output=True, timeout=120, check=False,
    )  # fmt: skip
    p2 = subprocess.run(
        [sys.executable, str(hooks / "pretool_guard.py")],
        input=json.dumps(pre).encode("utf-8"),
        env=base, capture_output=True, timeout=120, check=False,
    )  # fmt: skip
    assert p1.returncode == 0 and p2.returncode == 2, (p1.stderr, p2.stderr)
    assert (proj / "var" / "t-test" / "spool" / "r1.jsonl").exists()
    monkeypatch.setenv("AIOS_TENANT", "t-test")
    monkeypatch.setenv("AIOS_DATA_DIR", str(proj / "var"))
    monkeypatch.setenv("AIOS_RUN_ID", "r1")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    try:
        r = spool.ingest("r1", final=True)
        assert (r.lines, r.appended, r.malformed) == (2, 2, 0)
        recs = chain.read("C-1")
        recs_raw = (proj / "var" / "t-test" / "evidence" / "C-1.jsonl").read_text(encoding="utf-8")
        assert [json.loads(x)["kind"] for x in recs_raw.splitlines()] == ["tool_call", "guard_denial"]
        assert chain.verify("C-1").ok
        assert recs is not None
        for line in recs_raw.splitlines():
            ts = json.loads(line)["ts"]
            datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S.%fZ")
    finally:
        context._reset_for_tests()
