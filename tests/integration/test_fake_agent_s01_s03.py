"""XAIOS-271: scripted O2C scenarios S01 (with contract) and S03 (with production), run to a closed case.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from d2_flows import S01_STEPS, run_s01_contract, run_s03, scenario


def steps_in(out: dict[str, Any], status: str) -> set[str]:
    return {sid for sid, step in out["steps"].items() if step["status"] == status}


def assert_evidence_complete(out: dict[str, Any]) -> None:
    gaps = {sid: sorted({m["rule"] for m in r["missing"]}) for sid, r in out["complete"].items()}
    assert gaps == {sid: [] for sid in S01_STEPS}, out["complete"]
    assert out["chain"]["ok"] is True, out["chain"]


def test_ac1_s01_with_contract_runs_to_closed(tmp_path: Path) -> None:
    expect = scenario("S01_happy_path")["expect"]
    out = run_s01_contract(tmp_path)
    assert out["closed"]["status"] == expect["case_status"]
    assert steps_in(out, "done") == set(expect["steps_done"])
    assert steps_in(out, "cancelled") == set(expect["steps_skipped"])
    assert {out["steps"][sid]["outcome"] for sid in expect["steps_skipped"]} == {"skipped"}
    assert sorted(out["approvals"]) == sorted(expect["approvals_requested_for"])
    contract, invoice = out["contract"], out["invoice"]
    assert (contract["status"], contract["quote_id"]) == ("signed", out["quote"]["id"])
    assert out["order"]["source_document_id"] == contract["id"]
    assert invoice["total_twd"] == 20000 * 10.5 * 1.05
    assert [item["open_twd"] for item in out["ar"]] == [0]
    revenue = [(row[3], row[4]) for row in out["gl"] if row[2] == "4101" and row[5] == invoice["id"]]
    assert revenue == [(0, invoice["subtotal_twd"])]
    assert out["woken"] == [None, "event_arrived"]
    assert_evidence_complete(out)


def test_ac2_s03_shortage_is_produced_and_runs_to_closed(tmp_path: Path) -> None:
    expect = scenario("S03_stock_shortage_triggers_production")["expect"]
    out = run_s03(tmp_path)
    assert out["closed"]["status"] == expect["case_status"]
    assert set(expect["steps_done"]) <= steps_in(out, "done")
    assert steps_in(out, "cancelled") == {"contract"} and out["steps"]["contract"]["outcome"] == "skipped"
    production = out["production"]
    assert out["work_orders"] == [(production["id"],)]
    assert (production["status"], production["order_id"]) == ("completed", out["order"]["id"])
    assert production["lines"] == [{"product_id": "P-SW-1201", "qty": 30000}]
    assert out["shipment"]["lines"] == [{"product_id": "P-SW-1201", "qty": 30000}]
    completed, left = out["stock_completed"], out["stock"]
    assert (completed["on_hand"], completed["reserved"]) == (30000, 30000)
    assert (left["on_hand"], left["reserved"]) == (0, 0)
    assert out["reservations"] == []
    assert out["woken"] == [None, "event_arrived"]
    assert_evidence_complete(out)
