"""XAIOS-347: the double-click launcher of the live demo.

Spec: docs/specs/ops-console.md sections 5.6 and 5.19. The launcher is a real process (on Windows through
``demo/start-demo.cmd``), the browser and ``claude`` are fakes (.py files), port 0, temporary data roots. One test per
acceptance criterion (D45).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from http.client import HTTPConnection
from pathlib import Path
from typing import Any, NamedTuple

from aios.console.mcp_agent import TENANT
from test_dispatcher_wake import FAKE, REPO, _wait

START_CMD = REPO / "demo" / "start-demo.cmd"
READY = "示範系統已啟動："

# A browser that only records its command lines. The first one of a profile takes the profile as Chrome does (the
# lock) and lives until the test writes the close file; a later one hands over and ends.
FAKE_BROWSER = r"""
import json, os, socket, sys, time
from pathlib import Path

log = Path(os.environ["FAKE_BROWSER_LOG"])
profile = Path(next(a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--user-data-dir=")))
with log.open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
lock = profile / ("lockfile" if os.name == "nt" else "SingletonLock")
if os.path.lexists(lock):
    sys.exit(0)
if os.name == "nt":
    lock.write_text("", encoding="utf-8")
else:
    os.symlink(f"{socket.gethostname()}-{os.getpid()}", lock)
while not Path(str(log) + ".close").exists():
    time.sleep(0.1)
lock.unlink()
"""

# The preflight part of the dispatcher tests' fake; a run only says its process id and goes on forever.
FAKE_RUN = r"""
Path(os.environ["FAKE_LOG"]).write_text(str(os.getpid()), encoding="utf-8")
time.sleep(600)
"""


def _env(tmp_path: Path, claude: bool = True, record: str = "browser.jsonl") -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE.split('prompt = argv[argv.index("-p") + 1]')[0] + FAKE_RUN, encoding="utf-8")
    browser = tmp_path / "fake_browser.py"
    browser.write_text(FAKE_BROWSER, encoding="utf-8")
    env.update(
        PYTHONPATH=str(REPO / "services"),
        AIOS_CLAUDE_BIN=str(script if claude else tmp_path / "no-claude"),  # never the real one
        AIOS_BROWSER_BIN=str(browser),
        AIOS_PYTHON=sys.executable,
        AIOS_DEMO_NO_PAUSE="1",
        FAKE_BROWSER_LOG=str(tmp_path / record),
        FAKE_LOG=str(tmp_path / "claude.pid"),
    )
    return env


class Launcher:
    """One launcher process; its output goes to a file."""

    def __init__(self, tmp_path: Path, env: dict[str, str], *args: str, name: str = "launcher.out") -> None:
        self.record = Path(env["FAKE_BROWSER_LOG"])
        self.out = tmp_path / name
        entry = [str(START_CMD)] if os.name == "nt" else [sys.executable, "-m", "aios.console.demo_start"]
        with self.out.open("wb") as out:
            self.proc = subprocess.Popen([*entry, *args], cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                                         stdout=out, stderr=subprocess.STDOUT)  # fmt: skip

    def text(self) -> str:
        return self.out.read_text(encoding="utf-8", errors="replace")

    def windows(self) -> list[list[str]]:
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text(encoding="utf-8").splitlines()]

    def ready(self) -> tuple[int, str]:
        """Wait for both windows; the port (from the output) and the token (from the browser's command line)."""

        def up() -> bool:
            assert self.proc.poll() is None, self.text()
            return READY in self.text() and len(self.windows()) >= 2

        _wait("the two windows", up)
        port = int(re.search(READY + r"http://127\.0\.0\.1:(\d+)", self.text()).group(1))
        return port, self.urls()[0].split("#demo=")[1]

    def urls(self) -> list[str]:
        return [a.removeprefix("--app=") for args in self.windows() for a in args if a.startswith("--app=")]

    def profile(self) -> Path:
        return Path(next(a.split("=", 1)[1] for a in self.windows()[0] if a.startswith("--user-data-dir=")))

    def close_windows(self) -> int:
        Path(str(self.record) + ".close").touch()
        return self.proc.wait(timeout=120)


@contextmanager
def _launcher(tmp_path: Path, env: dict[str, str], *args: str, **kwargs: str) -> Iterator[Launcher]:
    launcher = Launcher(tmp_path, env, *args, **kwargs)
    try:
        yield launcher
    finally:
        if launcher.proc.poll() is None:
            Path(str(launcher.record) + ".close").touch()
            try:
                launcher.proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                for pid in _tree(launcher.proc.pid):  # our own processes only
                    _end(pid)
                launcher.proc.kill()


def _request(port: int, token: str, method: str, path: str, body: Any = None) -> tuple[int, Any]:
    with closing(HTTPConnection("127.0.0.1", port, timeout=240)) as connection:
        connection.request(method, path, body=None if body is None else json.dumps(body), headers={"X-Demo-Token": token})
        response = connection.getresponse()
        return response.status, json.loads(response.read())


def _state(port: int, token: str) -> dict[str, Any]:
    status, state = _request(port, token, "GET", "/demo/state")
    assert status == 200, state
    return state


class _Process(NamedTuple):
    pid: int
    parent: int
    started: int  # Windows: creation time in 100 ns; elsewhere 0, because a live process never has a dead parent's id
    name: str


def _processes() -> dict[int, _Process]:
    """Every running process by id (ended ones that are not collected yet are left out)."""
    if os.name == "nt":
        line = '"$($_.ProcessId) $($_.ParentProcessId) $at R $($_.Name)"'
        at = "$at = if ($_.CreationDate) { $_.CreationDate.ToUniversalTime().Ticks } else { 0 }"
        command = ["powershell", "-NoProfile", "-Command", f"Get-CimInstance Win32_Process | % {{ {at}; {line} }}"]
    else:
        command = ["ps", "-A", "-o", "pid=,ppid=,stat=,comm="]
    listed = subprocess.run(
        command, capture_output=True, text=True, errors="replace", check=True, timeout=60
    ).stdout.splitlines()
    found = {}
    for line in filter(str.strip, listed):
        if os.name == "nt":
            pid, parent, started, stat, *name = line.split(maxsplit=4)
        else:
            (pid, parent, stat, *name), started = line.split(maxsplit=3), "0"
        if not stat.startswith("Z"):
            found[int(pid)] = _Process(int(pid), int(parent), int(started), "".join(name))
    return found


def _tree(root: int) -> dict[int, _Process]:
    """The descendants of ``root``, by id.

    Windows keeps the parent id of a process whose parent has ended, and gives ended ids to new processes: a process
    older than the one that has its parent's id now is no child of it (XAIOS-361).
    """
    processes = _processes()
    found = {root: processes[root]} if root in processes else {}
    while more := {pid: p for pid, p in processes.items()
                   if pid not in found and p.parent in found and p.started >= found[p.parent].started}:  # fmt: skip
        found |= more
    found.pop(root, None)
    return found


def _end(pid: int) -> None:
    try:
        os.kill(pid, 9)
    except OSError:
        pass


def _files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_launcher_starts_the_system_and_opens_two_windows(tmp_path: Path) -> None:
    """AC1: two windows with one token, a new round dated today, and the token in no output and no file."""
    root = tmp_path / "data"
    with _launcher(tmp_path, _env(tmp_path), "--data-root", str(root), "--port", "0") as launcher:
        port, token = launcher.ready()
        base = f"http://127.0.0.1:{port}"
        assert launcher.urls() == [f"{base}/#demo={token}", f"{base}/console#demo={token}"]
        assert len(token) > 20 and launcher.profile().is_dir()
        assert not launcher.profile().is_relative_to(root)

        assert _state(port, token)["cases"] == []
        # Usable: the dispatcher was started with the system and its preflight passes with no case asked for.
        _wait("the preflight", lambda: _state(port, token)["agent"]["dispatcher"] == "running")
        assert len(launcher.windows()) == 2
        assert launcher.close_windows() == 0, launcher.text()

    assert not launcher.profile().exists()
    assert token not in launcher.text()
    assert not [name for name, data in _files(root).items() if token.encode() in data]
    # A new round (XAIOS-346): the launcher leaves it to the console, which marks the directory as its own.
    assert (root / TENANT / ".aios-demo-data").is_file()
    with closing(sqlite3.connect(root / TENANT / "erp.sqlite")) as db:
        [sim_time] = db.execute("SELECT sim_time FROM clock WHERE id = 1").fetchone()
    assert datetime.fromisoformat(sim_time).astimezone().date() == datetime.now().astimezone().date()


def test_closing_the_windows_stops_everything(tmp_path: Path) -> None:
    """AC2: with a script case at an approval and a claude run in progress, closing the windows leaves nothing."""
    root = tmp_path / "data"
    with _launcher(tmp_path, _env(tmp_path), "--data-root", str(root), "--port", "0") as launcher:
        port, token = launcher.ready()
        status, script = _request(port, token, "POST", "/demo/cases", {"case": "S04", "mode": "script"})
        assert status == 200, script

        def view(case_id: str) -> dict[str, Any]:
            [case] = [c for c in _state(port, token)["cases"] if c["case_id"] == case_id]
            assert case["state"] != "failed", case["error"]
            return case

        _wait("the approval point", lambda: view(script["case_id"])["state"] == "waiting")
        answer: dict[str, Any] = {"estimate_usd": 0, "spent_usd": 0}
        for _ in range(3):  # as the person does: confirm the numbers the screen shows
            confirm = {key: answer[key] for key in ("estimate_usd", "spent_usd")}
            status, answer = _request(port, token, "POST", "/demo/cases",
                                      {"case": "S08", "mode": "agent", "confirm": confirm})  # fmt: skip
            if status == 200:
                break
        assert status == 200, answer
        pid_file = tmp_path / "claude.pid"
        _wait("the claude run", lambda: pid_file.exists() and pid_file.read_text(encoding="utf-8") != "")
        claude = int(pid_file.read_text(encoding="utf-8"))

        ours = _tree(launcher.proc.pid)
        assert claude in ours and len(ours) >= 6  # browser, dispatcher, claude, the case's MCP servers
        assert launcher.close_windows() == 0, launcher.text()

        # At once: the launcher stopped them itself and the run is paid for. An orphaned dispatcher would also end and
        # charge the run (--stop-with-parent), but only some time after the launcher is gone.
        now = _processes()
        assert [p for p in ours.values() if p.pid in now and now[p.pid].started == p.started] == []
        assert list(root.glob("demo-ledger-*.jsonl"))
        with socket.socket() as probe:
            probe.settimeout(5)
            assert probe.connect_ex(("127.0.0.1", port)) != 0  # nothing listens any more

    [ledger] = root.glob("demo-ledger-*.jsonl")
    lines = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()]
    assert [(x["case_id"], x["total_cost_usd"]) for x in lines] == [(answer["case_id"], 3.0)]  # the whole run budget
    assert not (root / TENANT / "dispatcher" / "running.json").exists()
    assert not launcher.profile().exists() and token not in launcher.text()


def test_launcher_refuses_with_a_clear_reason(tmp_path: Path) -> None:
    """AC3: a data root in var/, one that is already running, no browser: a reason, no window, no data touched."""

    def refused(env: dict[str, str], *args: str) -> str:
        with _launcher(tmp_path, env, *args, "--port", "0", name="refused.out") as second:
            assert second.proc.wait(timeout=120) == 2, second.text()
            assert second.windows() == []
        return second.text()

    inside = REPO / "var" / f"xaios347-{uuid.uuid4().hex}"
    try:
        said = refused(_env(tmp_path, record="var.jsonl"), "--data-root", str(inside))
        assert "示範資料目錄不能放在" in said and not inside.exists()
    finally:
        shutil.rmtree(inside, ignore_errors=True)  # only this test's own directory, if the check failed

    root = tmp_path / "data"
    # No claude: it still starts (a notice), and no dispatcher writes while the second start is tried.
    env = _env(tmp_path, claude=False)
    with _launcher(tmp_path, env, "--data-root", str(root), "--port", "0") as first:
        port, token = first.ready()
        assert "找不到 claude" in first.text()
        before = _files(root)
        said = refused(_env(tmp_path, record="second.jsonl"), "--data-root", str(root))
        assert "已經在執行" in said
        assert _files(root) == before and len(first.windows()) == 2
        assert _state(port, token)["cases"] == []
        assert first.close_windows() == 0, first.text()

    before = _files(root)
    new_root = tmp_path / "never-made"
    for data_root in (root, new_root):
        said = refused(_env(tmp_path, record="none.jsonl"), "--data-root", str(data_root),
                       "--browser", str(tmp_path / "no-browser.exe"))  # fmt: skip
        assert "找不到瀏覽器" in said
    assert _files(root) == before and not new_root.exists()
