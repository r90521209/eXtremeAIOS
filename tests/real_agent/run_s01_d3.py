"""D3-2 runner (XAIOS-174): one S01 case, from the inquiry to ``closed``, the real agent started only by the dispatcher.

Usage (from the repository root; costs real money)::

    python tests/real_agent/run_s01_d3.py [--runs-root DIR] [--ledger PATH] [--claude EXE] [--max-rounds N]

The human does only approvals and customer-side input. Each round: run the dispatcher until idle; stop on a
non-zero exit (milestone budget, preflight); read the case; stop when it is ``closed``; otherwise apply ONE kind
of human action (all items of that kind), in this order: approval, accept_quote, confirm_receipt,
customer_payment. When none applies and a step only waits for a timer, the simulated clock is advanced (kind
``clock``: the simulation, listed separately, not a human intervention). When nothing applies the case is stuck:
the runner stops and the lead reads the run set. Writes ``runset.json``; ``test_d3_s01.py --real-run-dir`` checks it.
"""

from __future__ import annotations

import argparse
import math
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from d3_common import (
    DEFAULT_LEDGER,
    DEFAULT_RUNS_ROOT,
    REPO,
    TENANT,
    child_env,
    create_case,
    dispatch,
    erp_query,
    new_runset,
    write_runset,
)
from real_reader import CUSTOMER, INQUIRY_TEXT, PRODUCT, QTY, Reader

MAX_ROUNDS = 30
OPERATOR = "demo-operator"
HUMANS = REPO / "config" / "tenants" / TENANT / "adapters" / "work-tracker.local.yaml"


def human_for_role(role: str) -> str:
    """The simulated user of the tracker adapter config that holds ``role`` (first match)."""
    users = yaml.safe_load(HUMANS.read_text(encoding="utf-8"))["identities"]["human_users"]
    for user in users:
        if role in user["roles"]:
            return str(user["id"])
    raise LookupError(f"no human user has the role {role!r}")


def tool_env(data_dir: Path) -> dict[str, str]:
    env = child_env()
    env.update(AIOS_TENANT=TENANT, AIOS_MODE="build", AIOS_RUN_ID="d3-human", AIOS_DATA_DIR=str(data_dir))
    return env


def tool(data_dir: Path, module: str, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-m", f"aios.tools.{module}", *args], env=tool_env(data_dir), cwd=REPO,
                          capture_output=True, text=True, encoding="utf-8", check=False)


def case_view(root: Path, case_id: str) -> dict[str, Any]:
    async def body(a: Reader) -> dict[str, Any]:
        return await a.ok("tracker", "get_case", {"case_id": case_id})  # type: ignore[no-any-return]

    return Reader(root / "data", root / "scratch").run(body)  # type: ignore[no-any-return]


def sim_now(data_dir: Path) -> datetime:
    row = erp_query(data_dir, "SELECT sim_time FROM clock WHERE id = 1")[0]["sim_time"]
    return datetime.fromisoformat(str(row)).astimezone(UTC)


