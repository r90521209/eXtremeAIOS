"""A new demo round: the one piece of code behind the first start and behind the reset (XAIOS-346).

Spec: docs/specs/ops-console.md section 5.17. Demo mode only.

A round is one data directory ``<data root>/<tenant>``. The demo creates it itself, complete with the marker file
:data:`MARKER`, and only a directory that has the marker is ever moved. Nothing is deleted: the old round goes to
``<data root>/previous/<time>/<tenant>/`` (so ``AIOS_DATA_DIR=<data root>/previous/<time>`` reads it with the usual
tools). A directory without the marker is never written into by this module, never moved and never marked.

Everything that works on the round's data beside the request threads is a :class:`RoundComponent`: the script runner
now, the dispatcher with XAIOS-345. The reset stops them all before it touches the directory.
"""

from __future__ import annotations

import shutil
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

from aios.adapters.erp.mock import sim_clock
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock
from aios.console.mcp_agent import TENANT, server_env, tool
from aios.gateway.store import ActionStore

__all__ = ["MARKER", "PREVIOUS", "DemoRounds", "RequestGate", "RoundComponent", "RoundError"]

MARKER = ".aios-demo-data"
PREVIOUS = "previous"
LEDGER = Path("runs") / "runs.jsonl"  # the session's cost ledger, as ``api.Api._ledger`` reads it
_MARKER_TEXT = "Created by the demo mode of the operator console; the reset moves only directories with this file.\n"


class RoundError(Exception):
    """The new round was refused or failed; the message is what the operator reads. ``status`` is the HTTP status."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


class RoundComponent(Protocol):
    """The hook for whatever must stand still while the round changes (XAIOS-345 attaches the dispatcher here).

    Order in a reset: ``halt``, then ``discard``, then the data is moved and made new, then ``restart``. When the reset
    is aborted after ``halt`` or ``discard`` with the old data still in place, ``resume`` is called instead.
    ``halt`` and ``discard`` answer what is still running at ``deadline`` (``time.monotonic``): anything aborts.
    """

    name: str

    def running_agents(self) -> list[str]:
        """The real agent runs in progress, for the question the operator console asks before a reset."""
        ...

    def halt(self, deadline: float) -> list[str]:
        """Take no new step and finish the running ones; nothing is lost yet."""
        ...

    def discard(self, deadline: float) -> list[str]:
        """End for good: no thread and no child process of the old round is left."""
        ...

    def resume(self) -> None:
        """The reset was aborted: go on with the old data."""
        ...

    def restart(self) -> None:
        """The new data is in place: forget the old round and start again."""
        ...


class RequestGate:
    """Counts the requests that work on the round's data, and refuses new ones while the round changes."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._active = 0
        self._shut = False

    @contextmanager
    def request(self) -> Iterator[bool]:
        """True: work on the data. False: the round is changing, answer 503."""
        with self._condition:
            entered = not self._shut
            if entered:
                self._active += 1
        try:
            yield entered
        finally:
            if entered:
                with self._condition:
                    self._active -= 1
                    self._condition.notify_all()

    def shut(self, deadline: float) -> bool:
        """Refuse new requests and wait for the running ones; False when one is still running at ``deadline``."""
        with self._condition:
            self._shut = True
            return self._condition.wait_for(lambda: self._active == 0, max(0.0, deadline - time.monotonic()))

    def open(self) -> None:
        with self._condition:
            self._shut = False


def _seed(data_dir: Path, tenant: str) -> None:
    """New data with the existing commands: ERP seed, simulated clock at today, seed dates aligned; empty stores."""
    env = {**server_env(data_dir.parent), "AIOS_TENANT": tenant}

    def run(module: str, *args: str) -> None:
        done = tool(env, module, *args)
        if done.returncode != 0:
            print(f"console: {module} {args[0]} failed: {done.stderr.strip()[-500:]}", file=sys.stderr, flush=True)
            raise RuntimeError(f"{module} {args[0]} failed")

    run("demo", "reset")
    days = (clock.now().astimezone().date() - sim_clock.ErpClock().now().astimezone().date()).days
    if days < 0:
        raise RuntimeError("today is before the start date of the seed data")
    if days:
        run("demo", "advance", "--days", str(days))
    run("p2p_demo", "align-dates")
    LocalTrackerAdapter()  # creating them creates the empty databases: a fresh portal has nothing unreadable
    ActionStore()


