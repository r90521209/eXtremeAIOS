"""O2C invoicing and collection in the general ledger (XAIOS-322, D81).

One test per acceptance criterion (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
10,000 pcs at 10.5: 105,000 net, 5,250 VAT, 110,250 in total.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from d2_flows import run_s01
from fake_agent import FakeAgent
from test_revenue_recognize import CONTROLLER, _recognised_case

WHERE = {"period": "2026-12", "entity_id": "E-TW01"}


async def _receivables(a: FakeAgent) -> dict[str, Any]:
    return await a.ok("erp", "get_subledger_summary", {"subledger": "receivables", **WHERE})


def test_xaios322_collected_case_ledger_agrees_with_details(tmp_path: Path) -> None:
    s01 = run_s01(tmp_path)  # the receipt is applied before the revenue is recognised
    assert s01["closed"]["status"] == "closed"

    async def read(a: FakeAgent) -> dict[str, Any]:
        balances = {
            account: (await a.ok("erp", "get_account_balance", {"account_id": account, **WHERE}))["balance"]
            for account in ("1101", "1191", "2204", "4101")
        }
        return {
            "balances": balances,
            "receivables": await _receivables(a),
            "lines": (await a.ok("erp", "get_bank_statement_lines", {}))["lines"],
            "trial": await a.ok("erp", "get_trial_balance", WHERE),
        }

    seen = s01["agent"].run(read)
    balances, receivables = seen["balances"], seen["receivables"]
    assert balances["1191"] == receivables["total_twd"] == 0
    lines = [r for r in seen["lines"] if r["date"].startswith(WHERE["period"])]  # dated by the ERP clock
    assert [(r["direction"], r["line_type"], r["amount_twd"], r["reference"]) for r in lines] == [
        ("credit", "transaction", 110250, s01["invoice"]["invoice_no"])], seen["lines"]
    assert balances["1101"] == sum(r["amount_twd"] for r in lines) == 110250
    assert (balances["2204"], balances["4101"]) == (5250, 105000)
    assert seen["trial"]["balanced"] is True


def test_xaios322_uncollected_invoice_matches_subledger(tmp_path: Path) -> None:
    agent, case_id, invoice = _recognised_case(tmp_path)

    async def recognise(a: FakeAgent) -> dict[str, Any]:
        simulation = await a.revenue_simulate(case_id, {"invoice_id": invoice["id"], "period": "2026-12"})
        assert (await a.revenue_execute(case_id, simulation, CONTROLLER))["executed"]["state"] == "verified"
        return await _receivables(a)

    summary = agent.run(recognise)
    assert summary["control_account_balance_twd"] == summary["total_twd"] == 110250
    assert summary["unposted_documents"] == 0
