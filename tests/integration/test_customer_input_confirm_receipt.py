"""Customer confirms receipt (XAIOS-152, D2-3b): evidence, delivery.confirmed event and a delivered shipment.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from fake_agent import FakeAgent, tool

PRODUCT, QTY = "P-CN-0401", 20000
ADDRESS = "台北市內湖區瑞光路100號"


def test_confirm_receipt_records_source_and_delivers(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", QTY, "eom30")
    agent.reset_erp()
    case_id = agent.create_case("confirm receipt")

    async def script(a: FakeAgent) -> dict[str, Any]:
        order_id = await a.to_order(case_id, 10.0)
        credit = await a.credit_submit(case_id, order_id, "release", "Within the limit and nothing overdue.")
        assert (await a.credit_execute(credit["action_id"]))["state"] == "verified"
        await a.credit_done(case_id, credit, "release")
        lines = [{"product_id": PRODUCT, "qty": QTY}]
        assert (await a.reserve_stock(case_id, order_id, lines))["executed"]["state"] == "verified"
        await a.release_shipment(case_id, order_id, lines, ADDRESS, QTY)
        return {"shipment": (await a.shipments_of(order_id))[0]}

    shipment = agent.run(script)["shipment"]
    assert shipment["status"] == "released"
    done = tool(
        agent.env, "demo", "customer-input", "confirm-receipt",
        "--shipment", shipment["id"], "--operator", "demo-operator", "--transaction-id", "T-RECEIPT-1",
    )
    assert done.returncode == 0, done.stderr

    async def read(a: FakeAgent) -> list[dict[str, Any]]:
        return (await a.evidence(case_id))[0]

    inputs = [r for r in agent.run(read) if r["kind"] == "external_input"]
    receipt = [r for r in inputs if r["data"]["untrusted"].get("type") == "confirm_receipt"]
    assert len(receipt) == 1
    assert receipt[0]["data"]["untrusted"]["source_type"] == "demo_operator"
    assert receipt[0]["data"]["untrusted"]["transaction_id"] == "T-RECEIPT-1"
    assert receipt[0]["data"]["untrusted"]["fields"] == {"shipment_id": shipment["id"]}

    database = agent.data_root / "demo-tw-mfg" / "erp.sqlite"
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as con:
        events = con.execute("SELECT related_document_id, source FROM events WHERE type = 'delivery.confirmed'").fetchall()
        row = con.execute("SELECT status, delivered_at FROM shipments WHERE id = ?", (shipment["id"],)).fetchone()
    assert len(events) == 1 and events[0][0] == shipment["id"]
    source = json.loads(events[0][1])
    assert source["type"] == "demo_operator" and source["transaction_id"] == "T-RECEIPT-1"
    assert row[0] == "delivered" and row[1]
