"""XAIOS-167 (D1-2): the real agent handles S01 from the inquiry to the sales order.

One test per acceptance criterion (D45). They only read the data directory of one recorded real
run (``pytest tests/real_agent --real-run-dir <run set dir>``, written by ``run_s01_real.py``), so
they cost nothing and can be repeated; without the option they are skipped (CI always skips).

AC1 is about the state after run 1, but the data has moved on through run 2, so it uses what run 1
itself left: its record.json and ``run1-state.json`` (the tracker view and the quotations that the
runner read right after run 1 and before the customer's acceptance).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from real_reader import CUSTOMER, PRODUCT, QTY, final_state
from status_rows import row

pytestmark = pytest.mark.real_agent

REPO = Path(__file__).resolve().parents[2]
STATUS_MD = REPO / "backlog" / "STATUS.md"
STATUS_HEADING = "D1 真實代理執行紀錄"
RECORD_KEYS = ("num_turns", "total_cost_usd", "guard_denials", "adjustments")


@pytest.fixture(scope="module")
def runset(real_run_dir: Path) -> dict[str, Any]:
    data = json.loads((real_run_dir / "runset.json").read_text(encoding="utf-8"))
    data["run1_state"] = json.loads(
        (real_run_dir / "run1-state.json").read_text(encoding="utf-8")
    )
    data["record_data"] = [
        json.loads(Path(p).read_text(encoding="utf-8")) for p in data["records"]
    ]
    return data


@pytest.fixture(scope="module")
def after(
    runset: dict[str, Any], tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Any]:
    scratch = tmp_path_factory.mktemp("reader")
    return final_state(Path(runset["data_dir"]), scratch, runset["case_id"])


def _steps(case: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {s["step_id"]: s for s in case["steps"]}


def test_ac1_agent_quotes_and_waits_for_customer(runset: dict[str, Any]) -> None:
    first = runset["record_data"][0]
    assert first["wake_reason"] == "new_case" and first["outcome"] == "waiting", first
    state = runset["run1_state"]
    quote = _steps(state["case"])["quote"]
    assert (
        quote["status"] == "waiting" and "customer.accepted_quote" in quote["wake_on"]
    ), quote
    assert [q["status"] for q in state["quotations"]] == ["issued"], state["quotations"]
    assert state["case"]["open_exceptions"] == []


def test_ac2_after_acceptance_agent_creates_order(
    runset: dict[str, Any], after: dict[str, Any]
) -> None:
    assert runset["record_data"][1]["wake_reason"] == "event_arrived"
    case = after["case"]
    steps = _steps(case)
    assert steps["quote"]["status"] == "done" and steps["order"]["status"] == "done", (
        steps
    )
    assert (
        steps["contract"]["status"] == "cancelled"
        and steps["contract"]["outcome"] == "skipped"
    ), steps["contract"]
    [quotation] = after["quotations"]
    [order] = after["orders"]
    assert order["source_document_id"] == quotation["id"]
    # The case is still open: D1 checks the agent up to the order. A real orchestrator does not
    # stop there by itself (run 2 went on into credit_check and availability), so the steps after
    # the order are not asserted here (lead decision, XAIOS-167 comment; out of D1 scope).
    assert case["case"]["status"] == "open"


def test_ac3_price_and_address_come_from_erp(after: dict[str, Any]) -> None:
    listed = after["price"]["unit_price"]
    [quotation] = after["quotations"]
    assert [
        (ln["product_id"], ln["qty"], ln["unit_price"]) for ln in quotation["lines"]
    ] == [(PRODUCT, QTY, listed)]
    [order] = after["orders"]
    assert [
        (ln["product_id"], ln["qty"], ln["unit_price"]) for ln in order["lines"]
    ] == [(PRODUCT, QTY, listed)]
    assert (
        quotation["customer_id"]
        == order["customer_id"]
        == CUSTOMER
        == after["customer"]["id"]
    )
    address = after["customer"]["registered_address"]
    address = address["untrusted"] if isinstance(address, dict) else address
    # A sales order carries no ship-to column (only a shipment does, and shipping is after this
    # story): any address-like field the order document does have must be the registered address.
    shown = [v for k, v in order.items() if "address" in k or "ship" in k]
    assert after["customer"]["registered_address"], (
        "the seeded customer must have a registered address"
    )
    assert all(
        (v["untrusted"] if isinstance(v, dict) else v) == address for v in shown
    ), (shown, address)


def test_ac4_evidence_complete_and_chain_verifies(after: dict[str, Any]) -> None:
    assert {
        sid: r for sid, r in after["complete"].items() if not r["complete"]
    } == {}, after["complete"]
    assert sorted(after["complete"]) == ["contract", "inquiry", "order", "quote"]
    assert after["chain"]["ok"] is True, after["chain"]


def test_ac5_run_numbers_recorded_in_status_md(runset: dict[str, Any]) -> None:
    text = STATUS_MD.read_text(encoding="utf-8")
    assert STATUS_HEADING in text, "backlog/STATUS.md has no D1 real run section"
    section = text.split(STATUS_HEADING, 1)[1]
    assert "調整與原因" in section
    for record in runset["record_data"]:
        assert all(key in record and record[key] is not None for key in RECORD_KEYS), (
            record
        )
        assert row(record) in section, (
            f"STATUS.md has no row for {record['run_id']}: {row(record)}"
        )