def _action(kind: str, item: str, result: subprocess.CompletedProcess[str], **extra: Any) -> dict[str, Any]:
    return {"kind": kind, "item": item, "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "ok": result.returncode == 0, "output": (result.stdout + result.stderr).strip(), **extra}


def human_step(root: Path, case_id: str, view: dict[str, Any], done: set[str],
               before_approval: Callable[[dict[str, Any]], None] | None = None) -> list[dict[str, Any]]:
    """Apply the first kind of human action that has work; return what was done (empty: nothing to do).

    ``before_approval`` (XAIOS-175) is called with each approval item immediately before it is approved.
    """
    data = root / "data"
    approvals = [a for a in view["open_approvals"] if a["id"] not in done]
    if approvals:
        out = []
        for item in approvals:
            if before_approval:
                before_approval(item)
            who = human_for_role(item["approver_role"])
            run = tool(data, "approve", item["id"], "--as", who, "--decision", "approved", "--note", "D3 human approval")
            out.append(_action("approval", item["id"], run, decided_by=who, role=item["approver_role"]))
        return out
    quotes = erp_query(data, "SELECT id FROM quotations WHERE case_id = ? AND status = 'issued'", (case_id,))
    quotes = [q for q in quotes if q["id"] not in done]
    if quotes:
        run = tool(data, "demo", "customer-input", "accept-quote", "--case", case_id, "--operator", OPERATOR,
                   "--quotation", quotes[0]["id"])
        return [_action("accept_quote", quotes[0]["id"], run)]
    shipments = erp_query(data, "SELECT id FROM shipments WHERE case_id = ? AND status = 'released'", (case_id,))
    shipments = [s for s in shipments if s["id"] not in done]
    if shipments:
        return [_action("confirm_receipt", s["id"], tool(data, "demo", "customer-input", "confirm-receipt",
                                                         "--shipment", s["id"], "--operator", OPERATOR)) for s in shipments]
    invoices = erp_query(data, "SELECT i.id, i.invoice_no, i.total_twd FROM invoices i JOIN ar_items a ON a.invoice_id = i.id "
                         "WHERE i.case_id = ? AND a.open_twd > 0", (case_id,))
    invoices = [i for i in invoices if i["id"] not in done]
    if invoices:
        return [_action("customer_payment", i["id"], tool(data, "demo", "customer-input", "customer-payment",
                                                          "--customer", CUSTOMER, "--amount", str(i["total_twd"]),
                                                          "--reference", i["invoice_no"]), amount=i["total_twd"])
                for i in invoices]
    return []


def clock_step(root: Path, view: dict[str, Any]) -> list[dict[str, Any]]:
    """Advance the simulated clock to the nearest future ``wake_at`` of a waiting step (simulation, not a human)."""
    now = sim_now(root / "data")
    due = []
    for step in view["steps"]:
        if step["status"] == "waiting" and step.get("wake_at"):
            at = datetime.fromisoformat(str(step["wake_at"])).astimezone(UTC)
            if at > now:
                due.append((at, step["step_id"]))
    if not due:
        return []
    at, step_id = min(due)
    hours = max(1.0, math.ceil((at - now).total_seconds() / 3600))
    run = tool(root / "data", "demo", "advance", "--hours", str(hours))
    return [_action("clock", step_id, run, hours=hours)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Real agent via the dispatcher, S01 to closed (XAIOS-174)")
    parser.add_argument("--runs-root", default=str(DEFAULT_RUNS_ROOT))
    parser.add_argument("--ledger", default=str(DEFAULT_LEDGER))
    parser.add_argument("--claude", help="claude executable (default: PATH)")
    parser.add_argument("--max-rounds", type=int, default=MAX_ROUNDS)
    args = parser.parse_args(argv)

    root = new_runset(Path(args.runs_root), "s01")
    case_id = create_case(root, f"D3-2 S01 real agent via dispatcher: {CUSTOMER}, {QTY} pcs {PRODUCT}",
                          {"raw_text": INQUIRY_TEXT, "channel": "email"})  # fmt: skip
    print(f"case {case_id}, run set {root}")
    actions: list[dict[str, Any]] = []
    # The seed clock starts in the past (clock_start), but the agent knows today's real date: run 2 of
    # XAIOS-174 stopped because get_atp's "today" was a month before it. Move the simulated clock to now.
    gap = int((datetime.now(UTC) - sim_now(root / "data")).total_seconds() // 3600)
    if gap >= 1:
        actions.append(_action("clock", "setup", tool(root / "data", "demo", "advance", "--hours", str(gap)), hours=gap))
    done: set[str] = set()
    exit_code, stop, rounds, status = 0, "max_rounds", 0, None
    for rounds in range(1, args.max_rounds + 1):
        exit_code = dispatch(root, Path(args.ledger), until_idle=True, claude=args.claude)
        if exit_code != 0:
            stop = "dispatcher_exit"
            break
        view = case_view(root, case_id)
        status = view["case"]["status"]
        if status == "closed":
            stop = "closed"
            break
        taken = human_step(root, case_id, view, done) or clock_step(root, view)
        for entry in taken:
            print(f"round {rounds}: {entry['kind']} {entry['item']} ok={entry['ok']}")
            if entry["kind"] != "clock":
                done.add(entry["item"])
        actions += taken
        if not taken or not all(e["ok"] for e in taken):
            stop = "stuck" if not taken else "action_failed"
            break
    status = status or case_view(root, case_id)["case"]["status"]
    write_runset(root, case_id, {"human_actions": actions, "rounds": rounds, "final_status": status,
                                 "stop": stop, "dispatcher_exit": exit_code})
    print(f"stop: {stop}, case status {status}, {rounds} rounds; runset {root / 'runset.json'}")
    return 0 if stop == "closed" else 1


if __name__ == "__main__":
    sys.exit(main())
