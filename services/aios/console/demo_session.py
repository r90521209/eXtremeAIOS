"""The demo session of the operator console: start the scripted demo cases (XAIOS-317) and reset (XAIOS-346).

Spec: docs/specs/ops-console.md sections 5.6, 5.14 and 5.17. Created by :class:`aios.console.server.ConsoleService` in
demo mode only. The scripts run in this process on the console's own data directory; the environment of the process is
never changed. The session is the script runner's :class:`aios.console.demo_round.RoundComponent`. Creating it writes
nothing: a round of the demo's own is made by ``demo_round``; a directory the demo did not create gets its ERP seeded
at the first start of a case.

A case is started only when it can reach its end: the checks below read the ERP and the tracker and refuse to open a case.
They loosen no control; the gateway checks every action as before. One lock serialises "check, then start".
"""

from __future__ import annotations

import sys
import threading
import time
from contextlib import closing
from decimal import Decimal
from typing import Any

from aios.adapters.erp.mock import db as erp_db
from aios.adapters.erp.mock import read_tools
from aios.adapters.tracker.local import DB_FILENAME
from aios.console.demo_catalog import (
    CATALOG,
    MODE_AGENT,
    MODE_SCRIPT,
    DemoCase,
    Purchase,
    Stock,
)
from aios.console.demo_round import RoundError
from aios.console.mcp_agent import TENANT
from aios.console.script_mode import (
    FAILED,
    REJECTED,
    RUNNING,
    TERMINAL,
    WAITING,
    ScriptRunner,
)
from aios.console.scripts import SCRIPTS
from aios.console.server import ConsoleService, DemoError, DemoRequest
from aios.console.sources import ReadOnlyTracker

__all__ = ["DemoSession"]

NOT_YET = "尚未提供"
#: POST /demo/reset only with ``{"confirm": true}``; the console asks the person first.
NOT_CONFIRMED = "需要確認（confirm: true）才能重來"
RESET_HINT = "請按重來"
DISCARD_MINIMUM_SECONDS = 15.0
UNREADABLE = "暫時讀不到系統資料，無法開案"
_BUDGET_STEP = "budget_check"
_STEP_SETTLED = ("done", "cancelled")  # cancelled: the step was skipped
_EXCEPTION_SETTLED = ("resolved", "closed", "cancelled")


def _erp(answer: dict[str, Any]) -> dict[str, Any]:
    if "error" in answer:
        raise DemoError(409, UNREADABLE)
    return answer


