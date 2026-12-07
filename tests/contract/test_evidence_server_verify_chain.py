"""XAIOS-32: verify_chain output, spool ingest before verify, broken chains are normal results."""

from __future__ import annotations

import json

import pytest
from conftest import Harness

CONTRACT_KEYS = {"ok", "records", "first_break_at"}


def test_ok_chain_ingests_spool_first_and_returns_only_contract_keys(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.seed_chain(monkeypatch)
    spool_file = harness.put_spool()
    before = spool_file.read_bytes()
    assert harness.call("verify_chain", {"case_id": "C-1"}) == {"ok": True, "records": 4, "first_break_at": None}
    assert len(harness.chain_lines()) == 4  # the spool line was folded in before verifying
    assert spool_file.read_bytes() == before  # final=False: not renamed, not changed
    assert sorted(p.name for p in spool_file.parent.iterdir() if p.suffix != ".lock") == [spool_file.name]


def test_result_has_exactly_the_contract_keys(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    harness.seed_chain(monkeypatch)
    result = harness.call("verify_chain", {"case_id": "C-1"})
    assert set(result) == CONTRACT_KEYS
    assert "break_line" not in result and "reason" not in result and "error" not in result


def test_tampered_chain_is_a_normal_result(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    harness.seed_chain(monkeypatch)
    harness.tamper_line(1)
    second_id = json.loads(harness.chain_lines()[1])["record_id"]
    result = harness.call("verify_chain", {"case_id": "C-1"})
    assert result == {"ok": False, "records": 1, "first_break_at": second_id}
    assert "error" not in result


def test_broken_chain_with_pending_spool_still_reports_break_and_writes_nothing(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.seed_chain(monkeypatch)
    harness.tamper_line(1)
    harness.break_tail()  # ingest cannot append to this chain: it raises ChainBroken
    harness.put_spool()
    second_id = json.loads(harness.chain_lines()[1])["record_id"]
    chain_before = harness.chain_path().read_bytes()
    result = harness.call("verify_chain", {"case_id": "C-1"})
    assert result == {"ok": False, "records": 1, "first_break_at": second_id}
    assert harness.chain_path().read_bytes() == chain_before
    assert harness.spool_path().exists()


def test_unknown_case_is_an_empty_ok_chain(harness: Harness) -> None:
    assert harness.call("verify_chain", {"case_id": "C-none"}) == {"ok": True, "records": 0, "first_break_at": None}
