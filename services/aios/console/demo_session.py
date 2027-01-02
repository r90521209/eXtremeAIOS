"""The demo session of the operator console: start the demo cases (XAIOS-317 scripted, XAIOS-345 real agent) and
reset (XAIOS-346).

Spec: docs/specs/ops-console.md sections 5.6, 5.14, 5.17 and 5.18. Created by
:class:`aios.console.server.ConsoleService` in demo mode only. The scripts run in this process on the console's own data
directory; real-agent cases are woken by the dispatcher, a child process (``dispatcher_process``), and their outside
parties answer through ``outside``. The environment of the process is never changed. The session is the
:class:`aios.console.demo_round.RoundComponent` of all three. Creating it writes nothing: a round of the demo's own is
made by ``demo_round``; a directory the demo did not create gets its ERP seeded at the first start of a case.

A case is started only when it can reach its end: the checks below read the ERP and the tracker and refuse to open a
case. A real-agent case is also refused until the caller confirms the estimate and the amount already spent, and when
the budget of this start does not hold one more run. They loosen no control; the gateway checks every action as before.
No code here decides an approval. One lock serialises "check, then start".
"""

from __future__ import annotations

import json
import math
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

import yaml

from aios.adapters.erp.mock import db as erp_db
from aios.adapters.erp.mock import read_tools
from aios.adapters.tracker.local import DB_FILENAME
from aios.common.filelock import FileLock, LockTimeout
from aios.console.demo_catalog import (
    AGENT_CASES,
    CATALOG,
    MODE_AGENT,
    MODE_SCRIPT,
    DemoCase,
    Purchase,
    Stock,
)
from aios.console.demo_round import RoundError
from aios.console.dispatcher_process import RUNNING as DISPATCHER_RUNNING
from aios.console.dispatcher_process import STOPPED as DISPATCHER_STOPPED
from aios.console.dispatcher_process import DemoDispatcher, DispatcherStatus
from aios.console.mcp_agent import TENANT, McpAgent, server_env, tool
from aios.console.mcp_p2p_agent import P2pMcpAgent
from aios.console.outside import Outside, OutsideCase, sim_now
from aios.console.script_mode import (
    DONE,
    FAILED,
    QUEUED,
    REJECTED,
    RUNNING,
    STOPPED,
    TERMINAL,
    WAITING,
    ScriptRunner,
)
from aios.console.scripts import SCRIPTS
from aios.console.server import ConsoleService, DemoError, DemoRequest
from aios.console.sources import ReadOnlyTracker
from aios.dispatcher import launch
from aios.dispatcher.run import DEMO_LOCK, park

__all__ = ["CAP_USD", "DemoSession"]

CAP_USD = 20.0  # owner decision D77: real-agent spending of one start of the console; code, not configuration
READY_TIMEOUT = 170.0  # the console page waits 180 s for the answer to a start
USED_UP = "本次啟動的真實 Agent 額度已用完"
AMOUNTS_NOT_CONFIRMED = "要先確認目前顯示的預估花費和已花金額，請看最新的數字再確認一次"
#: POST /demo/reset only with ``{"confirm": true}``; the console asks the person first.
RESET_NOT_CONFIRMED = "需要確認（confirm: true）才能重來"
RESET_WAITING = "系統要重來，這件案件沒有開；請在重來結束後再啟動一次"
KILLED_DISPATCHER_WAIT = 20.0  # longer than the 15 s a dispatcher gives itself to end after its console is gone
STILL_ENDING = "上一次啟動的派工程式還沒有結束，沒有搬動資料；請稍等一下再啟動一次"
RESET_HINT = "請按重來"
DISCARD_MINIMUM_SECONDS = 15.0
UNREADABLE = "暫時讀不到系統資料，無法開案"
_BUDGET_STEP = "budget_check"
_STEP_SETTLED = ("done", "cancelled")  # cancelled: the step was skipped
_EXCEPTION_SETTLED = ("resolved", "closed", "cancelled")
_ROLES = {"sales_manager": "業務經理", "credit_manager": "信用主管", "finance_manager": "財務經理",
          "accounting_manager": "會計主管", "controller": "會計主管", "budget_owner": "預算負責人",
          "procurement_manager": "採購主管", "operations_manager": "營運主管", "quality_manager": "品保主管",
          "cfo": "財務長"}  # fmt: skip
