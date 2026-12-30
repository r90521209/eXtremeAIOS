"""PA-4 (XAIOS-183, Epic XAIOS-179): goods receipt and quality inspection.

One test per acceptance criterion (D45), all reading the one P01 run of the module-scoped fixture: PA-1 to PA-3 run
through the scripted P2P fake agent (suppliers answer by human command), the human command announces the full
delivery on the supplier's behalf and the real dispatcher wakes the case, a scripted ``claude`` posts the goods
receipt; the human command then enters "inspection passed" and the dispatcher wakes the case again, which records
the decision. Real MCP server subprocesses, temporary data directories, no fixed ports.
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
from p2p_agent import P2pAgent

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
agent.trace_tools = True  # the runtime hook traces every launched run too (rule R5)
agent.run(lambda a: a.METHOD(fields["case_id"]))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 4,
                  "total_cost_usd": 0.5, "structured_output": {"outcome": "done"}}))
"""


def _dispatch_once(tmp_path: Path, method: str) -> list[tuple[str, str]]:
    """One iteration of the real dispatcher whose scripted claude calls ``method``; returns (case, wake reason) of every run so far."""
    script = tmp_path / f"fake_claude_{method}.py"
    script.write_text(FAKE.replace("METHOD", method), encoding="utf-8", newline="")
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
    types = ["supplier.goods_delivered", "quality.inspection_completed"]
    events = await a.ok("erp", "get_events", {"case_id": case_id, "types": types})
    with a.in_context():
        approval_items = LocalTrackerAdapter().search(type="approval", case_id=case_id)
    material = (await a.ok("erp", "get_material", {"material_id": "M-CU-01"}))["material"]
    return {
        "case": case["case"],
        "steps": {s["step_id"]: s["status"] for s in case["steps"]},
        "approval_items": approval_items,
        "open_exceptions": case["open_exceptions"],
        "records": records,
        "events": [e["type"] for e in events["events"]],
        "stock": material["stock"],
        "orders": await a.documents("purchase_order", case_id=case_id),
        "notes": await a.documents("delivery_note", case_id=case_id),
        "receipts": await a.documents("goods_receipt", case_id=case_id),
        "reports": await a.documents("inspection_report", case_id=case_id),
    }


