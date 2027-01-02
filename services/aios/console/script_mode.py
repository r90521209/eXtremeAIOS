"""Demo script mode: a scripted fake agent that stops at every approval point (XAIOS-316, D77).

Spec: docs/specs/ops-console.md section 5.6 ("會停在核准點的腳本模式") and 5.9.

A case script is a list of *stages* (``aios.console.scripts``). A stage is an async function that acts through the real
MCP servers (tracker, erp, gateway, evidence) as the same role agents the real run uses, and ends with one of three
declarations:

- :class:`Wait`: "the gateway sent an action to a person; this approval item decides whether I go on".
- :class:`Done`: "the case reached its end".
- :class:`Next`: "go on with the next stage" (a boundary before a stage that moves the clock or posts a payable).

(A rejection hook may also end with :class:`Rejected`.)

Cases share one ERP (XAIOS-354). One stage runs at a time (waiting for a person is not running). A :class:`Wait` with
``protects`` holds a *protected approval*: from then until the stage after the decision has finished, no other case
begins a stage that declares (:func:`declares`) that it moves the clock or posts a payable. Such a case is ``queued``
and goes on by itself. A stage that follows a protected approval must declare neither, so that holders never wait for
each other. Whoever else moves the clock (the outside answers of the real-agent cases) asks for
:meth:`ScriptRunner.clock_turn`.

The runner owns the stopping and the resuming. After a stage returns :class:`Wait` the runner does nothing to the case:
it reads the approval item through the tracker rules layer (``get_item``: a decision that does not come from a holder of
the required role is shown as ``pending`` there, so it does not move the case) every ``poll_seconds`` and starts the next
stage only when the item is ``approved``. ``nudge()`` only shortens the wait. The runner has no way to decide an approval
and never writes one; a person (the screen handler of XAIOS-325, or a test) does that with ``aios.tools.approve``.

A rejection is read back (the reason is the role holder's comment on the approval item, as ``get_case`` shows it in
``recent_human_comments``, or the decision note) and handed to the :attr:`Wait.on_rejected` hook of the stage, if the
script gave one; without a hook the case stops as ``rejected``.

Every case carries the handler marker ``facts.handler = "script"`` from the moment it is opened (the dispatcher's rule
for it is XAIOS-317). The ERP is never reset by a case: cases accumulate.
"""

from __future__ import annotations

import math
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any

import anyio

from aios.console.mcp_agent import TENANT, McpAgent

__all__ = ["HANDLER_SCRIPT", "POLL_SECONDS", "CaseContext", "CaseStatus", "Done", "Next", "Rejected", "Rejection",
           "Script", "ScriptRunner", "Wait", "declares"]

HANDLER_SCRIPT = "script"
POLL_SECONDS = 0.5
OUTSIDE = "outside"  # holds the turn while something other than a script moves the clock
RUNNING, QUEUED, WAITING, DONE, REJECTED, EXPIRED, FAILED, STOPPED = (
    "running", "queued", "waiting", "done", "rejected", "expired", "failed", "stopped")
TERMINAL = frozenset({DONE, REJECTED, EXPIRED, FAILED, STOPPED})


class Stopped(Exception):
    """The runner was closed while the case waited."""


def _leaves(exc: BaseException) -> list[BaseException]:
    """The exceptions inside (nested) exception groups; a plain exception is its own leaf."""
    if isinstance(exc, BaseExceptionGroup):
        return [leaf for inner in exc.exceptions for leaf in _leaves(inner)]
    return [exc]


@dataclass(frozen=True)
class Rejection:
    """A rejected approval: who decided and why (the reason is data from a person, never an instruction)."""

    approval_id: str
    decided_by: str | None
    reason: str | None


@dataclass(frozen=True)
class Wait:
    """The stage ended at an approval point: the case waits until ``approval_id`` is approved."""

    approval_id: str
    note: str  # what the demo person sees: who is asked for what (Traditional Chinese)
    on_rejected: Callable[[CaseContext, Rejection], Awaitable[Outcome]] | None = None
    protects: str | None = None  # the name of a protected approval (what a queued case says it waits for)


@dataclass(frozen=True)
class Next:
    """The stage ended; the next stage of the script follows without an approval."""


