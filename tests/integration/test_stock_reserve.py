"""stock.reserve (XAIOS-144, D2-2): reserve the full ordered quantity when credit is released and stock suffices.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fake_agent import BOSS, FakeAgent

PRODUCT, QTY = "P-CN-0401", 20000  # seed: on hand 50,000, reserved 5,000


def _released_order(a: FakeAgent, case_id: str) -> Any:
    async def run() -> tuple[str, dict[str, Any]]:
        order_id = await a.to_order(case_id, 10.0)
        credit = await a.credit_submit(case_id, order_id, "release", "Within the limit and nothing overdue.")
        assert (await a.credit_execute(credit["action_id"]))["state"] == "verified"
        await a.credit_done(case_id, credit, "release")
        return order_id, await a.order_of(order_id)

    return run()


def test_stock_reserve_reduces_available(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", QTY, "eom30")
    agent.reset_erp()
    case_id = agent.create_case("stock reserve")

    async def script(a: FakeAgent) -> dict[str, Any]:
        order_id, order = await _released_order(a, case_id)
        assert order["credit_status"] == "released"
        before = a.stock_of(PRODUCT)
        reserved = await a.reserve_stock(case_id, order_id, [{"product_id": PRODUCT, "qty": QTY}])
        return {"order_id": order_id, "before": before, "reserved": reserved}

    out = agent.run(script)
    assert (out["before"]["reserved"], out["before"]["available"]) == (5000, 45000)
    assert out["reserved"]["executed"]["state"] == "verified"
    stock = agent.stock_of(PRODUCT)
    assert (stock["on_hand"], stock["reserved"], stock["available"]) == (50000, 25000, 25000)
    assert [(r["order_id"], r["qty"]) for r in stock["reservations"]] == [(out["order_id"], QTY)]


def test_fulfillment_skipped_when_no_shortage(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", QTY, "eom30")
    agent.reset_erp()
    case_id = agent.create_case("fulfillment skipped")

    async def script(a: FakeAgent) -> dict[str, Any]:
        order_id, _ = await _released_order(a, case_id)
        reserved = await a.reserve_stock(case_id, order_id, [{"product_id": PRODUCT, "qty": QTY}])
        availability, shortage = reserved["step"], reserved["simulated"]["derived"]["shortage_qty"]
        assert float(shortage) == 0
        await a.patch_facts(case_id, {"availability": {"reserved_qty": QTY, "shortage_qty": float(shortage), "promised_date": "2026-12-20"}})
        current = await a.step_of(case_id, "availability")
        await a.write("tracker", "transition_item", "o2c-fulfillment", item_id=availability["id"], to_status="done",
                      expected_version=current["version"], note="reserved in full, no shortage")
        fulfillment = await a.open_step(case_id, "fulfillment")
        skipped = (await a.write("tracker", "transition_item", BOSS, item_id=fulfillment["id"], to_status="cancelled",
                                 expected_version=fulfillment["version"], outcome="skipped",
                                 note="availability.shortage_qty is 0"))["item"]
        shipment = await a.open_step(case_id, "shipment")  # refused unless fulfillment counts as satisfied
        return {"skipped": skipped, "shipment": shipment}

    out = agent.run(script)
    assert (out["skipped"]["status"], out["skipped"]["outcome"]) == ("cancelled", "skipped")
    assert out["shipment"]["status"] == "ready"
