"""XAIOS-274 (D76): the statements cannot be signed while 1215 differs from the goods received but not invoiced.

One test (D45; the other acceptance criterion is in ``test_r2r_reconciliation_accrual.py``). Real MCP server
subprocesses, a temporary data directory, no fixed ports. Steps 1 to 12 run through the real path.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from fake_agent import TENANT
from r2r_agent import ENTITY, GRNI, PERIOD, R2R_SIGNOFF, R2rAgent
from test_r2r_statements import _failed


def test_ac2_signoff_is_refused_when_1215_differs_from_the_basis(tmp_path: Path) -> None:
    agent = R2rAgent(tmp_path)
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()

    async def scenario(a: R2rAgent) -> dict[str, Any]:
        _, version_id = await a.close_through_statements(case_id)
        package = await a.disclosure_finish(case_id, await a.disclosure_submit(case_id, version_id))
        step = await a.r2r_step(case_id, "review_approval", R2R_SIGNOFF)

        async def simulate() -> dict[str, Any]:
            return await a.write(
                "gateway", "simulate_action", R2R_SIGNOFF, case_id=case_id, step_item_id=step["id"],
                action_type="financial_statements.sign_off",
                payload={"statements_version_id": version_id, "disclosure_package_id": package["package"]["id"]})

        agreeing = await simulate()
        with closing(sqlite3.connect(a.data_root / TENANT / "erp.sqlite")) as con:
            changed = con.execute(
                "UPDATE calculation_bases SET amount_twd = 42000 WHERE basis_type = ? AND period = ? AND entity_id = ?",
                (GRNI, PERIOD, ENTITY)).rowcount
            con.commit()
        assert changed == 1
        return {"agreeing": agreeing, "differing": await simulate(),
                "case": await a.ok("tracker", "get_case", {"case_id": case_id}),
                "signoffs": await a.ok("erp", "search_documents", {"doc_type": "statements_signoff", "filters": {}})}

    done = agent.run(scenario)
    assert _failed(done["agreeing"]) == ("simulated", [])
    assert _failed(done["differing"]) == ("rejected", ["grni_accrual_agrees"])
    assert done["case"]["open_approvals"] == [] and done["signoffs"]["documents"] == []
