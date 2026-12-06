"""aios.evidence.chain.read (XAIOS-37)."""

from __future__ import annotations

import pytest
from aios.evidence.chain import ChainBroken, append, read

ACTOR = {"type": "agent", "id": "a1"}


@pytest.fixture
def chain_of_six(evidence_env):
    spec = [
        ("decision", "S1"), ("tool_call", "S1"), ("decision", "S2"),
        ("approval", None), ("tool_call", "S2"), ("decision", "S1"),
    ]  # fmt: skip
    for i, (kind, step) in enumerate(spec):
        append("C-1", kind, ACTOR, f"r{i}", step_id=step)
    return evidence_env


def _summaries(records):
    return [r["summary"] for r in records]


def test_no_filters_returns_all_oldest_first(chain_of_six):
    assert _summaries(read("C-1")) == [f"r{i}" for i in range(6)]
    assert all(isinstance(r, dict) for r in read("C-1"))


def test_missing_file_returns_empty_list(evidence_env):
    assert read("C-9") == []


def test_kinds_any_match(chain_of_six):
    assert _summaries(read("C-1", kinds=["approval", "tool_call"])) == ["r1", "r3", "r4"]


def test_step_id_exact(chain_of_six):
    assert _summaries(read("C-1", step_id="S1")) == ["r0", "r1", "r5"]
    assert read("C-1", step_id="S") == []


def test_filters_are_anded(chain_of_six):
    assert _summaries(read("C-1", kinds=["decision"], step_id="S1")) == ["r0", "r5"]


def test_limit_returns_latest_n_oldest_first(chain_of_six):
    assert _summaries(read("C-1", limit=2)) == ["r4", "r5"]
    assert _summaries(read("C-1", kinds=["decision"], limit=2)) == ["r2", "r5"]
    assert _summaries(read("C-1", limit=100)) == [f"r{i}" for i in range(6)]


@pytest.mark.parametrize("limit", [0, -1])
def test_non_positive_limit_raises(chain_of_six, limit):
    with pytest.raises(ValueError):
        read("C-1", limit=limit)


def test_unknown_kind_raises(chain_of_six):
    with pytest.raises(ValueError):
        read("C-1", kinds=["decision", "nope"])


def test_invalid_arguments_raise_even_without_file(evidence_env):
    with pytest.raises(ValueError):
        read("C-9", limit=0)
    with pytest.raises(ValueError):
        read("C-9", kinds=["nope"])
    with pytest.raises(ValueError):
        read("bad/id")


def test_unparsable_line_raises_chain_broken_even_if_filtered_out(chain_of_six):
    path = chain_of_six / "evidence" / "C-1.jsonl"
    lines = path.read_bytes().split(b"\n")
    lines[1] = b"{not json"
    path.write_bytes(b"\n".join(lines))
    with pytest.raises(ChainBroken):
        read("C-1", kinds=["approval"])


def test_unterminated_last_line_raises(chain_of_six):
    path = chain_of_six / "evidence" / "C-1.jsonl"
    path.write_bytes(path.read_bytes()[:-1])
    with pytest.raises(ChainBroken):
        read("C-1")


def test_blobs_are_not_expanded_and_chain_is_not_verified(evidence_env):
    append("C-1", "decision", ACTOR, "big", data={"p": "x" * 9000})
    for blob in (evidence_env / "evidence" / "blobs").iterdir():
        blob.unlink()
    (record,) = read("C-1")
    assert set(record["data"]) == {"_blob"}


def test_tampered_hash_still_readable(chain_of_six):
    path = chain_of_six / "evidence" / "C-1.jsonl"
    path.write_bytes(path.read_bytes().replace(b"r0", b"rX", 1))
    assert _summaries(read("C-1"))[0] == "rX"
