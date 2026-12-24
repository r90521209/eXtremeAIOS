"""PA-3 (XAIOS-182, Epic XAIOS-179): purchase order, supplier confirmation and the skipped contract.

One test per acceptance criterion (D45), all reading the one P01 run of the module-scoped fixture: PA-1 and PA-2 run
through the scripted P2P fake agent (the three suppliers answer by human command), the agent issues the order and
waits, the human command confirms it on the supplier's behalf, and the real dispatcher runs one iteration with a
scripted ``claude`` that finishes the step. The orchestrator then skips the contract. Real MCP server subprocesses,
temporary data directories, no fixed ports.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from fake_agent import RUN_ID
from p2p_agent import P2P_BOSS, P2P_SOURCING, P2pAgent

REPO = Path(__file__).resolve().parents[2]
PRICES = {"S-3001": "410", "S-3002": "418", "S-3003": "425"}

FAKE = r"""
import json, os, sys, time
from pathlib import Path

argv = sys.argv[1:]
if "--version" in argv:
    print("2.1.345")
    sys.exit(0)
if "stream-json" in argv:  # preflight probe: system/init, then wait to be killed
    servers = [{"name": n, "status": "connected"} for n in ("tracker", "erp", "gateway", "evidence")]
    print(json.dumps({"type": "system", "subtype": "init", "claude_code_version": "2.1.345",
                      "mcp_servers": servers}), flush=True)
    time.sleep(120)
    sys.exit(0)

prompt = argv[argv.index("-p") + 1]
fields = dict(line.split(": ", 1) for line in prompt.splitlines() if ": " in line)
sys.path.insert(0, os.environ["FAKE_TESTS"])
from p2p_agent import P2pAgent

agent = P2pAgent.attach(Path(os.environ["AIOS_DATA_DIR"]), Path(os.environ["FAKE_TMP"]))
agent.run(lambda a: a.po_confirmed(fields["case_id"]))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 4,
                  "total_cost_usd": 0.5, "structured_output": {"outcome": "done"}}))
"""


def _dispatch_once(tmp_path: Path, script: Path) -> list[tuple[str, str]]:
    """One iteration of the real dispatcher; returns (case, wake reason) of every run so far."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AIOS_", "FAKE_"))}
    env.update(PYTHONPATH=str(REPO / "services"), PYTHONIOENCODING="utf-8", FAKE_TESTS=str(Path(__file__).parent),
               FAKE_TMP=str(tmp_path))
    command = [sys.executable, "-m", "aios.dispatcher.run", "--data-dir", str(tmp_path / "data"), "--claude",
               str(script), "--ledger", str(tmp_path / "ledger.jsonl"), "--runs-dir", str(tmp_path / "runs"),
               "--max-iterations", "1", "--poll-seconds", "0"]
    done = subprocess.run(command, cwd=REPO, env=env, capture_output=True, text=True, encoding="utf-8",
                          timeout=480, check=False)
    assert done.returncode == 0, done.stderr
    records = [json.loads(p.read_text(encoding="utf-8")) for p in sorted((tmp_path / "runs").glob("*/record.json"))]
    assert not any(r["is_error"] for r in records), records
    return [(r["case_id"], r["wake_reason"]) for r in records]


async def _state(a: P2pAgent, case_id: str) -> dict[str, Any]:
    case = await a.ok("tracker", "get_case", {"case_id": case_id})
    records, _ = await a.evidence(case_id)
    events = await a.ok("erp", "get_events", {"case_id": case_id, "types": ["supplier.po_confirmed"]})
    with a.in_context():
        approval_items = LocalTrackerAdapter().search(type="approval", case_id=case_id)
    return {
        "case": case["case"],
        "steps": {s["step_id"]: (s["status"], s.get("outcome")) for s in case["steps"]},
        "approval_items": approval_items,
        "open_exceptions": case["open_exceptions"],
        "records": records,
        "events": events["events"],
        "outbox": await a.documents("outbox_message", case_id=case_id, supplier_id="S-3001"),
        "orders": await a.documents("purchase_order", case_id=case_id),
        "quotes": await a.documents("supplier_quote", case_id=case_id),
    }


