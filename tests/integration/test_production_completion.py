"""XAIOS-268: a work order is completed by the demo command and the order can then be shipped in full.

One test per acceptance criterion (D45; AC2 is in tests/unit/test_production_completion_refused.py), through real MCP
server subprocesses, temporary data directories and no fixed ports.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from fake_agent import FakeAgent, tool
from p2p_flows import sql
from test_o2c_contract_and_production import DUE, released_order

PRODUCT = "P-CN-0401"
ADDRESS = "台北市內湖區瑞光路100號"


def complete(a: FakeAgent, case_id: str, production_id: str) -> subprocess.CompletedProcess[str]:
    """The human command standing in for the plant reporting the work order done."""
    return tool(a.env, "demo", "customer-input", "complete-production", "--case", case_id,
                "--production-order", production_id, "--operator", "demo-operator", "--transaction-id", "done-1")


def recorded(a: FakeAgent, case_id: str) -> dict[str, Any]:
    """Everything the completion may write: work order, stock, reservations, events and its evidence."""
    from aios.evidence import chain

    with a.in_context():
        evidence = [r["data"] for r in chain.read(case_id, kinds=["external_input"])
                    if r["data"]["type"] == "production_completion"]
    return {
        "work_orders": sql(a, "SELECT id, status FROM production_orders"),
        "stock": sql(a, f"SELECT on_hand, reserved FROM inventory WHERE product_id = '{PRODUCT}'"),
        "reservations": sql(a, "SELECT order_id, case_id, product_id, qty FROM reservations ORDER BY id"),
        "events": sql(a, "SELECT case_id, related_document_id FROM events WHERE type = 'production.completed'"),
        "evidence": evidence,
    }


def test_ac1_completion_reserves_the_output_and_the_order_ships_in_full(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", 20000, "eom30")
    agent.reset_erp()
    case_id = agent.create_case("production completion")

    async def script(a: FakeAgent) -> None:
        order_id = await released_order(a, case_id, 10.0)
        line = {"product_id": PRODUCT, "qty": 5000}
        assert (await a.reserve_stock(case_id, order_id, [line]))["executed"]["state"] == "verified"
        from aios.adapters.erp.mock.writes import MockErpWriter

        with a.in_context():
            production_id = MockErpWriter().create_production_order(
                "ac1-work-order", case_id=case_id, order_id=order_id,
                lines=[{"product_id": PRODUCT, "qty": 15000}], due_date=DUE)["document_id"]
        before = recorded(a, case_id)
        [(on_hand, reserved)] = before["stock"]
        assert before["reservations"] == [(order_id, case_id, PRODUCT, 5000)]

        first = complete(a, case_id, production_id)
        assert first.returncode == 0, first.stderr
        after = recorded(a, case_id)
        assert after["work_orders"] == [(production_id, "completed")]
        assert after["stock"] == [(on_hand + 15000, reserved + 15000)]
        assert after["reservations"] == [(order_id, case_id, PRODUCT, 20000)]  # still one row
        assert (await a.order_of(order_id))["shortage_qty"] == 0
        assert after["events"] == [(case_id, production_id)]
        assert [data["transaction_id"] for data in after["evidence"]] == ["done-1"]

        again = complete(a, case_id, production_id)
        assert (again.returncode, again.stdout) == (0, first.stdout), again.stderr
        assert recorded(a, case_id) == after

        lines = [{"product_id": PRODUCT, "qty": 20000}]
        shipped = await a.release_shipment(case_id, order_id, lines, ADDRESS, 20000)
        assert shipped["executed"]["state"] == "verified", shipped

    agent.run(script)
