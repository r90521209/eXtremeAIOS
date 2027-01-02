"""The dispatcher of the demo console, run as a child process (XAIOS-345; docs/specs/ops-console.md section 5.18).

``python -m aios.dispatcher.run`` on the console's own data directory, with this start's ledger and ``--cap-usd``.
:meth:`DemoDispatcher.stop` ends it together with the claude it started (Linux and Windows) and charges a run it was
killed in. Nothing restarts it by itself. Error texts sent to the screen carry no path and no output of the process.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from aios.dispatcher import launch, preflight

__all__ = ["CHECKING", "NOT_STARTED", "RUNNING", "STOPPED", "DemoDispatcher", "DispatcherStatus"]

NOT_STARTED, CHECKING, RUNNING, STOPPED = "not_started", "checking", "running", "stopped"
POLL_SECONDS = 2.0  # how often the demo dispatcher looks for changes; not a control
_TERM_WAIT = 15.0  # seconds to end by itself before the whole process group is killed


@dataclass(frozen=True)
class DispatcherStatus:
    state: str
    reason: str | None = None  # Traditional Chinese, for the screen
    servers: dict[str, str] | None = None  # the preflight's result for the four servers; None: not checked yet


def _preflight_reason(failures: list[str], servers: dict[str, str]) -> str:
    down = [name for name, state in servers.items() if state != "connected"]
    if down:
        return f"預檢失敗：{'、'.join(sorted(down))} 未連線"
    if any("differs from pinned" in f for f in failures):
        return "預檢失敗：Claude Code 版本和固定版本不同"
    if any("validate_config" in f for f in failures):
        return "預檢失敗：設定檢查沒有通過"
    return "預檢失敗：無法啟動 Claude Code"


class DemoDispatcher:
    """At most one dispatcher process for one data root."""

    def __init__(self, data_root: Path, tenant: str, ledger: Path, runs_dir: Path, cap_usd: float,
                 poll_seconds: float = POLL_SECONDS) -> None:
        self.data_root = data_root
        self.tenant = tenant
        self.base = data_root / tenant
        self.ledger = ledger
        self.runs_dir = runs_dir
        self.cap_usd = cap_usd
        self.poll_seconds = poll_seconds
        self._proc: subprocess.Popen[str] | None = None
        self._ended: DispatcherStatus | None = None
        self._closed = False
        self._lock = threading.RLock()

    @property
    def command(self) -> list[str]:
        return [sys.executable, "-m", "aios.dispatcher.run", "--data-dir", str(self.data_root), "--tenant", self.tenant,
                "--ledger", str(self.ledger), "--runs-dir", str(self.runs_dir), "--cap-usd", f"{self.cap_usd:g}",
                "--poll-seconds", f"{self.poll_seconds:g}", "--stop-with-parent"]  # fmt: skip

    def start(self) -> None:
        """Start it when it is not running; after :meth:`close` never again."""
        with self._lock:
            if self._closed:
                return
            if self._proc is not None:
                if self._proc.poll() is None:
                    return
                self._reap()
            (self.base / "dispatcher" / "preflight.json").unlink(missing_ok=True)  # only this start's result counts
            self.runs_dir.mkdir(parents=True, exist_ok=True)
            env = dict(os.environ)
            services = str(launch.REPO_ROOT / "services")
            env["PYTHONPATH"] = os.pathsep.join(p for p in (services, env.get("PYTHONPATH")) if p)
            env.update(AIOS_DATA_DIR=str(self.data_root), AIOS_TENANT=self.tenant, PYTHONIOENCODING="utf-8")
            group: dict[str, Any] = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                                     else {"start_new_session": True})  # fmt: skip
            with (self.runs_dir / "dispatcher.out").open("a", encoding="utf-8") as out:
                # stdin stays open as long as this process lives: its end ends the dispatcher (--stop-with-parent).
                self._proc = subprocess.Popen(self.command, cwd=launch.REPO_ROOT, env=env, stdin=subprocess.PIPE,
                                              stdout=out, stderr=subprocess.STDOUT, text=True, **group)
            self._ended = None

    def stop(self) -> None:
        """End the dispatcher and everything it started; then pay for a run it was in."""
        with self._lock:
            if self._proc is None:
                return
            # On POSIX it is asked first, so that it ends its own preflight probe (which has its own process group)
            # and writes the ledger. On Windows only a tree kill reaches its children.
            if os.name != "nt" and self._proc.poll() is None:
                self._proc.send_signal(signal.SIGTERM)
                try:
                    self._proc.wait(timeout=_TERM_WAIT)
                except subprocess.TimeoutExpired:
                    pass
            self._reap()
            self._ended = DispatcherStatus(STOPPED, "派工程式已停止", self._ended.servers if self._ended else None)

    def close(self) -> None:
        """:meth:`stop` for good: a start that is on its way in another thread does nothing."""
        with self._lock:
            self._closed = True
            self.stop()

    def _reap(self) -> None:
        """Kill what is left of the process, release its locks, settle its run and keep why it ended."""
        proc = self._proc
        assert proc is not None
        code = proc.poll()
        preflight._kill_tree(proc)
        if proc.stdin is not None:
            proc.stdin.close()  # only after the kill: closing it is itself a request to stop
        for lock in (self.base / "locks").glob("*.lock"):
            try:
                if json.loads(lock.read_text(encoding="utf-8"))["pid"] == proc.pid:
                    lock.unlink(missing_ok=True)
            except (OSError, ValueError, KeyError, TypeError):
                continue
        config = yaml.safe_load(launch.DISPATCHER_YAML.read_text(encoding="utf-8"))["budget"]
        launch.settle_leftover(launch.running_path(self.data_root, self.tenant), self.ledger,
                               float(config["per_run_usd"]))  # fmt: skip
        ok, servers, failures = self._preflight()
        if code == launch.EXIT_REFUSED:
            reason = "本次啟動的真實 Agent 額度已用完"
        elif ok is False:
            reason = _preflight_reason(failures, servers or {})
        else:
            reason = "派工程式停止了"
        self._ended = DispatcherStatus(STOPPED, reason, servers)
        self._proc = None

    def _preflight(self) -> tuple[bool | None, dict[str, str] | None, list[str]]:
        try:
            result = json.loads((self.base / "dispatcher" / "preflight.json").read_text(encoding="utf-8"))
            servers = {str(k): str(v) for k, v in result["mcp_servers"].items()}
            return bool(result["ok"]), servers or None, [str(f) for f in result["failures"]]
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return None, None, []

    def status(self) -> DispatcherStatus:
        with self._lock:
            if self._proc is None:
                return self._ended or DispatcherStatus(NOT_STARTED)
            if self._proc.poll() is not None:
                self._reap()
                assert self._ended is not None
                return self._ended
            ok, servers, _ = self._preflight()
            return DispatcherStatus(RUNNING if ok else CHECKING, None, servers)

    def alive(self) -> bool:
        """The process runs. Never blocks and changes nothing: for a state read."""
        proc = self._proc
        return proc is not None and proc.poll() is None

    def wait_ready(self, timeout: float, give_up: Callable[[], bool] = lambda: False) -> DispatcherStatus:
        """Wait until the preflight has passed or the dispatcher has ended, at most ``timeout`` seconds.

        ``give_up`` true ends the wait early.
        """
        deadline = time.monotonic() + timeout
        while True:
            status = self.status()
            if status.state != CHECKING or time.monotonic() >= deadline or give_up():
                return status
            time.sleep(0.2)
