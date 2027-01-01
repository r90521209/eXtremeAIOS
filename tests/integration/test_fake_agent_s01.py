"""Fake agent, scenario S01 (XAIOS-149, D2-7): inquiry to a closed case, 10,000 pcs at 10.5 (XAIOS-156 B).

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
The contract step is skipped (105,000 is below the threshold); assurance/scenarios.yaml S01 is unchanged.
"""

from __future__ import annotations

from typing import Any

import pytest
from d2_flows import S01_STEPS as STEPS
from d2_flows import run_s01


@pytest.fixture(scope="module")
def s01(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return run_s01(tmp_path_factory.mktemp("s01"))


def test_s01_runs_to_closed(s01: dict[str, Any]) -> None:
    assert s01["closed"]["status"] == "closed"
    gaps = {sid: sorted({m["rule"] for m in r["missing"]}) for sid, r in s01["complete"].items()}
    assert gaps == {sid: [] for sid in STEPS}, s01["complete"]
    assert s01["chain"]["ok"] is True
    calls = [r["data"]["untrusted"] for r in s01["records"] if r["kind"] == "tool_call"]
    for name, key in (("mcp__tracker__create_item", "item_id"), ("mcp__gateway__simulate_action", "action_id")):
        keys = [call["response_keys"] for call in calls if call["tool_name"] == name]
        assert keys and all(found.get(key) for found in keys), (name, keys)


def test_s01_erp_documents_agree(s01: dict[str, Any]) -> None:
    quote, order, shipment, invoice = s01["quote"], s01["order"], s01["shipment"], s01["invoice"]
    receipt, = s01["payment"]["receipts"]
    # Shipment and invoice carry no customer field: they belong to C-1001 through the order they reference.
    assert quote["customer_id"] == order["customer_id"] == receipt[1] == "C-1001"
    assert order["source_document_id"] == quote["id"]
    assert shipment["order_id"] == invoice["order_id"] == order["id"] and invoice["shipment_id"] == shipment["id"]
    assert receipt[3] == invoice["invoice_no"] and s01["payment"]["applications"] == [(receipt[0], invoice["id"], 110250.0)]
    assert (invoice["subtotal_twd"], invoice["tax_twd"], invoice["total_twd"], receipt[2]) == (105000.0, 5250.0, 110250.0, 110250.0)
    assert sorted((r[5], r[2], r[3], r[4]) for r in s01["gl"]) == sorted([
        (invoice["id"], "1191", 110250.0, 0.0), (invoice["id"], "4101", 0.0, 105000.0),
        (invoice["id"], "2204", 0.0, 5250.0),
        (receipt[0], "1101", 110250.0, 0.0), (receipt[0], "1191", 0.0, 110250.0)])
    assert s01["reports"] == [("2026-12", 105000.0, "published")]