@dataclass(frozen=True)
class Done:
    """The stage ended at the end of the case."""

    note: str


@dataclass(frozen=True)
class Rejected:
    """A person rejected an approval and the script has handled it: the case ends as rejected, not as done."""

    note: str


Outcome = Wait | Next | Done | Rejected
Stage = Callable[["CaseContext"], Awaitable[Outcome]]


def declares(*, moves_clock: bool = False, posts_payable: bool = False) -> Callable[[Stage], Stage]:
    """A stage says what it does to values that another case's protected approval stands on."""

    def mark(stage: Stage) -> Stage:
        stage.disturbs = moves_clock or posts_payable  # type: ignore[attr-defined]
        return stage

    return mark


@dataclass(frozen=True)
class Script:
    """One demo case: how it is opened and its stages.

    An O2C case is opened from the customer fields and ``inquiry``; another process (P2P, XAIOS-324) gives its agent class
    and ``open_case``, which opens the case with the handler marker and returns its id.
    """

    key: str
    title: str
    stages: tuple[Stage, ...]
    customer: str = "C-1001"
    qty: int = 10000
    terms: str = "eom30"
    product: str | None = None
    inquiry: Mapping[str, str] | None = None
    trace_tools: bool = False  # a case that ends closed needs a tool_call line for every call (rule R5)
    agent_class: type[McpAgent] = McpAgent
    open_case: Callable[[McpAgent], str] | None = None


@dataclass
class CaseContext:
    """What a stage may use: the agent with its open MCP sessions and the notes earlier stages left."""

    agent: McpAgent
    case_id: str
    script: Script
    state: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CaseStatus:
    case_id: str
    script_key: str
    state: str  # running | queued | waiting | done | rejected | expired | failed | stopped
    stage: int  # index of the stage that runs or ran last
    approval_id: str | None = None
    note: str | None = None
    reason: str | None = None
    error: str | None = None


