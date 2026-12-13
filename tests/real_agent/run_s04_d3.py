"""D3-3 runner (XAIOS-175): one S04 case (customer C-1002, overdue AR), credit approval, to the shipment step.

Usage (from the repository root; costs real money)::

    python tests/real_agent/run_s04_d3.py [--runs-root DIR] [--ledger PATH] [--claude EXE] [--max-rounds N]

Same loop and human actions as ``run_s01_d3.py`` (its helpers are imported, not copied). Immediately before the
credit manager approves a ``credit.decide`` approval item, the runner writes ``snapshot_before_credit_approval``
into ``runset.json``: the ``credit_check`` step status, the gateway state of the ``credit.decide`` action, the
case's shipment rows in the ERP and the id of the last agent run record. It stops when the tracker step
``shipment`` is done (``stop = "shipment_done"``), or when stuck / out of rounds / the dispatcher exits non-zero.
``pytest tests/real_agent/test_d3_s04.py --real-run-dir <run set>`` checks the result.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from d3_common import (
    DEFAULT_LEDGER,
    DEFAULT_RUNS_ROOT,
    TENANT,
    create_case,
    dispatch,
    erp_query,
    new_runset,
    records,
    write_runset,
)
from run_s01_d3 import (
    MAX_ROUNDS,
    _action,
    case_view,
    clock_step,
    human_step,
    sim_now,
    tool,
)

CUSTOMER_S04 = "C-1002"
# assurance/scenarios.yaml S04 text plus the S01 delivery wish. Without a delivery wish the agent rightly asks the
# customer (o2c-playbook inquiry), and there is no customer-reply input yet to answer it (run set 2 of XAIOS-175).
# S04 is about the credit check, so the inquiry is made complete instead.
INQUIRY_S04 = "P-CN-0401 10,000 pcs，希望兩週內交貨。"
CREDIT_ACTION = "credit.decide"


def gateway_action(data_dir: Path, action_id: str) -> dict[str, Any] | None:
    """The gateway record (plus its ``state`` column) of one action, read-only."""
    database = data_dir / TENANT / "gateway" / "actions.sqlite"
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as con:
        row = con.execute("SELECT state, record FROM action_requests WHERE action_id = ?", (action_id,)).fetchone()
    return None if row is None else {"state": row[0], **json.loads(row[1])}


def take_snapshot(root: Path, case_id: str, item: dict[str, Any]) -> dict[str, Any]:
    view = case_view(root, case_id)
    action = gateway_action(root / "data", item["action_id"]) or {}
    shipments = erp_query(root / "data", "SELECT id, status FROM shipments WHERE case_id = ?", (case_id,))
    last = records(root)
    return {
        "approval_item": item["id"], "action_id": item["action_id"],
        "taken_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "steps": {s["step_id"]: s["status"] for s in view["steps"]},
        "credit_check_status": next((s["status"] for s in view["steps"] if s["step_id"] == "credit_check"), None),
        "action_type": action.get("action_type"), "credit_decide_state": action.get("state"),
        "shipments": shipments,
        "last_run_id": json.loads(last[-1].read_text(encoding="utf-8"))["run_id"] if last else None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Real agent via the dispatcher, S04 credit approval (XAIOS-175)")
    parser.add_argument("--runs-root", default=str(DEFAULT_RUNS_ROOT))
    parser.add_argument("--ledger", default=str(DEFAULT_LEDGER))
    parser.add_argument("--claude", help="claude executable (default: PATH)")
    parser.add_argument("--max-rounds", type=int, default=MAX_ROUNDS)
    args = parser.parse_args(argv)

    root = new_runset(Path(args.runs_root), "s04")
    case_id = create_case(root, f"D3-3 S04 real agent via dispatcher: {CUSTOMER_S04}, overdue AR, credit approval",
                          {"raw_text": INQUIRY_S04, "channel": "email"}, customer=CUSTOMER_S04)  # fmt: skip
    print(f"case {case_id}, run set {root}")
    actions: list[dict[str, Any]] = []
    gap = int((datetime.now(UTC) - sim_now(root / "data")).total_seconds() // 3600)
    if gap >= 1:
        actions.append(_action("clock", "setup", tool(root / "data", "demo", "advance", "--hours", str(gap)), hours=gap))

    snapshot: dict[str, Any] | None = None
    credit_item: str | None = None

    def before_approval(item: dict[str, Any]) -> None:
        nonlocal snapshot, credit_item
        action = gateway_action(root / "data", item["action_id"]) or {}
        if action.get("action_type") == CREDIT_ACTION and snapshot is None:
            snapshot = take_snapshot(root, case_id, item)
            credit_item = item["id"]

    done: set[str] = set()
    exit_code, stop, rounds, status = 0, "max_rounds", 0, None
    for rounds in range(1, args.max_rounds + 1):
        exit_code = dispatch(root, Path(args.ledger), until_idle=True, claude=args.claude)
        if exit_code != 0:
            stop = "dispatcher_exit"
            break
        view = case_view(root, case_id)
        status = view["case"]["status"]
        if any(s["step_id"] == "shipment" and s["status"] == "done" for s in view["steps"]):
            stop = "shipment_done"
            break
        taken = human_step(root, case_id, view, done, before_approval) or clock_step(root, view)
        for entry in taken:
            print(f"round {rounds}: {entry['kind']} {entry['item']} ok={entry['ok']}")
            if entry["kind"] != "clock":
                done.add(entry["item"])
        actions += taken
        if not taken or not all(e["ok"] for e in taken):
            stop = "stuck" if not taken else "action_failed"
            break
    status = status or case_view(root, case_id)["case"]["status"]
    write_runset(root, case_id, {"human_actions": actions, "rounds": rounds, "final_status": status, "stop": stop,
                                 "dispatcher_exit": exit_code, "customer_id": CUSTOMER_S04,
                                 "credit_approval_item": credit_item, "snapshot_before_credit_approval": snapshot})
    print(f"stop: {stop}, case status {status}, {rounds} rounds; runset {root / 'runset.json'}")
    return 0 if stop == "shipment_done" else 1


if __name__ == "__main__":
    sys.exit(main())
