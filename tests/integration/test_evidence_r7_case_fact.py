"""XAIOS-163: a skipped step's decision can cite a case fact through append_decision (R7).

One test (D45). Real MCP server subprocesses, temporary data directories, no fixed ports.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fake_agent import SALES, FakeAgent


def test_skipped_step_decision_citing_case_fact_satisfies_r7(tmp_path: Path) -> None:
    agent = FakeAgent(tmp_path).for_customer("C-1001", 20000, "eom30")
    agent.reset_erp()
    case_id = agent.create_case("r7 case fact")

    async def script(a: FakeAgent) -> dict[str, Any]:
        await a.to_order(case_id, 10.0)  # skips the contract step
        await a.write("evidence", "append_decision", SALES, case_id=case_id, step_id="contract",
                      summary="Skipped: the quote outcome was accepted.",
                      data_refs=[{"type": "case_fact", "id": "case.quote.outcome"}])
        wrong = await a.ok("evidence", "check_step_completeness", {"case_id": case_id, "step_id": "contract"})
        await a.write("evidence", "append_decision", SALES, case_id=case_id, step_id="contract",
                      summary="Skipped: quote.amount_twd is under the threshold.",
                      data_refs=[{"type": "case_fact", "id": "case.quote.amount_twd"}])
        right = await a.ok("evidence", "check_step_completeness", {"case_id": case_id, "step_id": "contract"})
        return {"wrong": wrong, "right": right}

    out = agent.run(script)
    # XAIOS-164: print the whole response on failure (e.g. a CHAIN-only result skips R1-R7).
    assert any(m["rule"] == "R7" for m in out["wrong"]["missing"]), f"wrong-ref check: {out['wrong']!r}"
    assert not any(m["rule"] == "R7" for m in out["right"]["missing"]), f"right-ref check: {out['right']!r}"
