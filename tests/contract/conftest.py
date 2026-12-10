"""Shared harness for the evidence server contract tests (XAIOS-32).

The server runs as a real subprocess (``sys.executable -m aios.servers.evidence``) and is
driven through the MCP client library. Everything lives under ``tmp_path``: no fixed ports,
nothing under the repository's ``var/``.
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parents[2]
SERVICES = REPO / "services"
TENANT = "demo-tw-mfg"
RUN_ID = "r-t"
SESSION_TIMEOUT = 60

# Test-only launcher: injects one fault into the real server process, then runs main().
LAUNCHER = """
import os
from aios.evidence import chain, spool
from aios.servers import evidence

fault = os.environ.get("AIOS_TEST_FAULT", "")
if fault == "short_lock":
    chain.LOCK_TIMEOUT_SECONDS = 0.3
elif fault == "ingest_boom":
    def _boom(*args, **kwargs):
        raise RuntimeError("secret detail at /etc/very/secret/path")
    spool.ingest = _boom
elif fault == "verify_boom":
    def _boom(*args, **kwargs):
        raise RuntimeError("secret detail at /etc/very/secret/path")
    chain.verify = _boom
elif fault == "spool_timeout":
    from aios.common.filelock import LockTimeout
    def _timeout(*args, **kwargs):
        raise LockTimeout("could not get the lock; retry later")
    spool.ingest = _timeout
