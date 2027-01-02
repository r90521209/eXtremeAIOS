"""What the outside world answers to a case the real agent handles: customer, supplier, inspection, bank, clock.

Spec: docs/specs/ops-console.md sections 5.6 and 5.18 (XAIOS-345, D77). The answers were written for the real-agent
runners (``tests/real_agent/run_s01_d3.py``, ``run_p01_pb.py``), which import them from here. The demo console gives
them through :class:`Outside`, each one only when the matching step is ``waiting`` for it and the ERP document it
answers exists.

**This module decides no approval.** It has no function that does and it imports nothing that does: a person decides
on the screen. It writes only through the demo command-line tools (``aios.tools.demo``, ``aios.tools.p2p_demo``) and
``dispatcher/parked.json``, which only ever makes the dispatcher wake less.
"""

from __future__ import annotations

import json
import math
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, closing, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aios.adapters.erp.mock import db as erp_db
from aios.adapters.erp.mock import read_tools
from aios.console.mcp_agent import TENANT, server_env, tool
from aios.console.sources import ReadOnlyTracker
from aios.dispatcher.launch import running_path
from aios.dispatcher.run import park

__all__ = ["HumanStop", "Outside", "OutsideCase", "action_entry", "clock_step", "customer_inputs", "erp_query",
           "exists", "po_of", "run_tool", "sim_now", "supplier_inputs"]

OPERATOR = "demo-operator"
POLL_SECONDS = 1.0
_HALTED = "halted: the command was not run"
_SETTLED = ("resolved", "closed", "cancelled")  # exception statuses that no longer stop a case

Runner = Callable[..., "subprocess.CompletedProcess[str]"]  # runner(data_root, module, *args)
ClockTurn = Callable[[], AbstractContextManager[tuple[bool, str | None]]]  # (free, what it waits for)


class HumanStop(Exception):
    """Something no stand-in answer may respond to; the message is the stop reason."""


def run_tool(data_root: Path, module: str, *args: str) -> subprocess.CompletedProcess[str]:
    """``python -m aios.tools.<module> <args>`` on ``data_root``."""
    return tool(server_env(data_root), module, *args)