@pytest.fixture(scope="module")
def p01(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    tmp_path = tmp_path_factory.mktemp("p2p-pa4")
    agent = P2pAgent(tmp_path)
    agent.reset_erp()
    case_id = agent.requisition_command()

    async def sourcing(a: P2pAgent) -> None:
        await a.requisition_and_budget(case_id)
        await a.supplier_selection(case_id)
        await a.rfq_and_wait(case_id)

    agent.run(sourcing)
    for supplier_id, price in PRICES.items():
        agent.supplier_quote_command(case_id, supplier_id, price)

    async def ordered(a: P2pAgent) -> str:
        await a.compare_and_award(case_id)
        return str((await a.purchase_order_and_wait(case_id))["po_id"])

    po_id = agent.run(ordered)
    agent.po_confirmation_command(case_id, po_id)
    _dispatch_once(tmp_path, "po_confirmed")

    async def awaiting_delivery(a: P2pAgent) -> dict[str, Any]:
        await a.skip_contract(case_id)
        await a.wait_for_delivery(case_id)
        return await _state(a, case_id)

    before = agent.run(awaiting_delivery)
    agent.goods_delivery_command(case_id, po_id)
    received_runs = _dispatch_once(tmp_path, "goods_received")

    async def awaiting_inspection(a: P2pAgent) -> dict[str, Any]:
        receipt_id = (await a.case_of(case_id))["facts"]["receipt"]["id"]
        await a.wait_for_inspection(case_id)
        return {**await _state(a, case_id), "receipt_id": receipt_id}

    received = agent.run(awaiting_inspection)
    agent.inspection_result_command(case_id, received["receipt_id"])
    inspected_runs = _dispatch_once(tmp_path, "inspection_recorded")

    async def finished(a: P2pAgent) -> dict[str, Any]:
        gl = await a.ok("erp", "get_gl_entries", {"reference_id": received["receipt_id"]})
        return {**await _state(a, case_id), "gl": gl["entries"]}

    return {"case_id": case_id, "before": before, "received": received, "final": agent.run(finished),
            "received_runs": received_runs, "inspected_runs": inspected_runs}


def _policy(records: list[dict[str, Any]], action_type: str) -> list[dict[str, Any]]:
    return [r["data"]["untrusted"] for r in records
            if r["kind"] == "policy_evaluation" and r["data"]["untrusted"]["action_type"] == action_type]


@pytest.mark.xdist_group("p2p-pa4")
def test_full_delivery_is_received_for_the_po_quantity_without_approval(p01: dict[str, Any]) -> None:
    before, received, final = p01["before"], p01["received"], p01["final"]
    assert before["steps"]["goods_receipt"] == "waiting" and before["receipts"] == []
    assert received["events"] == ["supplier.goods_delivered"]
    [order], [note], [receipt] = received["orders"], received["notes"], received["receipts"]
    assert (note["po_id"], note["supplier_id"], note["lines"]) == (order["id"], "S-3001", [{"material_id": "M-CU-01", "qty": 300}])
    assert (receipt["po_id"], receipt["delivery_note_id"], receipt["lines"]) == (order["id"], note["id"], note["lines"])
    assert receipt["lines"][0]["qty"] == 300 == order["lines"][0]["qty"]
    # The agent sent no quantity; the derived facts show nothing short and nothing over, so the gate does not fire.
    derived = next(r["data"]["untrusted"] for r in received["records"] if r["kind"] == "simulation"
                   and r["data"]["untrusted"]["action_type"] == "goods_receipt.post")["derived"]
    assert (float(derived["received_qty"]), float(derived["short_qty"]), float(derived["over_qty"])) == (300, 0, 0)
    assert [p["approval_required"] for p in _policy(received["records"], "goods_receipt.post")] == [False]
    assert received["approval_items"] == [] and received["steps"]["goods_receipt"] == "done"
    assert p01["received_runs"] == [(p01["case_id"], "event_arrived")] * 2  # the order confirmation, then the delivery
    # The journal is balanced: debit raw materials, credit goods received not invoiced, at the order's prices.
    assert sorted((e["account_id"], e["debit"], e["credit"]) for e in final["gl"]) == [
        ("1210", 123000, 0), ("2179", 0, 123000)]


@pytest.mark.xdist_group("p2p-pa4")
def test_inspection_passed_records_accept_and_the_case_continues(p01: dict[str, Any]) -> None:
    received, final = p01["received"], p01["final"]
    assert received["steps"]["quality_inspection"] == "waiting" and received["reports"] == []
    [report], [receipt] = final["reports"], final["receipts"]
    assert (report["receipt_id"], report["result"], report["accepted_qty"], report["rejected_qty"]) == (
        receipt["id"], "pass", 300, 0)
    assert report["decision"] == "accept" and receipt["status"] == "accepted"
    assert final["events"] == ["supplier.goods_delivered", "quality.inspection_completed"]
    assert p01["inspected_runs"] == [(p01["case_id"], "event_arrived")] * 3  # confirmation, delivery, inspection
    assert final["steps"]["quality_inspection"] == "done"
    assert final["case"]["facts"]["quality"] == {"result": "accept", "accepted_qty": 300, "rejected_qty": 0}
    assert [p["approval_required"] for p in _policy(final["records"], "quality.record_result")] == [False]
    assert final["open_exceptions"] == [] and final["case"]["status"] == "open"


@pytest.mark.xdist_group("p2p-pa4")
def test_accepted_quantity_becomes_unrestricted_stock(p01: dict[str, Any]) -> None:
    assert p01["before"]["stock"] == {"in_inspection": 0, "unrestricted": 0, "blocked": 0}
    assert p01["received"]["stock"] == {"in_inspection": 300, "unrestricted": 0, "blocked": 0}
    assert p01["final"]["stock"] == {"in_inspection": 0, "unrestricted": 300, "blocked": 0}