@pytest.fixture(scope="module")
def p01(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    tmp_path = tmp_path_factory.mktemp("p2p-pa3")
    agent = P2pAgent(tmp_path)
    agent.reset_erp()
    case_id = agent.requisition_command()
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE, encoding="utf-8", newline="")

    async def sourcing(a: P2pAgent) -> None:
        await a.requisition_and_budget(case_id)
        await a.supplier_selection(case_id)
        await a.rfq_and_wait(case_id)

    agent.run(sourcing)
    for supplier_id, price in PRICES.items():
        agent.supplier_quote_command(case_id, supplier_id, price)

    async def ordered(a: P2pAgent) -> dict[str, Any]:
        await a.compare_and_award(case_id)
        sent = await a.purchase_order_and_wait(case_id)
        return {**await _state(a, case_id), "sent": sent}

    issued = agent.run(ordered)
    agent.po_confirmation_command(case_id, issued["sent"]["po_id"])
    runs = _dispatch_once(tmp_path, script)

    async def finished(a: P2pAgent) -> dict[str, Any]:
        # D51 (XAIOS-189): a case fact the ERP does not confirm blocks the skip; the fact is put back afterwards.
        await a.p2p_facts(case_id, {"po": {"amount_twd": 100000}}, P2P_SOURCING)
        opened = await a.write("tracker", "create_item", P2P_BOSS, type="step", case_id=case_id,
                               fields={"step_id": "contract"}, idempotency_key=f"{case_id}:contract")
        refused = await a.call("tracker", "transition_item", {
            "actor": P2P_BOSS, "run_id": RUN_ID, "item_id": opened["item"]["id"], "to_status": "cancelled",
            "expected_version": opened["item"]["version"], "outcome": "skipped", "note": "the fact says 100000"})
        refused_state = (await a.step_of(case_id, "contract"))["status"]
        await a.p2p_facts(case_id, {"po": {"amount_twd": 123000}}, P2P_SOURCING)
        skipped = await a.skip_contract(case_id)
        complete = await a.ok("evidence", "check_step_completeness", {"case_id": case_id, "step_id": "contract"})
        return {**await _state(a, case_id), "skipped": skipped, "complete": complete,
                "refused": refused, "refused_state": refused_state}

    return {"case_id": case_id, "issued": issued, "runs": runs, "final": agent.run(finished)}


def _simulation(records: list[dict[str, Any]], action_type: str) -> dict[str, Any]:
    found = [r["data"]["untrusted"] for r in records if r["kind"] == "simulation"]
    return next(d for d in found if d["action_type"] == action_type)


@pytest.mark.xdist_group("p2p-pa3")
def test_purchase_order_is_issued_to_the_awarded_supplier_as_quoted(p01: dict[str, Any]) -> None:
    issued = p01["issued"]
    [order] = issued["orders"]
    [quote] = [q for q in issued["quotes"] if q["supplier_id"] == "S-3001"]
    assert (order["supplier_id"], order["quote_id"], order["status"]) == ("S-3001", quote["id"], "issued")
    assert order["lines"] == [{"material_id": "M-CU-01", "qty": 300, "unit_price": 410}] == quote["lines"]
    assert (order["amount_twd"], order["payment_terms"], order["promised_date"]) == (
        123000, quote["payment_terms"], quote["delivery_date"])
    assert order["delivery_address"] == "桃園市示範路 1 號"
    [message] = [m for m in issued["outbox"] if m["template"] == "purchase_order"]
    assert (message["recipient"], message["related_document_id"]) == ("sales@hongquan.example", order["id"])
    assert message["attachment"]["po_id"] == order["id"] and message["attachment"]["amount_twd"] == 123000
    # The agent named only the RFQ, the quote and the site; the amount is the gateway's derived fact.
    derived = _simulation(issued["records"], "purchase_order.issue")["derived"]
    assert (float(derived["amount_twd"]), derived["deviates_from_quote"], derived["commitment_covers_amount"]) == (
        123000, False, True)


@pytest.mark.xdist_group("p2p-pa3")
def test_small_order_skips_the_contract_by_rule_and_is_approved_by_policy(p01: dict[str, Any]) -> None:
    final = p01["final"]
    amount = final["case"]["facts"]["po"]["amount_twd"]
    assert amount == 123000 and amount <= 300000  # the rules.procurement.contract_skip_when_amount_twd_lte value
    assert final["steps"]["contract"] == ("cancelled", "skipped")
    # The completeness rule R7: the skipped step has a decision citing the fact its skip_when reads.
    assert {m["rule"] for m in final["complete"]["missing"]} <= {"R5", "R6"}
    policy = [r["data"]["untrusted"] for r in final["records"] if r["kind"] == "policy_evaluation"
              and r["data"]["untrusted"]["action_type"] == "purchase_order.issue"]
    assert [p["approval_required"] for p in policy] == [False]
    assert final["approval_items"] == []
    assert {r["data"]["untrusted"]["decision"] for r in final["records"] if r["kind"] == "approval"} == {
        "auto_by_policy"}


@pytest.mark.xdist_group("p2p-pa3")
def test_skip_is_refused_when_the_case_fact_differs_from_the_erp_order(p01: dict[str, Any]) -> None:
    # D51: the fact said 100000 while the ERP purchase order is 123000.
    final = p01["final"]
    assert final["orders"][0]["amount_twd"] == 123000
    assert final["refused"]["error"]["code"] == "INVALID_TRANSITION"
    assert p01["final"]["refused_state"] == "ready"


@pytest.mark.xdist_group("p2p-pa3")
def test_supplier_confirmation_wakes_the_case_and_it_continues(p01: dict[str, Any]) -> None:
    issued, final = p01["issued"], p01["final"]
    assert issued["steps"]["purchase_order"][0] == "waiting"
    assert issued["events"] == [] and issued["orders"][0]["status"] == "issued"
    assert len(final["events"]) == 1 and final["events"][0]["type"] == "supplier.po_confirmed"
    assert final["orders"][0]["status"] == "confirmed"
    assert p01["runs"] == [(p01["case_id"], "event_arrived")]
    assert final["steps"]["purchase_order"][0] == "done"
    assert final["open_exceptions"] == [] and final["case"]["status"] == "open"
