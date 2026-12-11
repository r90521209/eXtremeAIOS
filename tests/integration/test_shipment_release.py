"""shipment.release (XAIOS-145, D2-3): release a shipment to the customer's registered address.

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fake_agent import FakeAgent

PRODUCT, QTY = "P-CN-0401", 20000  # seed: on hand 30,000, reserved 5,000
ADDRESS = "台北市內湖區瑞光路100號"
FOREIGN = "高雄市某路1號"


def _scenario(tmp_path: Path, ship_to: str) -> tuple[FakeAgent, dict[str, Any]]:
    agent = FakeAgent(tmp_path).for_customer("C-1001", QTY, "eom30")
    agent.reset_erp()
    case_id = agent.create_case("shipment release")

    async def script(a: FakeAgent) -> dict[str, Any]:
        order_id = await a.to_order(case_id, 10.0)
        credit = await a.credit_submit(case_id, order_id, "release", "Within the limit and nothing overdue.")
        assert (await a.credit_execute(credit["action_id"]))["state"] == "verified"
        await a.credit_done(case_id, credit, "release")
        lines = [{"product_id": PRODUCT, "qty": QTY}]
        assert (await a.reserve_stock(case_id, order_id, lines))["executed"]["state"] == "verified"
        before = a.stock_of(PRODUCT)
        shipped = await a.release_shipment(case_id, order_id, lines, ship_to, QTY)
        return {"order_id": order_id, "before": before, "shipped": shipped, "shipments": await a.shipments_of(order_id)}

    return agent, agent.run(script)


def test_shipment_release_creates_released_shipment(tmp_path: Path) -> None:
    agent, out = _scenario(tmp_path, ADDRESS)
    assert out["shipped"]["simulated"]["approval_required"] is False
    assert out["shipped"]["executed"]["state"] == "verified"
    assert [(s["status"], s["ship_to"]) for s in out["shipments"]] == [("released", ADDRESS)]
    before, after = out["before"], agent.stock_of(PRODUCT)
    assert (before["on_hand"], before["reserved"]) == (30000, 25000)
    assert (after["on_hand"], after["reserved"]) == (30000 - QTY, 25000 - QTY)


def test_shipment_release_rejects_foreign_ship_to(tmp_path: Path) -> None:
    agent, out = _scenario(tmp_path, FOREIGN)
    simulated = out["shipped"]["simulated"]
    assert simulated["state"] == "rejected"
    failed = [i["id"] for i in simulated["invariant_results"] if not i["passed"]]
    assert failed == ["ship_to_is_customer_address"]
    assert out["shipments"] == []
    after = agent.stock_of(PRODUCT)
    assert (after["on_hand"], after["reserved"]) == (out["before"]["on_hand"], out["before"]["reserved"])