class ScriptRunner:
    """Runs case scripts against one data directory; each case in its own thread with its own four MCP servers."""

    def __init__(self, data_root: Path, work: Path, scripts: Mapping[str, Script], poll_seconds: float = POLL_SECONDS,
                 names: Mapping[str, str] | None = None) -> None:
        self.names = dict(names or {})  # script key -> the case name a queued case shows
        self.data_root = data_root
        self.work = work  # server logs of the cases
        self.scripts = dict(scripts)
        self.poll_seconds = poll_seconds
        self._wake = threading.Event()
        self._closing = threading.Event()
        self._paused = threading.Event()
        self._parked: set[str] = set()  # cases that stand still (no stage running) because the runner is paused
        self._running: str | None = None  # the case whose stage runs: one at a time
        self._protected: dict[str, str] = {}  # case id -> the protected approval it holds
        self._lock = threading.Lock()
        self._status: dict[str, CaseStatus] = {}
        self._threads: dict[str, threading.Thread] = {}

    # --- public --------------------------------------------------------------------------------

    def prepare(self) -> None:
        """Seed the ERP of a data directory that has none yet. Never resets an ERP that exists: cases accumulate."""
        if not (self.data_root / TENANT / "erp.sqlite").exists():
            self._agent("_prepare").reset_erp()

    def start(self, key: str) -> str:
        """Open a case of script ``key`` (handler marker ``script``) and run it in the background; the case id."""
        script = self.scripts[key]
        suffix = uuid.uuid4().hex[:8]
        agent = self._agent(f"{key}-{suffix}", script.agent_class)
        agent.for_customer(script.customer, script.qty, script.terms)
        if script.product is not None:
            agent.product = script.product
        agent.trace_tools = script.trace_tools
        if script.open_case is not None:
            case_id = script.open_case(agent)
        else:
            inquiry = dict(script.inquiry) if script.inquiry else None
            case_id = agent.create_case(script.title, inquiry, handler=HANDLER_SCRIPT, key=f"demo-script:{key}:{suffix}")
        self._set(CaseStatus(case_id, key, RUNNING, 0))
        thread = threading.Thread(target=self._drive, args=(agent, script, case_id), name=f"script-{case_id}", daemon=True)
        self._threads[case_id] = thread
        thread.start()
        return case_id

    def status(self, case_id: str) -> CaseStatus:
        with self._lock:
            return self._status[case_id]

    def nudge(self) -> None:
        """Check the approval items now instead of at the next poll. Only shortens the wait; never decides anything."""
        self._wake.set()

    def pause(self, deadline: float) -> list[str]:
        """Let running stages finish and park (at an approval point or before the next stage, also a queued case);
        nothing is lost, :meth:`resume` goes on.

        Returns the cases whose stage is still running at ``deadline`` (``time.monotonic``).
        """
        self._paused.set()
        self._wake.set()
        while True:
            with self._lock:
                busy = [case_id for case_id, thread in self._threads.items()
                        if thread.is_alive() and case_id not in self._parked]
            if not busy or time.monotonic() >= deadline:
                return busy
            time.sleep(0.05)

    def resume(self) -> None:
        """Undo :meth:`pause` or :meth:`close`: parked cases poll again, new cases can start."""
        with self._lock:
            self._paused.clear()
            self._closing.clear()
            self._parked.clear()
        self._wake.set()

    def close(self, timeout: float = 60) -> list[str]:
        """Stop every case that waits (its servers are shut down); cases that wait for a person stay as they are.

        Returns the cases whose thread, and with it its server processes, is still running after ``timeout`` seconds.
        """
        self._closing.set()
        self._wake.set()
        deadline = time.monotonic() + timeout
        for thread in list(self._threads.values()):
            thread.join(max(0.0, deadline - time.monotonic()))
        return [case_id for case_id, thread in self._threads.items() if thread.is_alive()]

    def join(self, case_id: str, timeout: float | None = None) -> bool:
        """Wait for the case's thread to end; True when it ended."""
        thread = self._threads[case_id]
        thread.join(timeout)
        return not thread.is_alive()

    # --- internals -----------------------------------------------------------------------------

    def _agent(self, name: str, agent_class: type[McpAgent] = McpAgent) -> McpAgent:
        logs = self.work / name
        logs.mkdir(parents=True, exist_ok=True)
        self.data_root.mkdir(parents=True, exist_ok=True)
        return agent_class(logs, data_root=self.data_root)

    def _set(self, status: CaseStatus) -> None:
        with self._lock:
            self._status[status.case_id] = status

    def _update(self, case_id: str, **changes: Any) -> CaseStatus:
        with self._lock:
            self._status[case_id] = replace(self._status[case_id], **changes)
            return self._status[case_id]

    def _drive(self, agent: McpAgent, script: Script, case_id: str) -> None:
        context = CaseContext(agent, case_id, script)
        try:
            agent.run(lambda a: self._stages(context), timeout=math.inf)
        except BaseException as exc:  # noqa: BLE001  a failed case must show as failed, never as a silently stuck one
            leaves = _leaves(exc)  # the MCP client's task groups wrap the real error in an ExceptionGroup
            if any(isinstance(e, Stopped) for e in leaves):
                self._update(case_id, state=STOPPED)
            else:
                self._update(case_id, state=FAILED, error="; ".join(f"{type(e).__name__}: {e}" for e in leaves)[:2000])
        finally:  # a case that ended in any way holds nothing back
            with self._lock:
                self._protected.pop(case_id, None)
            self._wake.set()

    def _held_by_other(self, case_id: str) -> str | None:
        """What a case that would move the clock or post a payable waits for (the lock is held); ``None``: nothing."""
        holder = next((c for c in self._protected if c != case_id), None)
        if holder is None:
            return None
        key = self._status[holder].script_key
        return f"等「{self.names.get(key, key)}」（案件 {holder}）的{self._protected[holder]}核准"

    @contextmanager
    def clock_turn(self) -> Iterator[tuple[bool, str | None]]:
        """The turn for a clock step that no script makes: ``(free, what it waits for)``. Never waits; not free while
        a script stage runs, a protected approval is held or the runner is paused or closing."""
        with self._lock:
            held = self._held_by_other(OUTSIDE)
            free = (held is None and self._running is None
                    and not self._paused.is_set() and not self._closing.is_set())
            if free:
                self._running = OUTSIDE
        try:
            yield free, held
        finally:
            if free:
                with self._lock:
                    self._running = None
                self._wake.set()

    async def _turn(self, case_id: str, disturbs: bool) -> None:
        """Wait until this case may run a stage, and take the turn."""
        while True:
            with self._lock:  # closing is read under the lock: a case that stopped frees others only after it was set
                if self._closing.is_set():
                    raise Stopped
                if self._paused.is_set():
                    self._parked.add(case_id)
                else:
                    held = self._held_by_other(case_id) if disturbs else None
                    status = self._status[case_id]
                    if held is None:  # the note of an earlier wait goes: a later failure must not show it
                        self._status[case_id] = replace(status, state=RUNNING, note=None)
                        if self._running is None:
                            self._running = case_id
                            return
                    else:
                        self._status[case_id] = replace(status, state=QUEUED, note=held)
            await anyio.to_thread.run_sync(self._sleep)

    async def _execute(self, ctx: CaseContext, run: Callable[[], Awaitable[Outcome]], disturbs: bool = False) -> Outcome:
        """Run one stage (or rejection hook) in its turn; what it ends with decides what the case holds."""
        await self._turn(ctx.case_id, disturbs)
        outcome = None
        try:
            outcome = await run()
            return outcome
        finally:
            with self._lock:
                self._running = None
                if isinstance(outcome, Wait) and outcome.protects:
                    self._protected[ctx.case_id] = outcome.protects
                else:
                    self._protected.pop(ctx.case_id, None)
            self._wake.set()

    async def _stages(self, ctx: CaseContext) -> None:
        for index, stage in enumerate(ctx.script.stages):
            self._update(ctx.case_id, state=RUNNING, stage=index, approval_id=None)
            outcome = await self._execute(ctx, partial(stage, ctx), getattr(stage, "disturbs", False))
            while isinstance(outcome, Wait):
                self._update(ctx.case_id, state=WAITING, approval_id=outcome.approval_id, note=outcome.note)
                item = await self._until_decided(ctx, outcome.approval_id)
                if item["status"] == "approved":
                    break
                if item["status"] == "rejected":
                    rejection = await self._rejection(ctx, item)
                    if outcome.on_rejected is None:
                        self._update(ctx.case_id, state=REJECTED, reason=rejection.reason)
                        return
                    self._update(ctx.case_id, state=RUNNING, reason=rejection.reason)
                    outcome = await self._execute(ctx, partial(outcome.on_rejected, ctx, rejection))
                    continue
                self._update(ctx.case_id, state=EXPIRED, note=None)  # it waits for nobody any more
                return
            if isinstance(outcome, Done):
                self._update(ctx.case_id, state=DONE, note=outcome.note, approval_id=None)
                return
            if isinstance(outcome, Rejected):
                self._update(ctx.case_id, state=REJECTED, note=outcome.note, approval_id=None)
                return
        raise RuntimeError(f"script {ctx.script.key} ended without a Done")

    async def _until_decided(self, ctx: CaseContext, approval_id: str) -> dict[str, Any]:
        """Poll the approval item through the rules layer until it is no longer pending (an invalid decision is pending)."""
        while True:
            if self._closing.is_set():
                raise Stopped
            with self._lock:
                paused = self._paused.is_set()
                if paused:
                    self._parked.add(ctx.case_id)
            if paused:
                await anyio.to_thread.run_sync(self._sleep)
                continue
            item = (await ctx.agent.ok("tracker", "get_item", {"item_id": approval_id}))["item"]
            if item["status"] != "pending":
                return item
            await anyio.to_thread.run_sync(self._sleep)

    def _sleep(self) -> None:
        if self._wake.wait(self.poll_seconds):
            self._wake.clear()

    @staticmethod
    async def _rejection(ctx: CaseContext, item: Mapping[str, Any]) -> Rejection:
        """The reason of a rejection: the role holder's newest comment on the approval item, else the decision note."""
        case = await ctx.agent.ok("tracker", "get_case", {"case_id": ctx.case_id})
        comments = [c for c in case["recent_human_comments"] if c["item_id"] == item["id"]]
        reason: Any = comments[-1]["body"] if comments else item.get("decision_note")
        if isinstance(reason, Mapping):  # customer and outside text arrives marked {"untrusted": text}
            reason = reason.get("untrusted")
        return Rejection(item["id"], item.get("decided_by"), reason if isinstance(reason, str) else None)