class DemoSession:
    """The cases this start of the console opened, and the runner that drives them."""

    name = "示範腳本"

    def __init__(self, service: ConsoleService) -> None:
        self._service = service
        self._rounds = service.rounds
        context = service.context
        self.tenant = context.tenant
        self.data_dir = context.data_dir  # <data root>/<tenant>
        self.runner = self._new_runner()
        self._lock = threading.Lock()
        self._cases: list[tuple[str, str]] = []  # (case id, catalog key), in the order they were started
        self._closed = False

    def _new_runner(self) -> ScriptRunner:
        return ScriptRunner(self.data_dir.parent, self.data_dir / "demo" / "logs", SCRIPTS,
                            names={key: case.name for key, case in CATALOG.items()})

    def close(self) -> None:
        with self._lock:  # a case that is being started is there when the runner stops
            self._closed = True
            self.runner.close()

    # --- the round hook (demo_round.RoundComponent): the requests are drained before any of these -------

    def running_agents(self) -> list[str]:
        return []  # a script is not a real agent; XAIOS-345's dispatcher lists its runs

    def halt(self, deadline: float) -> list[str]:
        return self._named(self.runner.pause(deadline))

    def discard(self, deadline: float) -> list[str]:
        # halt shares the deadline and may have used it up: the threads still get their time to end
        return self._named(self.runner.close(max(DISCARD_MINIMUM_SECONDS, deadline - time.monotonic())))

    def resume(self) -> None:
        self.runner.resume()

    def restart(self) -> None:
        with self._lock:
            self.runner = self._new_runner()
            self._cases = []

    def _named(self, case_ids: list[str]) -> list[str]:
        keys = dict(self._cases)
        return [f"{CATALOG[keys[c]].name if c in keys else '示範腳本'}（案件 {c}）" for c in case_ids]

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
        if mode == MODE_AGENT:
            raise DemoError(409, NOT_YET)
        if self.tenant != TENANT:
            raise DemoError(409, "目前的租戶沒有示範腳本")
        with self._lock:
            if self._closed:
                raise DemoError(409, "系統正在關閉")
            self.runner.prepare()  # seeds the ERP of a new data directory, so that the check has something to read
            reason = self._refusal(case)
            if reason is not None:
                raise DemoError(409, reason)
            case_id = self.runner.start(case.key)
            self._cases.append((case_id, case.key))
        return {"case_id": case_id, "case": case.key}

    # --- POST /demo/reset ------------------------------------------------------------------------

    def reset(self, request: DemoRequest) -> dict[str, Any]:
        if not (isinstance(request.body, dict) and request.body.get("confirm") is True):
            raise DemoError(400, NOT_CONFIRMED)
        assert self._rounds is not None
        try:
            self._rounds.reset()
        except RoundError as exc:
            raise DemoError(exc.status, exc.reason) from exc
        return {"reset": True}

    # --- GET /demo/state -------------------------------------------------------------------------

    def state(self, request: DemoRequest) -> dict[str, Any]:
        """The catalog, whether each case can be started and why not, and the cases opened by this start. Read only."""
        assert self._rounds is not None
        problem = self._rounds.problem  # an incomplete round is not read: nothing can be started on it
        seeded = problem is None and erp_db.database_path().exists()
        catalog = []
        for case in CATALOG.values():
            modes: dict[str, dict[str, Any]] = {}
            for mode in case.modes:
                reason = NOT_YET if mode == MODE_AGENT else problem
                if mode == MODE_SCRIPT and seeded:  # before the first start there is nothing to check against
                    try:
                        reason = self._refusal(case)
                    except Exception as exc:  # noqa: BLE001 - class only; the start checks again
                        print(f"console: {type(exc).__name__} checking a demo case", file=sys.stderr, flush=True)
                        reason = UNREADABLE
                modes[mode] = {"startable": reason is None, "reason": reason}
            catalog.append({"case": case.key, "name": case.name, "process": case.process, "end": case.end,
                            "approvals": case.approvals, "modes": modes})
        opened = []
        for case_id, key in list(self._cases):
            status = self.runner.status(case_id)
            opened.append({
                "case_id": case_id, "case": key, "name": CATALOG[key].name, "state": status.state,
                "stage": status.stage + 1, "stages": len(SCRIPTS[key].stages),
                "approval_id": status.approval_id if status.state == WAITING else None,
                "note": None if status.state == RUNNING else status.note,
                "reason": status.reason if status.state == REJECTED else None,
                "error": status.error if status.state == FAILED else None,
            })
        return {"catalog": catalog, "cases": opened, **self._rounds.describe()}

    # --- the checks before a case is opened ------------------------------------------------------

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
        for case_id, key in list(self._cases):
            other = CATALOG[key].stock
            if (other is not None and other.product_id == need.product_id
                    and self.runner.status(case_id).state not in TERMINAL and not self._holds_stock(case_id)):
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

        No period is asked for: the P2P script re-dates the budget period to the simulated date when it opens the case.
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

        Whether a case is finished is the runner's state for the cases this start opened (done, rejected, expired,
        failed, stopped); only for a case the runner does not know is it read from the tracker (not open, or it has an
        unsettled exception).
        """
        if not (self.data_dir / DB_FILENAME).exists():
            return None
        tracker = ReadOnlyTracker()
        keys = dict(self._cases)
        for item in tracker.search(type="case"):
            case_id = item["id"]
            if item["process_id"] != "p2p":
                continue
            if case_id in keys:
                finished = self.runner.status(case_id).state in TERMINAL
            else:
                finished = item["status"] != "open" or any(
                    e["status"] not in _EXCEPTION_SETTLED for e in tracker.search(type="exception", case_id=case_id))
            if finished or any(step["step_id"] == _BUDGET_STEP and step["status"] in _STEP_SETTLED
                               for step in tracker.search(type="step", case_id=case_id)):
                continue
            name = CATALOG[keys[case_id]].name if case_id in keys else item["title"]
            return f"「{name}」（案件 {case_id}）的預算步驟還沒完成；請先完成它的預算核准，或按重來"
        return None
