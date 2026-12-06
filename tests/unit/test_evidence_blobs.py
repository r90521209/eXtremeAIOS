"""aios.evidence.chain: large data stored as blobs (XAIOS-37)."""

from __future__ import annotations

import hashlib
import json

import pytest
from aios.common.ids import canonical_json
from aios.evidence import chain
from aios.evidence.chain import ChainBroken, append, verify

ACTOR = {"type": "agent", "id": "a1"}


def _records(env, case="C-1"):
    path = env / "evidence" / f"{case}.jsonl"
    return [json.loads(line) for line in path.read_bytes().split(b"\n")[:-1]]


def _sized(size: int, **extra) -> dict:
    """A data dict whose canonical JSON is exactly ``size`` bytes."""
    base = len(canonical_json({"p": "", **extra}).encode("utf-8"))
    data = {"p": "x" * (size - base), **extra}
    assert len(canonical_json(data).encode("utf-8")) == size
    return data


def _blobs(env):
    return sorted(p for p in (env / "evidence" / "blobs").iterdir())


def test_exactly_8192_bytes_stays_inline(evidence_env):
    data = _sized(8192)
    append("C-1", "decision", ACTOR, "s", data=data)
    assert _records(evidence_env)[0]["data"] == data
    assert not (evidence_env / "evidence" / "blobs").exists()


def test_8193_bytes_becomes_blob(evidence_env):
    data = _sized(8193)
    append("C-1", "decision", ACTOR, "s", data=data)
    body = canonical_json(data).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    assert _records(evidence_env)[0]["data"] == {"_blob": {"sha256": digest, "size": 8193}}
    assert (evidence_env / "evidence" / "blobs" / digest).read_bytes() == body
    assert [p.name for p in _blobs(evidence_env)] == [digest]  # no temp files left
    assert verify("C-1").ok


def test_multibyte_counts_bytes_not_characters(evidence_env):
    data = {"p": "中" * 3000}  # 3000 characters, 9000+ bytes
    append("C-1", "decision", ACTOR, "s", data=data)
    assert "_blob" in _records(evidence_env)[0]["data"]


def test_masked_goes_inside_blob_object_and_blob_content_is_masked(evidence_env):
    data = _sized(9000, token="secret-value")
    append("C-1", "decision", ACTOR, "s", data=data)
    rec = _records(evidence_env)[0]["data"]
    assert set(rec) == {"_blob", "_masked"}
    assert rec["_masked"] == ["token"]
    content = (evidence_env / "evidence" / "blobs" / rec["_blob"]["sha256"]).read_bytes()
    assert b"secret-value" not in content and b"[MASKED]" in content
    assert verify("C-1").ok


def test_same_content_is_deduplicated(evidence_env):
    data = _sized(9000)
    append("C-1", "decision", ACTOR, "s", data=data)
    blob = _blobs(evidence_env)[0]
    mtime = blob.stat().st_mtime_ns
    append("C-2", "decision", ACTOR, "s", data=data)
    assert _blobs(evidence_env) == [blob]
    assert blob.stat().st_mtime_ns == mtime
    assert verify("C-1").ok and verify("C-2").ok


def test_existing_blob_with_wrong_content_raises_and_is_not_overwritten(evidence_env):
    data = _sized(9000)
    digest = hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()
    blobs = evidence_env / "evidence" / "blobs"
    blobs.mkdir(parents=True)
    (blobs / digest).write_bytes(b"tampered")
    with pytest.raises(ChainBroken):
        append("C-1", "decision", ACTOR, "s", data=data)
    assert (blobs / digest).read_bytes() == b"tampered"
    assert not (evidence_env / "evidence" / "C-1.jsonl").exists()


def test_blob_is_written_before_the_chain_line(evidence_env, monkeypatch):
    seen = {}
    real = chain._write_blob

    def spy(content, digest):
        seen["chain_exists"] = (evidence_env / "evidence" / "C-1.jsonl").exists()
        real(content, digest)

    monkeypatch.setattr(chain, "_write_blob", spy)
    append("C-1", "decision", ACTOR, "s", data=_sized(9000))
    assert seen == {"chain_exists": False}


def test_failure_before_chain_write_leaves_only_an_orphan_blob(evidence_env, monkeypatch):
    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(chain, "_tail_hash", boom)
    (evidence_env / "evidence").mkdir(parents=True)
    (evidence_env / "evidence" / "C-1.jsonl").write_bytes(b"")
    with pytest.raises(OSError):
        append("C-1", "decision", ACTOR, "s", data=_sized(9000))
    assert len(_blobs(evidence_env)) == 1
    assert (evidence_env / "evidence" / "C-1.jsonl").read_bytes() == b""


def test_temp_file_removed_when_write_fails(evidence_env, monkeypatch):
    def boom(_fd):
        raise OSError("fsync failed")

    monkeypatch.setattr(chain.os, "fsync", boom)
    with pytest.raises(OSError):
        append("C-1", "decision", ACTOR, "s", data=_sized(9000))
    assert _blobs(evidence_env) == []


def test_verify_reports_blob_mismatch(evidence_env):
    append("C-1", "decision", ACTOR, "a")
    append("C-1", "decision", ACTOR, "b", data=_sized(9000))
    blob = _blobs(evidence_env)[0]
    raw = bytearray(blob.read_bytes())
    raw[0] ^= 1
    blob.write_bytes(bytes(raw))
    result = verify("C-1")
    assert (result.ok, result.break_line, result.reason) == (False, 2, "blob_mismatch")
    assert result.records == 1


def test_verify_reports_blob_missing(evidence_env):
    append("C-1", "decision", ACTOR, "b", data=_sized(9000))
    _blobs(evidence_env)[0].unlink()
    result = verify("C-1")
    assert (result.ok, result.break_line, result.reason) == (False, 1, "blob_missing")


def test_verify_reports_blob_with_wrong_size(evidence_env):
    append("C-1", "decision", ACTOR, "b", data=_sized(9000))
    blob = _blobs(evidence_env)[0]
    blob.write_bytes(blob.read_bytes() + b"x")
    assert verify("C-1").reason == "blob_mismatch"


def test_inline_data_with_unrelated_keys_is_not_treated_as_blob(evidence_env):
    append("C-1", "decision", ACTOR, "s", data={"nested": {"_blob": 1}, "other": 2})
    assert verify("C-1").ok
