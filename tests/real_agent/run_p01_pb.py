"""P-B runner (XAIOS-195): one P2P case, scenario P01, from the requisition to ``closed``, agents started only by the dispatcher.

Usage (from the repository root; costs real money)::

    python tests/real_agent/run_p01_pb.py [--runs-root DIR] [--ledger PATH] [--claude EXE] [--max-rounds N]

The human side is only: the suppliers' and the bank's inputs (``aios.tools.p2p_demo``) and the approval of
``supplier_payment.authorize`` (``aios.tools.approve``). Each stand-in input is given only when its step is ``waiting``
for it and the ERP document it answers exists. Any other pending approval, or an open exception, stops the run. The
simulated clock is advanced only to the ``wake_at`` of the waiting payment proposal (kind ``clock``: the simulation).
The round loop is the D3 one (``run_s01_d3.drive``). Writes ``runset.json`` also when the run is stuck or fails;
``test_pb_p01.py --real-run-dir`` checks it. The other P-B runners (``run_p12_pb.py``, ``run_p14_pb.py``) call :func:`run_scenario` with
their own :class:`Scenario`; one with ``stop_exception`` ends at that exception, followed by :func:`idle_check`.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from d3_common import (
    REPO,
    TENANT,
    dispatch,
    erp_query,
    new_runset,
    records,
    write_runset,
)
from real_reader import Reader
from run_s01_d3 import (
    MAX_ROUNDS,
    OPERATOR,
    HumanStop,
    Runner,
    _action,
    _waiting_for,
    add_human_args,
    clock_step,
    drive,
    human_for_role,
    sim_now,
    tool,
)
from run_s04_d3 import gateway_action

DEFAULT_RUNS_ROOT = REPO / "experiments" / "p_b" / "runs"
DEFAULT_LEDGER = REPO / "experiments" / "p_b" / "ledger.jsonl"
PAYMENT_ACTION = "supplier_payment.authorize"
IDLE_DAYS = 40  # longer than the payment terms (net 30) of the scenarios
IDLE_ITERATIONS = 2


@dataclass(frozen=True)
class Scenario:
    name: str
    requester: str
    material: str
    qty: int
    prices: Mapping[str, str]  # unit price each invited supplier quotes
    quote_notes: Mapping[str, str] = field(default_factory=dict)  # the note a supplier writes on its quote
    invoice_args: tuple[str, ...] = ()  # extra arguments of ``p2p_demo supplier-invoice``
    stop_exception: str | None = None  # the exception type this scenario must end with, instead of a closed case
    stop_step: str | None = None  # the step that must stop at ``stop_exception`` and never be finished

    @property
    def goal(self) -> str:
        """The ``stop`` of a run that reached the scenario's end."""
        return f"open_exception: {self.stop_exception}" if self.stop_exception else "closed"


P01 = Scenario("p01", "E-2001", "M-CU-01", 300, {"S-3001": "410", "S-3002": "418", "S-3003": "425"})


def requisition_text(scenario: Scenario, run_date: date) -> str:
    return (f"生產課需要銅合金帶料 {scenario.material} {scenario.qty} kg，"
            f"{(run_date + timedelta(days=30)).isoformat()} 前到廠。")