evidence.main()
"""


def drive_interactive(
    env: dict[str, str],
    steps: list[tuple[dict[str, Any] | None, int | None]],
    *,
    timeout: float = 20,
    module: str = "aios.servers.evidence",
) -> tuple[int, list[str], str]:
    """Drive the server step by step; return (exit code, every stdout line, stderr).

    Each step is ``(message, wait_for_id)``: write ``message`` (if any) to stdin, then read
    stdout until the response with id ``wait_for_id`` arrives (if any). Only then is stdin
    closed, so the server cannot see EOF before it has answered. Reads have a hard deadline
    (reader threads + queues; ``selectors`` does not work on Windows pipes) and the process
    is always killed in ``finally``.
    """
    out_q: queue.Queue[bytes | None] = queue.Queue()
    err_chunks: list[bytes] = []
    deadline = time.monotonic() + timeout
    proc = subprocess.Popen(
        [sys.executable, "-m", module],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    stdout, stderr = proc.stdout, proc.stderr

    def pump_out() -> None:
        for raw in iter(stdout.readline, b""):
            out_q.put(raw)
        out_q.put(None)

    def pump_err() -> None:
        err_chunks.append(stderr.read())

    threads = [threading.Thread(target=pump_out, daemon=True), threading.Thread(target=pump_err, daemon=True)]
    for t in threads:
        t.start()
    lines: list[str] = []
    eof = False

    def drain(until_id: int | None) -> None:
        nonlocal eof
        seen = False
        while until_id is not None and not seen:
            remaining = deadline - time.monotonic()
            assert remaining > 0, f"timed out waiting for response id {until_id}; got {lines}"
            try:
                raw = out_q.get(timeout=remaining)
            except queue.Empty:
                raise AssertionError(f"timed out waiting for response id {until_id}; got {lines}") from None
            if raw is None:
                eof = True
                raise AssertionError(f"server closed stdout before answering id {until_id}; got {lines}")
            text = raw.decode("utf-8").strip()
            if text:
                lines.append(text)
                try:
                    seen = json.loads(text).get("id") == until_id
                except (ValueError, AttributeError):
                    pass  # the caller's assertions report non-JSON lines

    try:
        for message, wait_id in steps:
            if message is not None:
                proc.stdin.write(json.dumps(message).encode("utf-8") + b"\n")
                proc.stdin.flush()
            drain(wait_id)
        proc.stdin.close()
        code = proc.wait(timeout=max(1.0, deadline - time.monotonic()))
        while not eof:  # collect everything emitted until the pipe closes
            try:
                raw = out_q.get(timeout=5)
            except queue.Empty:
                break
            if raw is None:
                eof = True
            elif raw.strip():
                lines.append(raw.decode("utf-8").strip())
        threads[1].join(5)
        return code, lines, b"".join(err_chunks).decode("utf-8", "replace")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        for stream in (proc.stdin, stdout, stderr):
            stream.close()


@dataclass
class Harness:
    tmp_path: Path
    data_root: Path
    env: dict[str, str]
    stderr_file: Path = field(init=False)
    server_name: str = ""
    shared_session: Any = None  # set only on the module-wide read-only server (``harness_readonly``)

    def __post_init__(self) -> None:
        self.stderr_file = self.tmp_path / "server-stderr.txt"

    @property
    def tenant_dir(self) -> Path:
        return self.data_root / TENANT

    def command(self, fault: str | None = None) -> tuple[list[str], dict[str, str]]:
        env = dict(self.env)
        if fault is None:
            return [sys.executable, "-m", "aios.servers.evidence"], env
        env["AIOS_TEST_FAULT"] = fault
        return [sys.executable, "-c", LAUNCHER], env

    def run_session(
        self,
        body: Callable[[ClientSession], Awaitable[Any]],
        *,
        fault: str | None = None,
        env: dict[str, str] | None = None,
    ) -> Any:
        if self.shared_session is not None:
            assert fault is None and not env, "the shared read-only server runs the plain server only"

            async def shared_body() -> Any:
                with anyio.fail_after(SESSION_TIMEOUT):
                    return await body(self.shared_session.session)

            self.server_name = self.shared_session.server_name
            return self.shared_session.run_coroutine(shared_body())
        args, server_env = self.command(fault)
        if env:
            server_env.update(env)

        async def go() -> Any:
            params = StdioServerParameters(command=sys.executable, args=args[1:], env=server_env)
            with self.stderr_file.open("w", encoding="utf-8") as errlog, anyio.fail_after(SESSION_TIMEOUT):
                async with stdio_client(params, errlog=errlog) as (read, write), ClientSession(read, write) as session:
                    self.server_name = (await session.initialize()).serverInfo.name
                    return await body(session)

        return anyio.run(go)

    def call(self, tool: str, arguments: dict[str, Any], **kw: Any) -> dict[str, Any]:
        async def body(session: ClientSession) -> dict[str, Any]:
            result = await session.call_tool(tool, arguments)
            assert result.isError is False, result.content
            # structuredContent and the text content must say the same thing
            assert result.structuredContent is not None
            assert json.loads(result.content[0].text) == result.structuredContent  # type: ignore[union-attr]
            return result.structuredContent

        return self.run_session(body, **kw)

    def stderr(self) -> str:
        return self.stderr_file.read_text(encoding="utf-8") if self.stderr_file.exists() else ""

    def spawn_raw(self, env: dict[str, str], stdin: bytes = b"") -> subprocess.CompletedProcess[bytes]:
        """Run the entry point to completion (stdin closed after ``stdin``); capture raw bytes."""
        return subprocess.run(
            [sys.executable, "-m", "aios.servers.evidence"],
            input=stdin,
            capture_output=True,
            env=env,
            timeout=10,
            check=False,
        )

    def spawn_interactive(
        self,
        steps: list[tuple[dict[str, Any] | None, int | None]],
        *,
        timeout: float = 20,
    ) -> tuple[int, list[str], str]:
        """Drive the server step by step (see ``drive_interactive``)."""
        return drive_interactive(self.env, steps, timeout=timeout)

    # --- in-process data setup (same tenant / data dir as the server subprocess) ----------
    def seed_chain(self, monkeypatch: pytest.MonkeyPatch, case: str = "C-1", n: int = 3) -> None:
        from aios.common import context
        from aios.evidence import chain

        for key in ("AIOS_TENANT", "AIOS_RUN_ID", "AIOS_DATA_DIR"):
            monkeypatch.setenv(key, self.env[key])
        context._reset_for_tests()
        try:
            for i in range(n):
                chain.append(case, "tool_call", {"type": "agent", "id": "o2c-sales", "session_id": "s1"}, f"call {i}")
        finally:
            context._reset_for_tests()

    def chain_path(self, case: str = "C-1") -> Path:
        return self.tenant_dir / "evidence" / f"{case}.jsonl"

    def spool_path(self, run: str = RUN_ID) -> Path:
        return self.tenant_dir / "spool" / f"{run}.jsonl"

    def put_spool(self, case: str = "C-1") -> Path:
        line = {
            "ts": "2026-01-02T03:04:05.123+00:00",
            "tenant_id": TENANT,
            "case_id": case,
            "run_id": RUN_ID,
            "actor": {"type": "agent", "id": "o2c-sales", "session_id": "s1"},
            "kind": "tool_call",
            "summary": "mcp__erp__get 0",
            "data": {"n": 0},
        }
        path = self.spool_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(json.dumps(line).encode("utf-8") + b"\n")
        return path

    def chain_lines(self, case: str = "C-1") -> list[bytes]:
        return self.chain_path(case).read_bytes().split(b"\n")[:-1]

    def break_tail(self, case: str = "C-1") -> None:
        """Make the last line unparsable, so that appending (spool ingest) raises ChainBroken."""
        lines = self.chain_lines(case)
        lines[-1] = b"this is not json"
        self.chain_path(case).write_bytes(b"\n".join(lines) + b"\n")

    def tamper_line(self, index: int, case: str = "C-1") -> None:
        lines = self.chain_lines(case)
        lines[index] = lines[index].replace(b'"summary":"call 1"', b'"summary":"call X"')
        assert lines[index] != self.chain_lines(case)[index], "tamper did not change the line"
        self.chain_path(case).write_bytes(b"\n".join(lines) + b"\n")


def make_harness(tmp_path: Path) -> Harness:
    data_root = tmp_path / "data"
    data_root.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    env.update(
        PYTHONPATH=str(SERVICES),
        AIOS_TENANT=TENANT,
        AIOS_MODE="build",
        AIOS_RUN_ID=RUN_ID,
        AIOS_DATA_DIR=str(data_root),
        PYTHONIOENCODING="utf-8",
    )
    return Harness(tmp_path=tmp_path, data_root=data_root, env=env)


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    return make_harness(tmp_path)


# --- in-process access to the write tools (XAIOS-40) ----------------------------------------
class InProc:
    """The evidence write tools called directly (no hook, no subprocess) on a tmp_path data dir."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from aios.common import context
        from aios.common.config import load_for_service

        self.data_root = tmp_path / "inproc-data"
        self.data_root.mkdir()
        self.monkeypatch = monkeypatch
        self._context = context
        monkeypatch.setenv("AIOS_TENANT", TENANT)
        monkeypatch.setenv("AIOS_DATA_DIR", str(self.data_root))
        monkeypatch.setenv("AIOS_RUN_ID", RUN_ID)
        self.set_mode("runtime")
        self.roster = load_for_service().roster

    def set_mode(self, mode: str) -> None:
        self.monkeypatch.setenv("AIOS_MODE", mode)
        self._context._reset_for_tests()

    def tools(self, roster: Any = None) -> tuple[Any, Any]:
        from aios.servers.evidence import make_write_tools

        return make_write_tools(self.roster if roster is None else roster)

    def chain_path(self, case: str = "C-1") -> Path:
        return self.data_root / TENANT / "evidence" / f"{case}.jsonl"

    def chain_bytes(self, case: str = "C-1") -> bytes:
        path = self.chain_path(case)
        return path.read_bytes() if path.exists() else b""

    def records(self, case: str = "C-1") -> list[dict[str, Any]]:
        return [json.loads(x) for x in self.chain_bytes(case).split(b"\n") if x]


