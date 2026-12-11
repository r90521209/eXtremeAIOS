"""Shared harness for the evidence server contract tests (XAIOS-32).

The server runs as a real subprocess (``sys.executable -m aios.servers.evidence``) and is
driven through the MCP client library. Everything lives under ``tmp_path``: no fixed ports,
nothing under the repository's ``var/``.
"""

from __future__ import annotations

import json
import os
import sys
import threading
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


    # --- in-process data setup (same tenant / data dir as the server subprocess) ----------

    def chain_path(self, case: str = "C-1") -> Path:
        return self.tenant_dir / "evidence" / f"{case}.jsonl"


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


# --- XAIOS-105: shared, pre-seeded erp data for the contract tests ----------------------------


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