def new_p2p_case(root: Path, scenario: Scenario, actions: list[dict[str, Any]], operator: str = OPERATOR) -> str:
    """Reset the ERP, move the simulated clock to now, then submit the requisition; returns the case id."""
    reader = Reader(root / "data", root / "scratch")
    reader.data_root.mkdir(parents=True)
    reader.reset_erp()
    # The seed clock starts in the past; the agent knows today's real date (same as D3, XAIOS-174).
    gap = int((datetime.now(UTC) - sim_now(root / "data")).total_seconds() // 3600)
    if gap >= 1:
        moved = tool(root / "data", "demo", "advance", "--hours", str(gap))
        actions.append(_action("clock", "setup", moved, hours=gap))
        if moved.returncode != 0:
            raise RuntimeError(f"cannot move the simulated clock: {moved.stderr.strip()}")
    # The budget period and the recent bank-account change follow the simulated date, in any year (XAIOS-210).
    aligned = tool(root / "data", "p2p_demo", "align-dates")
    if aligned.returncode != 0:
        raise RuntimeError(f"cannot align the seed dates: {aligned.stderr.strip()}")
    done = tool(root / "data", "p2p_demo", "requisition", "--requester", scenario.requester,
                "--text", requisition_text(scenario, datetime.now(UTC).date()), "--operator", operator)
    if done.returncode != 0:
        raise RuntimeError(f"requisition failed: {done.stderr.strip()}")
    return done.stdout.strip()


def _po(data: Path, case_id: str, status: str) -> str | None:
    rows = erp_query(data, "SELECT id FROM purchase_orders WHERE case_id = ? AND status = ?", (case_id, status))
    return rows[0]["id"] if rows else None


def _exists(data: Path, table: str, column: str, value: str) -> bool:
    # table and column are literals of this module, never input
    return bool(erp_query(data, f"SELECT 1 FROM {table} WHERE {column} = ?", (value,)))


def p2p_actions(scenario: Scenario) -> Callable[..., list[dict[str, Any]]]:
    """The ``next_actions`` of ``drive``: the first kind of human input that is due, else the payment clock."""

    def next_actions(root: Path, case_id: str, view: dict[str, Any], done: set[str], runner: Runner,
                     operator: str) -> list[dict[str, Any]]:
        data = root / "data"
        status = {s["step_id"]: s["status"] for s in view["steps"]}
        if scenario.stop_step and status.get(scenario.stop_step) == "done":  # failed, whatever else is open: stop paying
            raise HumanStop(f"step_not_stopped: {scenario.stop_step} is done; it must stop at {scenario.stop_exception}")
        if scenario.stop_exception and view["open_approvals"]:
            asked = ", ".join(a["id"] for a in view["open_approvals"])
            raise HumanStop(f"unexpected_approval: {asked}; this scenario must end before any approval")
        if view["open_exceptions"]:
            kinds = ", ".join(sorted({str(e.get("exception_type")) for e in view["open_exceptions"]}))
            raise HumanStop(f"open_exception: {kinds}")
        pending = [a for a in view["open_approvals"] if a["id"] not in done]
        for item in pending:
            action = (gateway_action(data, item["action_id"]) or {}).get("action_type")
            if action != PAYMENT_ACTION:
                raise HumanStop(f"unexpected_approval: {item['id']} for {action}; only {PAYMENT_ACTION} may be approved")
        if pending:
            out = []
            for item in pending:
                who = human_for_role(item["approver_role"])
                run = runner(data, "approve", item["id"], "--as", who, "--decision", "approved",
                             "--note", "P-B payment approval")
                out.append(_action("approval", item["id"], run, decided_by=who, role=item["approver_role"]))
            return out

        waiting = {step for step, state in status.items() if state == "waiting"}

        def give(kind: str, item: str, command: str, *args: str) -> dict[str, Any]:
            run = runner(data, "p2p_demo", command, "--case", case_id, *args, "--operator", operator)
            return _action(kind, item, run)

        if "rfq" in waiting:
            rfqs = erp_query(data, "SELECT r.id, e.supplier_ids FROM rfqs r JOIN sourcing_events e "
                             "ON e.id = r.sourcing_event_id WHERE r.case_id = ? AND r.status = 'sent'", (case_id,))
            for rfq in rfqs:
                replied = {q["supplier_id"] for q in erp_query(
                    data, "SELECT supplier_id FROM supplier_quotes WHERE rfq_id = ?", (rfq["id"],))}
                missing = [s for s in json.loads(rfq["supplier_ids"]) if s not in replied]
                unknown = [s for s in missing if s not in scenario.prices]
                if unknown:
                    raise HumanStop(f"unexpected_supplier: the scenario has no quote of {', '.join(unknown)}")
                if missing:
                    return [give("supplier_quote", f"{rfq['id']}:{s}", "supplier-quote", "--supplier", s,
                                 "--unit-price", scenario.prices[s],
                                 *(("--note", scenario.quote_notes[s]) if s in scenario.quote_notes else ()))
                            for s in missing]  # fmt: skip
        if "purchase_order" in waiting and (po := _po(data, case_id, "issued")):
            return [give("po_confirmation", po, "po-confirmation", "--po", po)]
        confirmed = _po(data, case_id, "confirmed")
        if "goods_receipt" in waiting and confirmed and not _exists(data, "delivery_notes", "po_id", confirmed):
            return [give("goods_delivery", confirmed, "goods-delivery", "--po", confirmed)]
        if "quality_inspection" in waiting:
            receipts = erp_query(data, "SELECT id FROM goods_receipts WHERE case_id = ? AND status = 'posted'", (case_id,))
            for receipt in receipts:
                if not _exists(data, "inspection_reports", "receipt_id", receipt["id"]):
                    return [give("inspection_result", receipt["id"], "inspection-result", "--receipt", receipt["id"])]
        if ("invoice_matching" in waiting and status.get("quality_inspection") == "done" and confirmed
                and not _exists(data, "inbound_invoices", "po_id", confirmed)):
            return [give("supplier_invoice", confirmed, "supplier-invoice", "--po", confirmed, *scenario.invoice_args)]
        if "payment_execution" in waiting:
            sent = erp_query(data, "SELECT id FROM bank_payments WHERE case_id = ? AND status = 'sent'", (case_id,))
            if sent:
                return [give("payment_confirmation", sent[0]["id"], "payment-confirmation", "--payment", sent[0]["id"])]
        # Only the due date of the payment is simulated; any other timeout means the run is stuck.
        return clock_step(root, {**view, "steps": [s for s in view["steps"] if s["step_id"] == "payment_proposal"]})

    return next_actions


def p2p_waiting(root: Path, case_id: str, module: str, args: tuple[str, ...]) -> bool:
    """True while the printed command of a P2P human step has not been run (manual mode)."""
    if module != "p2p_demo":
        return _waiting_for(root, case_id, module, args)
    data = root / "data"
    command = args[0]

    def arg(name: str) -> str:
        return args[args.index(name) + 1]

    if command == "supplier-quote":
        return not erp_query(data, "SELECT 1 FROM supplier_quotes WHERE case_id = ? AND supplier_id = ?",
                             (case_id, arg("--supplier")))
    if command == "po-confirmation":
        return _po(data, case_id, "issued") == arg("--po")
    if command == "goods-delivery":
        return not _exists(data, "delivery_notes", "po_id", arg("--po"))
    if command == "inspection-result":
        return not _exists(data, "inspection_reports", "receipt_id", arg("--receipt"))
    if command == "supplier-invoice":
        return not _exists(data, "inbound_invoices", "po_id", arg("--po"))
    return bool(erp_query(data, "SELECT 1 FROM bank_payments WHERE id = ? AND status = 'sent'", (arg("--payment"),)))


def idle_check(root: Path, args: argparse.Namespace, actions: list[dict[str, Any]]) -> dict[str, Any]:
    """With the exception untouched, move the clock past every due date and start the dispatcher again.

    Nothing may wake the agent. The result holds the run records before and after; no model call is expected.
    """
    before = [p.parent.name for p in records(root)]
    moved = tool(root / "data", "demo", "advance", "--hours", str(IDLE_DAYS * 24))
    actions.append(_action("clock", "idle_check", moved, hours=IDLE_DAYS * 24))
    if moved.returncode != 0:
        raise RuntimeError(f"cannot move the simulated clock: {moved.stderr.strip()}")
    started = datetime.now(UTC).isoformat()
    code = dispatch(root, Path(args.ledger), until_idle=False, iterations=IDLE_ITERATIONS, claude=args.claude)
    return {"started": started, "days": IDLE_DAYS, "iterations": IDLE_ITERATIONS, "dispatcher_exit": code,
            "runs_before": before, "runs_after": [p.parent.name for p in records(root)]}


def run_scenario(scenario: Scenario, args: argparse.Namespace) -> int:
    root = new_runset(Path(args.runs_root), f"pb-{scenario.name}")
    actions: list[dict[str, Any]] = []
    preflights: list[dict[str, Any]] = []
    case_id, exit_code, stop, rounds, status = "", None, "error", 0, None
    idle: dict[str, Any] | None = None

    def note_preflight(round_no: int) -> None:
        # The preflight is not in the cost ledger; keep what each dispatcher start reported about it.
        path = root / "data" / TENANT / "dispatcher" / "preflight.json"
        result = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        preflights.append({"round": round_no, **{k: result.get(k) for k in ("ok", "model_called", "attempts")}})

    try:
        operator = args.act_as or OPERATOR
        case_id = new_p2p_case(root, scenario, actions, operator)
        print(f"case {case_id}, run set {root}")
        exit_code, stop, rounds, status = drive(
            root, case_id, args, lambda view: "closed" if view["case"]["status"] == "closed" else None, actions,
            next_actions=p2p_actions(scenario), waiting=p2p_waiting, after_dispatch=note_preflight)
        if scenario.stop_exception and stop == scenario.goal:
            idle = idle_check(root, args, actions)
            note_preflight(rounds + 1)
            if idle["dispatcher_exit"] != 0 or idle["runs_after"] != idle["runs_before"]:
                stop = "idle_check_failed: the dispatcher failed or woke the agent"
    except BaseException as exc:
        stop, rounds = f"error: {type(exc).__name__}: {exc}", len(preflights)
        raise
    finally:
        write_runset(root, case_id, {
            "scenario": scenario.name, "human_actions": actions, "rounds": rounds, "final_status": status,
            "stop": stop, "dispatcher_exit": exit_code, "preflights": preflights,
            **({"idle_check": idle} if scenario.stop_exception else {}),
        })  # fmt: skip
        print(f"stop: {stop}, case status {status}, {rounds} rounds; runset {root / 'runset.json'}")
    return 0 if stop == scenario.goal else 1


def parser(description: str) -> argparse.ArgumentParser:
    out = argparse.ArgumentParser(description=description)
    out.add_argument("--runs-root", default=str(DEFAULT_RUNS_ROOT))
    out.add_argument("--ledger", default=str(DEFAULT_LEDGER))
    out.add_argument("--claude", help="claude executable (default: PATH)")
    out.add_argument("--max-rounds", type=int, default=MAX_ROUNDS)
    add_human_args(out)
    return out


def main(argv: list[str] | None = None) -> int:
    return run_scenario(P01, parser("Real agent via the dispatcher, P2P P01 to closed (XAIOS-195)").parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