@pytest.fixture
def inproc(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = InProc(tmp_path, monkeypatch)
    yield state
    state._context._reset_for_tests()




# --- XAIOS-105: shared, pre-seeded erp data for the contract tests ----------------------------
@pytest.fixture(scope="session")
def erp_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Seed the demo ERP database once per worker (the demo reset plus the test rows).

    Tests copy this directory into their own ``tmp_path`` instead of running a ``demo reset``
    subprocess each. The template itself is never handed to a test, so nothing can change it.
    """
    import test_erp_server

    seeded = test_erp_server.Erp(tmp_path_factory.mktemp("erp-template")).seed_from_scratch()
    return seeded.data_root


class SharedSession:
    """One long-lived MCP client session (one server subprocess) driven from a helper thread.

    The session is entered and left by the same task, on its own event loop, so it shuts down
    cleanly on Windows too. Only tests that never write may use it (see ``erp_readonly``).
    """

    def __init__(self, args: list[str], env: dict[str, str], stderr_file: Path, server_name: str) -> None:
        self._args, self._env, self._stderr_file, self._server_name = args, env, stderr_file, server_name
        self.server_name = ""
        self._ready = threading.Event()
        self._loop: Any = None
        self._stop: Any = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._session: ClientSession | None = None

    def start(self) -> None:
        self._thread.start()
        assert self._ready.wait(SESSION_TIMEOUT), "shared session did not start"
        if self._error is not None:
            raise self._error

    def _run(self) -> None:
        try:
            anyio.run(self._main)
        except BaseException as exc:  # noqa: BLE001 - reported to the starting thread
            self._error = exc
            self._ready.set()

    async def _main(self) -> None:
        import asyncio

        params = StdioServerParameters(command=sys.executable, args=self._args, env=self._env)
        with self._stderr_file.open("w", encoding="utf-8") as errlog:
            async with stdio_client(params, errlog=errlog) as (read, write), ClientSession(read, write) as session:
                self.server_name = (await session.initialize()).serverInfo.name
                assert self.server_name == self._server_name
                self._session = session
                self._loop = asyncio.get_running_loop()
                self._stop = asyncio.Event()
                self._ready.set()
                await self._stop.wait()

    @property
    def session(self) -> ClientSession:
        assert self._session is not None
        return self._session

    def run_coroutine(self, coroutine: Any) -> Any:
        """Run a coroutine on the session's own event loop and wait for its result."""
        import asyncio

        assert self._loop is not None
        return asyncio.run_coroutine_threadsafe(coroutine, self._loop).result(SESSION_TIMEOUT + 5)

    def run(self, body: Callable[[ClientSession], Any]) -> Any:
        async def go() -> Any:
            with anyio.fail_after(SESSION_TIMEOUT):
                return await body(self.session)

        return self.run_coroutine(go())

    def close(self) -> None:
        if self._loop is not None and self._stop is not None:
            self._loop.call_soon_threadsafe(self._stop.set)
        self._thread.join(SESSION_TIMEOUT)
        assert not self._thread.is_alive(), "shared session did not shut down"


@pytest.fixture(scope="module")
def _shared_erp(tmp_path_factory: pytest.TempPathFactory, erp_template: Path) -> Any:
    """A seeded erp data directory and one server session for the read-only tests of a module."""
    import test_erp_server

    base = tmp_path_factory.mktemp("erp-shared")
    shared = test_erp_server.Erp(base)
    shared.seed(erp_template)
    args, env = shared.launch_args("", None, None)
    session = SharedSession(args, env, shared.stderr_file, "erp")
    session.start()
    shared.shared_session = session
    try:
        yield shared
    finally:
        session.close()


@pytest.fixture
def erp_readonly(_shared_erp: Any) -> Any:
    """The shared erp server for a test that only reads.

    Isolation guard: the database bytes and the data directory listing must be identical before
    and after the test, so a test that writes cannot silently change what the next one sees.
    """
    import hashlib

    def state() -> tuple[str, list[str]]:
        return hashlib.sha256(_shared_erp.database.read_bytes()).hexdigest(), _shared_erp.files()

    before = state()
    yield _shared_erp
    assert state() == before, "a test using the shared read-only erp server changed its data"


@pytest.fixture(scope="module")
def _shared_harness(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """An empty evidence data directory and one server session for the read-only tests of a module."""
    shared = make_harness(tmp_path_factory.mktemp("evidence-shared"))
    args, env = shared.command()
    session = SharedSession(args[1:], env, shared.stderr_file, "evidence")
    session.start()
    shared.shared_session = session
    try:
        yield shared
    finally:
        session.close()


@pytest.fixture
def harness_readonly(_shared_harness: Harness) -> Any:
    """The shared evidence server for a test that only reads (bad input, listings).

    Isolation guard: the data directory must be exactly as empty after the test as before it,
    so a test that writes cannot silently change what the next one sees.
    """

    def tree() -> list[str]:
        return sorted(p.relative_to(_shared_harness.data_root).as_posix() for p in _shared_harness.data_root.rglob("*"))

    before = tree()
    assert before == [], "the shared evidence data directory must start empty"
    yield _shared_harness
    assert tree() == before, "a test using the shared read-only evidence server wrote data"