def erp_query(data_root: Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Rows of a read-only query on the ERP database of ``data_root``."""
    database = Path(data_root) / TENANT / "erp.sqlite"
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=erp_db.BUSY_TIMEOUT_SECONDS)) as con:
        con.row_factory = sqlite3.Row
        return [dict(r) for r in con.execute(sql, params).fetchall()]


def sim_now(data_root: Path) -> datetime:
    row = erp_query(data_root, "SELECT sim_time FROM clock WHERE id = 1")[0]["sim_time"]
    return datetime.fromisoformat(str(row)).astimezone(UTC)


def action_entry(kind: str, item: str, result: subprocess.CompletedProcess[str], **extra: Any) -> dict[str, Any]:
    return {"kind": kind, "item": item, "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "ok": result.returncode == 0, "output": (result.stdout + result.stderr).strip(), **extra}


# --- O2C: the customer ---------------------------------------------------------------------------


def customer_inputs(data_root: Path, case_id: str, done: set[str], runner: Runner, operator: str, customer: str,
                    waiting: set[str] | None = None) -> list[dict[str, Any]]:
    """The first kind of customer answer that is due (empty: none).

    ``waiting`` are the ids of the steps that are waiting now; an answer is given only when its step is one of them.
    ``None`` (the runners, which ask only while no agent runs) does not look at the steps.
    """

    def expected(step_id: str) -> bool:
        return waiting is None or step_id in waiting

    quotes = erp_query(data_root, "SELECT id FROM quotations WHERE case_id = ? AND status = 'issued'", (case_id,))
    quotes = [q for q in quotes if q["id"] not in done]
    if quotes and expected("quote"):
        run = runner(data_root, "demo", "customer-input", "accept-quote", "--case", case_id, "--operator", operator,
                     "--quotation", quotes[0]["id"])
        return [action_entry("accept_quote", quotes[0]["id"], run)]
    shipments = erp_query(data_root, "SELECT id FROM shipments WHERE case_id = ? AND status = 'released'", (case_id,))
    shipments = [s for s in shipments if s["id"] not in done]
    if shipments and expected("shipment"):
        return [action_entry("confirm_receipt", s["id"],
                             runner(data_root, "demo", "customer-input", "confirm-receipt", "--shipment", s["id"],
                                    "--operator", operator)) for s in shipments]
    invoices = erp_query(data_root, "SELECT i.id, i.invoice_no, i.total_twd FROM invoices i JOIN ar_items a "
                         "ON a.invoice_id = i.id WHERE i.case_id = ? AND a.open_twd > 0", (case_id,))
    invoices = [i for i in invoices if i["id"] not in done]
    if invoices and expected("receivable"):
        return [action_entry("customer_payment", i["id"],
                             runner(data_root, "demo", "customer-input", "customer-payment", "--customer", customer,
                                    "--amount", str(i["total_twd"]), "--reference", i["invoice_no"]),
                             amount=i["total_twd"]) for i in invoices]
    return []


# --- the simulated clock -------------------------------------------------------------------------


def clock_due(data_root: Path, steps: Sequence[Mapping[str, Any]]) -> tuple[datetime, datetime, str] | None:
    """``(now, wake time, step id)`` of the nearest future ``wake_at`` of a waiting step; ``None`` when there is none."""
    now = sim_now(data_root)
    due = []
    for step in steps:
        if step["status"] == "waiting" and step.get("wake_at"):
            at = datetime.fromisoformat(str(step["wake_at"])).astimezone(UTC)
            if at > now:
                due.append((at, step["step_id"]))
    return (now, *min(due)) if due else None


def clock_step(data_root: Path, steps: Sequence[Mapping[str, Any]], runner: Runner = run_tool) -> list[dict[str, Any]]:
    """Advance the simulated clock to the nearest future ``wake_at`` of a waiting step (simulation, not a person)."""
    due = clock_due(data_root, steps)
    if due is None:
        return []
    now, at, step_id = due
    hours = max(1.0, math.ceil((at - now).total_seconds() / 3600))
    run = runner(data_root, "demo", "advance", "--hours", str(hours))
    return [action_entry("clock", step_id, run, hours=hours)]


# --- P2P: the suppliers, the inspection, the bank -------------------------------------------------


def po_of(data_root: Path, case_id: str, status: str) -> str | None:
    rows = erp_query(data_root, "SELECT id FROM purchase_orders WHERE case_id = ? AND status = ?", (case_id, status))
    return rows[0]["id"] if rows else None


def exists(data_root: Path, table: str, column: str, value: str) -> bool:
    # table and column are literals of this code, never input
    return bool(erp_query(data_root, f"SELECT 1 FROM {table} WHERE {column} = ?", (value,)))


def supplier_inputs(data_root: Path, case_id: str, status: Mapping[str, str], prices: Mapping[str, str],
                    quote_notes: Mapping[str, str], invoice_args: Sequence[str], runner: Runner,
                    operator: str) -> list[dict[str, Any]]:
    """The first kind of supplier, inspection or bank answer that is due (empty: none).

    ``status`` is the status of each step by step id. Raises :class:`HumanStop` for a supplier without a quote here.
    """
    waiting = {step for step, state in status.items() if state == "waiting"}

    def give(kind: str, item: str, command: str, *args: str) -> dict[str, Any]:
        run = runner(data_root, "p2p_demo", command, "--case", case_id, *args, "--operator", operator)
        return action_entry(kind, item, run)

    if "rfq" in waiting:
        rfqs = erp_query(data_root, "SELECT r.id, e.supplier_ids FROM rfqs r JOIN sourcing_events e "
                         "ON e.id = r.sourcing_event_id WHERE r.case_id = ? AND r.status = 'sent'", (case_id,))
        for rfq in rfqs:
            replied = {q["supplier_id"] for q in erp_query(
                data_root, "SELECT supplier_id FROM supplier_quotes WHERE rfq_id = ?", (rfq["id"],))}
            missing = [s for s in json.loads(rfq["supplier_ids"]) if s not in replied]
            unknown = [s for s in missing if s not in prices]
            if unknown:
                raise HumanStop(f"unexpected_supplier: the scenario has no quote of {', '.join(unknown)}")
            if missing:
                return [give("supplier_quote", f"{rfq['id']}:{s}", "supplier-quote", "--supplier", s,
                             "--unit-price", prices[s],
                             *(("--note", quote_notes[s]) if s in quote_notes else ()))
                        for s in missing]  # fmt: skip
    if "purchase_order" in waiting and (po := po_of(data_root, case_id, "issued")):
        return [give("po_confirmation", po, "po-confirmation", "--po", po)]
    confirmed = po_of(data_root, case_id, "confirmed")
    if "goods_receipt" in waiting and confirmed and not exists(data_root, "delivery_notes", "po_id", confirmed):
        return [give("goods_delivery", confirmed, "goods-delivery", "--po", confirmed)]
    if "quality_inspection" in waiting:
        receipts = erp_query(data_root, "SELECT id FROM goods_receipts WHERE case_id = ? AND status = 'posted'",
                             (case_id,))
        for receipt in receipts:
            if not exists(data_root, "inspection_reports", "receipt_id", receipt["id"]):
                return [give("inspection_result", receipt["id"], "inspection-result", "--receipt", receipt["id"])]
    if ("invoice_matching" in waiting and status.get("quality_inspection") == "done" and confirmed
            and not exists(data_root, "inbound_invoices", "po_id", confirmed)):
        return [give("supplier_invoice", confirmed, "supplier-invoice", "--po", confirmed, *invoice_args)]
    if "payment_execution" in waiting:
        sent = erp_query(data_root, "SELECT id FROM bank_payments WHERE case_id = ? AND status = 'sent'", (case_id,))
        if sent:
            return [give("payment_confirmation", sent[0]["id"], "payment-confirmation", "--payment", sent[0]["id"])]
    return []


# --- the loop of the demo console ----------------------------------------------------------------


_LABELS = {
    "accept_quote": "客戶接受報價", "confirm_receipt": "客戶簽收", "customer_payment": "客戶付款", "clock": "模擬時鐘",
    "supplier_quote": "供應商報價", "po_confirmation": "供應商確認訂單", "goods_delivery": "供應商到貨",
    "inspection_result": "品檢結果", "supplier_invoice": "供應商發票", "payment_confirmation": "銀行付款確認",
}


@dataclass
class OutsideCase:
    """One real-agent case of this start of the console and what its outside parties say."""

    case_id: str
    process: str  # o2c | p2p
    customer: str = ""
    prices: Mapping[str, str] = field(default_factory=dict)
    quote_notes: Mapping[str, str] = field(default_factory=dict)
    invoice_args: tuple[str, ...] = ()
    park_after: str | None = None  # the step after which the case is parked (S04 ends at the shipment)
    done: set[str] = field(default_factory=set)  # items already answered
    parked: bool = False
    queued: str | None = None  # the approval of a script case the clock step waits for (XAIOS-354)
    failed: str | None = None


class Outside:
    """One thread that looks at the agent cases and gives the answers that are due.

    The process must already run on ``data_root`` (the ERP and the tracker are read through its context).
    """

    def __init__(self, data_root: Path, poll_seconds: float = POLL_SECONDS,
                 clock_turn: ClockTurn = lambda: nullcontext((True, None))) -> None:
        self.data_root = data_root
        self.clock_turn = clock_turn  # asked before every clock step: script cases share the clock
        self.base = data_root / TENANT
        self.poll_seconds = poll_seconds
        self.cases: dict[str, OutsideCase] = {}
        self._closing = threading.Event()
        self._paused = threading.Event()
        self._busy = threading.Lock()  # held while the thread works on one case
        self._current = ""  # the case the thread works on
        self._threads: list[threading.Thread] = []

    def add(self, case: OutsideCase) -> None:
        self.cases[case.case_id] = case
        if not self._threads:
            self._start()

    def pause(self) -> None:
        """Give no new answer and no clock step from now on; a command that is running finishes."""
        self._paused.set()

    def busy(self, deadline: float) -> list[str]:
        """After :meth:`pause`: the case still being worked on at ``deadline`` (``time.monotonic``), else none."""
        if self._busy.acquire(timeout=max(0.0, deadline - time.monotonic())):
            self._busy.release()
            return []
        return [self._current]

    def resume(self) -> None:
        """Undo :meth:`pause` and :meth:`close`: answers are given again."""
        self._paused.clear()
        if self._closing.is_set():
            self._closing = threading.Event()  # a thread that was told to end keeps its own, set one
            if self.cases:
                self._start()

    def close(self, timeout: float = 150) -> list[str]:  # 150: longer than the time limit of one command
        """End the thread; the case it still works on after ``timeout`` seconds, else none."""
        self._closing.set()
        deadline = time.monotonic() + timeout
        for thread in self._threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        return [self._current] if self._threads else []

    def _start(self) -> None:
        thread = threading.Thread(target=self._loop, args=(self._closing,), name="outside", daemon=True)
        self._threads.append(thread)
        thread.start()

    def _command(self, data_root: Path, module: str, *args: str) -> subprocess.CompletedProcess[str]:
        if self._paused.is_set() or self._closing.is_set():
            return subprocess.CompletedProcess([], -1, _HALTED, "")
        return run_tool(data_root, module, *args)

    def _loop(self, closing: threading.Event) -> None:
        while not closing.wait(self.poll_seconds):
            for case in list(self.cases.values()):
                with self._busy:
                    if closing.is_set() or case.failed:
                        continue
                    self._current = case.case_id
                    try:
                        self._park_due()  # also while paused: parking only makes the dispatcher wake less
                        if not self._paused.is_set():
                            case.queued = self._step(case)
                    except HumanStop as exc:
                        print(f"console: {exc}", file=sys.stderr, flush=True)
                        case.failed = "出現示範資料沒有準備回應的供應商"
                    except subprocess.TimeoutExpired:
                        case.failed = "模擬外部回應逾時"
                    except Exception as exc:  # noqa: BLE001 - class only; a read that failed is tried again
                        print(f"console: {type(exc).__name__} answering an agent case", file=sys.stderr, flush=True)

    def _step(self, case: OutsideCase) -> str | None:
        """Give what is due; returns what a due clock step waits for, else ``None``."""
        tracker = ReadOnlyTracker()
        if tracker.get(case.case_id)["status"] != "open":
            return None
        if any(e["status"] not in _SETTLED for e in tracker.search(type="exception", case_id=case.case_id)):
            return None
        steps = tracker.search(type="step", case_id=case.case_id)
        status = {s["step_id"]: s["status"] for s in steps}
        if case.park_after and status.get(case.park_after) == "done":  # ended: parked by _park_due, no more answers
            return None
        if self._run_of(case.case_id):
            return None
        queued: str | None = None
        if case.process == "p2p":
            taken = supplier_inputs(self.data_root, case.case_id, status, case.prices, case.quote_notes,
                                    case.invoice_args, self._command, OPERATOR)
        else:
            waiting = {step for step, state in status.items() if state == "waiting"}
            taken = customer_inputs(self.data_root, case.case_id, case.done, self._command, OPERATOR, case.customer,
                                    waiting)  # fmt: skip
        if not taken and not self._any_run() and not self._event_pending(case.case_id, steps):
            timed = steps if case.process == "o2c" else [s for s in steps if s["step_id"] == "payment_proposal"]
            if clock_due(self.data_root, timed):
                with self.clock_turn() as (free, queued):
                    if free:
                        taken = clock_step(self.data_root, timed, self._command)
        for entry in taken:
            if entry["output"] == _HALTED:  # not run: neither given nor failed
                continue
            if not entry["ok"]:
                case.failed = f"模擬外部回應失敗（{_LABELS[entry['kind']]}）"
                print(f"console: {entry['kind']} for an agent case failed", file=sys.stderr, flush=True)
            elif entry["kind"] != "clock":
                case.done.add(entry["item"])
        return queued

    def _run_of(self, case_id: str) -> bool:
        """An agent run of this case is in progress (its lock is held, or the running marker names it)."""
        if (self.base / "locks" / f"{case_id}.lock").exists():
            return True
        try:
            return json.loads(running_path(self.data_root, TENANT).read_text(encoding="utf-8"))["case_id"] == case_id
        except FileNotFoundError:
            return False
        except (OSError, ValueError, KeyError, TypeError):
            return True  # unreadable: assume it is this case

    def _any_run(self) -> bool:
        return running_path(self.data_root, TENANT).exists() or any((self.base / "locks").glob("*.lock"))

    def _event_pending(self, case_id: str, steps: Sequence[Mapping[str, Any]]) -> bool:
        """An answer is in the ERP and the dispatcher has not taken it yet: time must not move past it."""
        wanted = {t for s in steps if s["status"] == "waiting" for t in s.get("wake_on") or []}
        if not wanted:
            return False
        try:
            state = json.loads((self.base / "dispatcher" / "state.json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {}
        consumed = set(state.get("consumed_events") or [])
        events = read_tools.get_events(case_id=case_id)["events"]
        return any(e["type"] in wanted and e["seq"] not in consumed for e in events)

    def _park_due(self) -> None:
        """Park every case whose end step is done, also while its run is still going."""
        tracker = ReadOnlyTracker()
        for case in list(self.cases.values()):
            if case.park_after and not case.parked and not case.failed and any(
                    s["step_id"] == case.park_after and s["status"] == "done"
                    for s in tracker.search(type="step", case_id=case.case_id)):  # fmt: skip
                self._park(case)

    def _park(self, case: OutsideCase) -> None:
        """Add the case to ``dispatcher/parked.json``: the dispatcher never wakes it again."""
        try:
            park(self.base, [case.case_id])
        except ValueError:
            case.failed = "暫停清單讀不到，派工程式不會喚醒任何案件"
            return
        case.parked = True