_EXCEPTIONS = {"suspected_injection": "疑似注入", "suspected_fraud": "疑似詐騙", "approval_rejected": "核准被退回"}


def _erp(answer: dict[str, Any]) -> dict[str, Any]:
    if "error" in answer:
        raise DemoError(409, UNREADABLE)
    return answer


def _same_cents(given: Any, current: float) -> bool:
    return (isinstance(given, int | float) and not isinstance(given, bool) and abs(given) < 1e9
            and math.isfinite(given) and round(given * 100) == round(current * 100))  # fmt: skip


class DemoSession:
    """The cases this start of the console opened, the script runner, the dispatcher and the outside answers."""

    name = "示範腳本"

    def __init__(self, service: ConsoleService) -> None:
        self._service = service
        self._rounds = service.rounds
        context = service.context
        self.tenant = context.tenant
        self.data_dir = context.data_dir  # <data root>/<tenant>
        root = context.data_dir.parent
        self.runner = self._new_runner()
        # One ledger and one runs directory per start, outside the tenant directory: a reset does not zero the spending.
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ") + "-" + secrets.token_hex(2)
        self.ledger = root / f"demo-ledger-{stamp}.jsonl"
        self.runs_dir = root / f"demo-runs-{stamp}"
        self.dispatcher = self._new_dispatcher()
        self.outside = self._new_outside()
        self._restart_dispatcher = False  # a reset stopped it; kept until it runs again
        if self._rounds is not None:
            self._rounds.before_move = self.settle_killed_start
        self.estimates = {str(k): float(v) for k, v in service.console_cfg["demo"]["agent_estimates_usd"].items()}
        budget = yaml.safe_load(launch.DISPATCHER_YAML.read_text(encoding="utf-8"))["budget"]
        self.per_run = float(budget["per_run_usd"])
        self._lock = threading.Lock()
        self._cases: list[tuple[str, str, str]] = []  # (case id, catalog key, mode), in the order they were started
        self._closed = False

    def _new_runner(self) -> ScriptRunner:
        return ScriptRunner(self.data_dir.parent, self.data_dir / "demo" / "logs", SCRIPTS,
                            names={key: case.name for key, case in CATALOG.items()})

    def _new_outside(self) -> Outside:
        """The outside answers; the clock steps they make take turns with the stages of the current script runner."""
        return Outside(self.data_dir.parent, clock_turn=self.runner.clock_turn)

    def _new_dispatcher(self) -> DemoDispatcher:
        return DemoDispatcher(self.data_dir.parent, self.tenant, self.ledger, self.runs_dir, CAP_USD)

    def settle_killed_start(self) -> None:
        """Before an earlier demo directory is moved: wait for a dispatcher of a killed console, then pay for its run.

        The run goes to the ledger of the start it belongs to (``running.json`` names it), never to this start's.
        """
        root = self.data_dir.parent
        try:
            with FileLock(root / DEMO_LOCK, timeout=KILLED_DISPATCHER_WAIT):
                running = launch.running_path(root, self.tenant)
                if running.is_file():
                    launch.settle_leftover(running, self._ledger_of(running), self.per_run)
        except LockTimeout as exc:
            raise RoundError(409, STILL_ENDING) from exc
        except OSError as exc:
            print(f"console: {type(exc).__name__} settling an earlier run", file=sys.stderr, flush=True)
            raise RoundError(500, "無法記下上次中斷的真實 Agent 花費，沒有搬動資料；請稍後再啟動一次") from exc

    def _ledger_of(self, running: Path) -> Path:
        """The demo ledger a left-over run names; only a ledger file of the data root is accepted."""
        root = self.data_dir.parent
        try:
            named = Path(json.loads(running.read_text(encoding="utf-8"))["ledger"])
            if named.parent.resolve() == root.resolve() and fnmatch(named.name, "demo-ledger-*.jsonl"):
                return named
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return root / "demo-ledger-unattributed.jsonl"

    def close(self) -> None:
        with self._lock:  # a case that is being started is there when the runner stops
            self._closed = True
            self.dispatcher.close()  # first: nothing spends after this
            self.outside.close()
            self.runner.close()

    # --- for the launcher (XAIOS-347) ------------------------------------------------------------

    def start_dispatcher(self) -> bool:
        """Start the dispatcher before the first real-agent case, so that its preflight is over by then.

        Nobody has confirmed a cost here, so it must find nothing to wake: earlier agent cases are parked as before a
        start of a case, and with an open case that has no handler marker it is not started (False).
        """
        # Through the gate, like a request: a reset must not move the data under this start.
        with self._service.gate.request() as entered, self._lock:
            if not entered:
                raise DemoError(409, RESET_WAITING)
            self._check_open()
            self._check_budget()
            self.runner.prepare()  # the ERP is there before the dispatcher starts
            self._park_unknown_agent_cases()
            if (self.data_dir / DB_FILENAME).exists() and any(
                    not (item.get("facts") or {}).get("handler")
                    for item in ReadOnlyTracker().search(type="case", status=["open"])):  # fmt: skip
                return False
            self._check_open()
            self.dispatcher.start()
        return True

    def begin_shutdown(self) -> None:
        """The console is about to close: open no case any more and stop whatever can spend, at once.

        It does not wait for the session's lock: closing a console window on Windows leaves only a few seconds.
        """
        self._closed = True
        self.dispatcher.close()

    # --- the round hook (demo_round.RoundComponent): the requests are drained before any of these -------

    def running_agents(self) -> list[str]:
        """The run the dispatcher is in (``running.json``); a script is not a real agent."""
        if not self.dispatcher.alive():
            return []
        try:
            running = launch.running_path(self.data_dir.parent, self.tenant)
            return self._named([str(json.loads(running.read_text(encoding="utf-8"))["case_id"])], "真實 Agent")
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError):
            return ["真實 Agent（執行中的案件讀不到）"]

    def halt(self, deadline: float) -> list[str]:
        # The dispatcher goes on: a reset that is given up here must not have killed, and paid for, a run.
        self.outside.pause()  # first: no new answer while the scripts finish their stages
        scripts = self.runner.pause(deadline)
        return self._named(scripts + self.outside.busy(deadline))

    def discard(self, deadline: float) -> list[str]:
        # halt shares the deadline and may have used it up: the threads still get their time to end
        def left() -> float:
            return max(DISCARD_MINIMUM_SECONDS, deadline - time.monotonic())

        busy = self.runner.close(left())
        busy += self.outside.close(left())
        if busy:
            return self._named(busy)
        self._restart_dispatcher = self._restart_dispatcher or self.dispatcher.alive()
        self.dispatcher.stop()  # last: it charges the run it was in
        return []

    def resume(self) -> None:
        with self._lock:
            if self._closed:  # the console ended while the reset was given up: nothing goes on
                return
            self.runner.resume()
            self.outside.resume()
            self._start_dispatcher_again()

    def restart(self) -> None:
        with self._lock:
            self.runner = self._new_runner()
            self.outside = self._new_outside()
            self.dispatcher = self._new_dispatcher()
            self._cases = []
            self._start_dispatcher_again()

    def _start_dispatcher_again(self) -> None:
        """Start the dispatcher a reset stopped, when the round is complete, the console open and money left."""
        assert self._rounds is not None
        if not self._restart_dispatcher or self._closed or self._rounds.problem is not None:
            return  # an incomplete round: starting would write a directory without the marker
        try:
            if not self._used_up(self._spent()):
                self.dispatcher.start()  # now, so that the preflight is over early
            self._restart_dispatcher = False
        except Exception as exc:  # noqa: BLE001 - class only; the next confirmed case starts it
            print(f"console: {type(exc).__name__} restarting the dispatcher", file=sys.stderr, flush=True)

    def _named(self, case_ids: list[str], other: str = "示範腳本") -> list[str]:
        keys = {case_id: key for case_id, key, _ in list(self._cases)}
        return [f"{CATALOG[keys[c]].name if c in keys else other}（案件 {c}）" for c in case_ids]

    # --- POST /demo/cases ------------------------------------------------------------------------

    def create_case(self, request: DemoRequest) -> dict[str, Any]:
        body = request.body
        key = body.get("case") if isinstance(body, dict) else None
        case = CATALOG.get(key) if isinstance(key, str) else None
        if case is None:
            raise DemoError(400, "沒有這個示範案件")
        mode = body.get("mode")
        if mode not in case.modes:
            raise DemoError(400, "這個案件沒有這種模式")
        if self.tenant != TENANT:
            raise DemoError(409, "目前的租戶沒有示範腳本")
        case_id = self._start_agent(case, body.get("confirm")) if mode == MODE_AGENT else self._start_script(case)
        return {"case_id": case_id, "case": case.key}

    def _start_script(self, case: DemoCase) -> str:
        with self._lock:
            self._check_open()
            try:
                self.runner.prepare()  # seeds the ERP of a new data directory, so that the check has something to read
                self._check_can_finish(case)
                case_id = self.runner.start(case.key)
            except (AssertionError, sqlite3.Error, subprocess.TimeoutExpired) as exc:  # a demo command or the ERP failed
                # More than the class: the command's own error line says why, and only this window shows it (masked).
                print(f"console: opening {case.key}: {self._service.redactor().scrub(str(exc))[-500:]}",
                      file=sys.stderr, flush=True)  # fmt: skip
                # A purchase whose ERP half failed is left without a requisition and would refuse every later purchase.
                left = case.process == "p2p" and self._unfinished_purchase() is not None
                raise DemoError(409, "開案只完成一半，請按重來" if left
                                else "開案沒有成功，請再按一次；還是不行就按重來") from exc  # fmt: skip
            self._cases.append((case_id, case.key, MODE_SCRIPT))
        return case_id

    def _start_agent(self, case: DemoCase, confirm: Any) -> str:
        """Confirmed amounts, budget, stock, a dispatcher whose preflight passed, then the case: in that order."""
        with self._lock:
            self._check_open()
            self._check_confirmed(case.key, confirm)
            self._check_budget()
            self.runner.prepare()  # the ERP is there before the dispatcher starts
            self._check_can_finish(case)
            self._park_unknown_agent_cases()  # before it starts: it must not wake cases of an earlier start
            self.dispatcher.start()
        # Not under the lock: scripted cases go on meanwhile. A reset ends the wait: it waits for this request.
        self.dispatcher.wait_ready(READY_TIMEOUT, self._service.gate.is_shut)
        if self._service.gate.is_shut():
            raise DemoError(409, RESET_WAITING)
        with self._lock:
            self._check_open()
            self._check_confirmed(case.key, confirm)  # the spent amount may have moved during the wait
            self._check_budget()
            self._check_can_finish(case)
            status = self.dispatcher.status()
            if status.state != DISPATCHER_RUNNING:
                raise DemoError(409, status.reason or "派工程式的預檢還沒完成，請稍後再試")
            return self._open_or_park(case)

    def _park_unknown_agent_cases(self) -> None:
        """Park every open real-agent case this start did not open: it would spend this start's money, unseen.

        Cases without a handler marker stay as the dispatcher's rules say. Refused when the list cannot be read or
        written.
        """
        try:
            known = {case_id for case_id, _, _ in self._cases}
            unknown = []
            if (self.data_dir / DB_FILENAME).exists():
                unknown = [item["id"] for item in ReadOnlyTracker().search(type="case", status=["open"])
                           if (item.get("facts") or {}).get("handler") == MODE_AGENT and item["id"] not in known]
            park(self.data_dir, unknown)
        except Exception as exc:  # class only; nothing starts
            print(f"console: {type(exc).__name__} parking earlier cases", file=sys.stderr, flush=True)
            raise DemoError(409, "無法確認以前的真實 Agent 案件已暫停，沒有啟動；請按重來") from exc

    def _open_or_park(self, case: DemoCase) -> str:
        """Open the case; when that fails, whatever it left in the tracker is parked before the refusal."""
        try:
            return self._open_agent_case(case)
        except Exception as exc:  # class only
            print(f"console: {type(exc).__name__} opening an agent case", file=sys.stderr, flush=True)
            try:
                self._park_unknown_agent_cases()
            except DemoError:
                self.dispatcher.stop()  # the half-opened case could not be parked: nothing may wake it
                raise
            raise DemoError(409, "開案失敗，留下的案件已暫停、不會再處理；請先看已花金額，再按重來") from exc

    def _check_open(self) -> None:
        if self._closed:
            raise DemoError(409, "系統正在關閉")

    def _check_can_finish(self, case: DemoCase) -> None:
        reason = self._refusal(case)
        if reason is not None:
            raise DemoError(409, reason)

    def _spent(self) -> float:
        return launch.cumulative_usd(self.ledger, cap_usd=CAP_USD)

    def _used_up(self, spent: float) -> bool:
        """The dispatcher's own rule: no run that could take the total over the cap is started."""
        return spent >= CAP_USD or spent + self.per_run > CAP_USD

    def _amounts(self, key: str) -> dict[str, float]:
        return {"estimate_usd": self.estimates[key], "spent_usd": round(self._spent(), 2), "cap_usd": CAP_USD}

    def _check_confirmed(self, key: str, confirm: Any) -> None:
        amounts = self._amounts(key)
        if not (isinstance(confirm, dict) and _same_cents(confirm.get("estimate_usd"), amounts["estimate_usd"])
                and _same_cents(confirm.get("spent_usd"), amounts["spent_usd"])):
            raise DemoError(409, AMOUNTS_NOT_CONFIRMED, amounts)

    def _check_budget(self) -> None:
        if self._used_up(self._spent()):
            raise DemoError(409, USED_UP)

    def _open_agent_case(self, case: DemoCase) -> str:
        """Open the case with the ``agent`` handler marker in the same write, and register its outside answers."""
        data = AGENT_CASES[case.key]
        root = self.data_dir.parent
        suffix = uuid.uuid4().hex[:8]
        if case.process == "o2c":
            inquiry = {"raw_text": data.inquiry, "channel": "email", "customer_id": data.customer}
            case_id = McpAgent(root, data_root=root).create_case(
                data.title, inquiry, handler=MODE_AGENT, key=f"demo-agent:{case.key}:{suffix}")
        else:
            # As for the scripted cases: the budget period follows the simulated date (XAIOS-210).
            if tool(server_env(root), "p2p_demo", "align-dates").returncode != 0:
                raise RuntimeError("align-dates failed")
            needed = max(sim_now(root).date(), datetime.now(UTC).date()) + timedelta(days=30)
            case_id = P2pMcpAgent(root, data_root=root).requisition_command(
                data.requisition.format(needed=needed.isoformat()), handler=MODE_AGENT, title=data.title)
        self.outside.add(OutsideCase(
            case_id, case.process, customer=data.customer, prices=data.prices, quote_notes=data.quote_notes,
            invoice_args=data.invoice_args, park_after=data.park_after))  # fmt: skip
        self._cases.append((case_id, case.key, MODE_AGENT))  # after outside.add: the state reads it from there
        return case_id

    # --- POST /demo/reset ------------------------------------------------------------------------

    def reset(self, request: DemoRequest) -> dict[str, Any]:
        if not (isinstance(request.body, dict) and request.body.get("confirm") is True):
            raise DemoError(400, RESET_NOT_CONFIRMED)
        assert self._rounds is not None
        try:
            self._rounds.reset()
        except RoundError as exc:
            raise DemoError(exc.status, exc.reason) from exc
        return {"reset": True}

    # --- GET /demo/state -------------------------------------------------------------------------

    def state(self, request: DemoRequest) -> dict[str, Any]:
        """The catalog, whether each case can be started and why not, the dispatcher and the cases of this start."""
        assert self._rounds is not None
        problem = self._rounds.problem  # an incomplete round is not read: nothing can be started on it
        seeded = problem is None and erp_db.database_path().exists()
        dispatcher = self.dispatcher.status()  # before the money: it settles a run the dispatcher was killed in
        spent = self._spent()
        catalog = []
        for case in CATALOG.values():
            modes: dict[str, dict[str, Any]] = {}
            for mode in case.modes:
                reason = problem
                if reason is None and mode == MODE_AGENT and self._used_up(spent):
                    reason = USED_UP
                if reason is None and seeded:  # before the first start there is nothing to check against
                    try:
                        reason = self._refusal(case)
                    except Exception as exc:  # noqa: BLE001 - class only; the start checks again
                        print(f"console: {type(exc).__name__} checking a demo case", file=sys.stderr, flush=True)
                        reason = UNREADABLE
                modes[mode] = {"startable": reason is None, "reason": reason}
                if mode == MODE_AGENT:
                    modes[mode]["estimate_usd"] = self.estimates[case.key]
            catalog.append({"case": case.key, "name": case.name, "process": case.process, "end": case.end,
                            "approvals": case.approvals, "modes": modes})
        opened = []
        for case_id, key, mode in list(self._cases):
            view = self._script_view(case_id, key) if mode == MODE_SCRIPT else self._agent_view(case_id)
            if mode == MODE_AGENT and dispatcher.state == DISPATCHER_STOPPED and view["state"] in (RUNNING, QUEUED, WAITING):
                # Only what the screen says: for the checks before a start the case is still unfinished.
                view = {**view, "state": STOPPED, "approval_id": None, "note": "派工程式已停止，這個案件目前不會再前進"}
            opened.append({"case_id": case_id, "case": key, "name": CATALOG[key].name, "mode": mode, **view})
        return {"catalog": catalog, "agent": self._agent_block(spent, dispatcher), "cases": opened,
                **self._rounds.describe()}

    def _agent_block(self, spent: float, dispatcher: DispatcherStatus) -> dict[str, Any]:
        """The money and the dispatcher of the real agent, with the preflight's result for the four servers."""
        return {"spent_usd": round(spent, 2), "cap_usd": CAP_USD, "per_run_usd": self.per_run,
                "dispatcher": dispatcher.state,
                "reason": USED_UP if self._used_up(spent) else dispatcher.reason, "servers": dispatcher.servers}

    def _script_view(self, case_id: str, key: str) -> dict[str, Any]:
        status = self.runner.status(case_id)
        return {
            "state": status.state, "stage": status.stage + 1, "stages": len(SCRIPTS[key].stages),
            "approval_id": status.approval_id if status.state == WAITING else None,
            "note": None if status.state == RUNNING else status.note,
            "reason": status.reason if status.state == REJECTED else None,
            "error": status.error if status.state == FAILED else None,
        }

    def _agent_view(self, case_id: str) -> dict[str, Any]:
        """Where a real-agent case stands, read from the tracker."""
        outside = self.outside.cases[case_id]
        data = next(AGENT_CASES[key] for other, key, _ in self._cases if other == case_id)
        view: dict[str, Any] = {"state": RUNNING, "stage": None, "stages": None, "approval_id": None, "note": None,
                                "reason": None, "error": None}
        if outside.failed:
            return {**view, "state": FAILED, "error": outside.failed}
        try:
            tracker = ReadOnlyTracker()
            item = tracker.get(case_id)
            steps = {s["step_id"]: s["status"] for s in tracker.search(type="step", case_id=case_id)}
            kinds = [str(e.get("exception_type")) for e in tracker.search(type="exception", case_id=case_id)
                     if e["status"] not in _EXCEPTION_SETTLED]  # fmt: skip
            pending = [a for a in tracker.search(type="approval", case_id=case_id) if a["status"] == "pending"]
        except Exception as exc:  # noqa: BLE001 - class only
            print(f"console: {type(exc).__name__} reading an agent case", file=sys.stderr, flush=True)
            return {**view, "note": "暫時讀不到案件狀態"}
        if item["status"] == "closed":
            return {**view, "state": DONE, "note": "案件結案"}
        if item["status"] == "cancelled":
            return {**view, "state": REJECTED, "note": "案件已取消"}
        if data.end_exception in kinds:
            return {**view, "state": DONE, "note": f"已到終點：開出{_EXCEPTIONS[data.end_exception]}例外"}
        if kinds:
            names = "、".join(sorted({_EXCEPTIONS.get(kind, "其他") for kind in kinds}))
            return {**view, "state": STOPPED, "note": f"停在例外單：{names}"}
        if data.park_after and steps.get(data.park_after) == "done":
            return {**view, "state": DONE, "note": "已出貨（本案例不補到結案）"}
        if pending:
            role = pending[0]["approver_role"]
            return {**view, "state": WAITING, "approval_id": pending[0]["id"], "note": f"等待{_ROLES.get(role, role)}核准"}
        if outside.queued:
            return {**view, "state": QUEUED, "note": outside.queued}
        return view

    # --- the checks before a case is opened ------------------------------------------------------

    def _finished(self, case_id: str) -> bool:
        """A case of this start that will not go on: the runner's state, or for an agent case the tracker's."""
        if case_id in self.outside.cases:
            return self._agent_view(case_id)["state"] in TERMINAL
        return self.runner.status(case_id).state in TERMINAL

    def _refusal(self, case: DemoCase) -> str | None:
        """Why the case would not reach its end if it were started now; ``None`` when nothing speaks against it."""
        if case.stock is not None:
            reason = self._short_of_stock(case.stock)
            if reason is not None:
                return reason
        if case.purchase is not None:
            reason = self._short_of_budget(case.purchase)
            if reason is not None:
                return reason
        if case.process == "p2p":
            return self._unfinished_purchase()
        return None

    def _short_of_stock(self, need: Stock) -> str | None:
        """Free stock (as ``get_atp`` reads it) against this case and the running ones that have not taken theirs yet."""
        pending = 0
        for case_id, key, _ in list(self._cases):
            other = CATALOG[key].stock
            if (other is not None and other.product_id == need.product_id
                    and not self._finished(case_id) and not self._holds_stock(case_id)):
                pending += other.qty
        atp = _erp(read_tools.get_atp(need.product_id, need.qty + pending))
        if atp["shortage"] > 0:
            return f"可用庫存不足（需要 {need.qty:,}，尚未保留的進行中案件另需 {pending:,}），{RESET_HINT}"
        return None

    @staticmethod
    def _holds_stock(case_id: str) -> bool:
        """The ERP has already reserved or shipped for the case."""
        with closing(erp_db.connect_readonly()) as connection:
            found = connection.execute(
                "SELECT 1 FROM reservations WHERE case_id = ? UNION ALL SELECT 1 FROM shipments WHERE case_id = ? LIMIT 1",
                (case_id, case_id),
            ).fetchone()
        return found is not None

    @staticmethod
    def _short_of_budget(need: Purchase) -> str | None:
        """Remaining budget of the requester's cost center against the estimate the gateway will derive.

        No period is asked for: the P2P case re-dates the budget period to the simulated date when it is opened.
        Cases that have not committed yet need no counting here: no second P2P case starts while one has not.
        """
        requester = _erp(read_tools.get_requester(need.requester_id))["requester"]
        material = _erp(read_tools.get_material(need.material_id))["material"]
        price = material["last_purchase_price_twd"]
        amount = Decimal(need.qty) * Decimal(str(material["std_cost_twd"] if price is None else price))
        budget = _erp(read_tools.get_budget(requester["cost_centers"][0]))
        remaining = Decimal(str(budget["remaining_twd"]))
        if amount > remaining:
            return f"剩餘預算不足（需要 {amount:,.0f} 元，剩 {remaining:,.0f} 元），{RESET_HINT}"
        return None

    def _unfinished_purchase(self) -> str | None:
        """An unfinished P2P case of this data directory whose budget step is not done yet.

        Whether a case is finished is, for the cases this start opened, the runner's state or (real agent) the
        tracker's (done, rejected, expired, failed, stopped); only for a case of another start is it read from the
        tracker as: not open, or it has an unsettled exception.
        """
        if not (self.data_dir / DB_FILENAME).exists():
            return None
        tracker = ReadOnlyTracker()
        keys = {case_id: key for case_id, key, _ in list(self._cases)}
        for item in tracker.search(type="case"):
            case_id = item["id"]
            if item["process_id"] != "p2p":
                continue
            if case_id in keys:
                finished = self._finished(case_id)
            else:
                finished = item["status"] != "open" or any(
                    e["status"] not in _EXCEPTION_SETTLED for e in tracker.search(type="exception", case_id=case_id))
            if finished or any(step["step_id"] == _BUDGET_STEP and step["status"] in _STEP_SETTLED
                               for step in tracker.search(type="step", case_id=case_id)):
                continue
            name = CATALOG[keys[case_id]].name if case_id in keys else item["title"]
            return f"「{name}」（案件 {case_id}）的預算步驟還沒完成；請先完成它的預算核准，或按重來"
        return None