class DemoRounds:
    """The rounds of one demo console."""

    def __init__(self, data_dir: Path, tenant: str, gate: RequestGate) -> None:
        self.data_dir = data_dir  # <data root>/<tenant>
        self.tenant = tenant
        self.gate = gate
        self.components: list[RoundComponent] = []
        self.problem: str | None = None  # why the current round is incomplete; cases and approvals are refused then
        self.stop_timeout = 90.0  # seconds for requests and components to stop before the reset is given up
        self._lock = threading.Lock()

    def owned(self) -> bool:
        """The directory is one the demo created: a real directory below the data root that carries the marker."""
        return (self.data_dir.is_dir() and not self.data_dir.is_symlink() and (self.data_dir / MARKER).is_file()
                and not (self.data_dir / MARKER).is_symlink())

    def running_agents(self) -> list[str]:
        return [name for component in self.components for name in component.running_agents()]

    def start(self) -> bool:
        """At start-up: a new round when there is no directory yet or it is the demo's own; any other is left alone."""
        if self.tenant != TENANT or ((self.data_dir.exists() or self.data_dir.is_symlink()) and not self.owned()):
            return False
        with self._lock:
            self._replace(keep_ledger=False)  # the spending of a start begins at zero
        return True

    def reset(self) -> None:
        """Stop everything, keep the old round, make a new one. Raises :class:`RoundError`."""
        if not self._lock.acquire(blocking=False):
            raise RoundError(503, "重來正在進行中，這次的要求不處理。")
        try:
            if self.tenant != TENANT:
                raise RoundError(409, "目前的租戶沒有示範資料，不能重來。")
            if (self.data_dir.exists() or self.data_dir.is_symlink()) and not self.owned():
                raise RoundError(409, "資料目錄沒有示範標記檔（不是示範啟動時建立的目錄），拒絕重來；資料沒有改變。")
            deadline = time.monotonic() + self.stop_timeout
            try:
                if not self.gate.shut(deadline):
                    raise RoundError(409, "有要求還沒處理完，已中止重來；資料沒有改變，請稍後再按一次。")
                self._stop(deadline)
                try:
                    self._replace(keep_ledger=True)
                except RoundError:
                    if self.problem is None:  # the old data is still in place
                        self._resume()
                    else:
                        self._restart()
                    raise
                self._restart()
            finally:
                self.gate.open()
        finally:
            self._lock.release()

    def wait(self, timeout: float) -> None:
        """Wait for a reset in progress (the console is closing)."""
        if self._lock.acquire(timeout=timeout):
            self._lock.release()

    # --- internals -----------------------------------------------------------------------------

    def _stop(self, deadline: float) -> None:
        for step, lost in (("halt", "資料沒有改變"), ("discard", "資料沒有搬動，但等待核准的腳本案件已停止")):
            running = [name for component in self.components for name in getattr(component, step)(deadline)]
            if running:
                self._resume()
                raise RoundError(409, f"停不下來：{'、'.join(running)}。已中止重來，{lost}。"
                                      "請稍後再按一次；仍然不行，請關閉系統重新啟動。")

    def _resume(self) -> None:
        for component in self.components:
            component.resume()

    def _restart(self) -> None:
        for component in self.components:
            component.restart()

    def _replace(self, *, keep_ledger: bool) -> None:
        """Move the old directory away, put a new marked one in its place and fill it.

        The new directory is prepared beside the old one and renamed into place, so ``<tenant>`` never exists
        without its marker. After a failure ``problem`` says whether the new round was already in place.
        """
        root = self.data_dir.parent
        stamp = f"{clock.now().astimezone():%Y%m%d-%H%M%S-%f}"
        staging = root / f"{self.tenant}.new-{stamp}"
        kept = root / PREVIOUS / stamp / self.tenant
        moved = False
        try:
            staging.mkdir(parents=True)
            (staging / MARKER).write_text(_MARKER_TEXT, encoding="utf-8")
            if keep_ledger and (self.data_dir / LEDGER).is_file():
                (staging / LEDGER).parent.mkdir()
                shutil.copy2(self.data_dir / LEDGER, staging / LEDGER)
            if self.data_dir.exists():
                kept.parent.mkdir(parents=True)
                self.data_dir.rename(kept)
                moved = True
            staging.rename(self.data_dir)
        except OSError as exc:
            print(f"console: {type(exc).__name__} moving the demo data", file=sys.stderr, flush=True)
            if moved:
                try:
                    kept.rename(self.data_dir)
                except OSError:
                    self.problem = (f"舊資料在 {PREVIOUS}/{stamp}，新資料目錄沒有建好。"
                                    "目前不能開案或核准，請再按一次重來。")
                    raise RoundError(500, self.problem) from exc
            reason = f"無法搬動示範資料（{type(exc).__name__}），資料沒有改變。請再按一次重來。"
            if self.problem is not None:  # the directory in place is the incomplete one of an earlier failure
                reason = self.problem
            raise RoundError(500, reason) from exc
        try:
            _seed(self.data_dir, self.tenant)
        except Exception as exc:
            print(f"console: {type(exc).__name__} seeding the demo data", file=sys.stderr, flush=True)
            where = f"舊資料完整保留在 {PREVIOUS}/{stamp}，" if moved else ""
            self.problem = (f"{where}但新資料沒有建好（{type(exc).__name__}）。"
                            "目前不能開案或核准，請再按一次重來。")
            raise RoundError(500, self.problem) from exc
        self.problem = None

    def describe(self) -> dict[str, Any]:
        """What ``GET /demo/state`` adds for the operator console."""
        return {"problem": self.problem, "agents": self.running_agents()}
