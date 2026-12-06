"""Shared harness for the evidence server contract tests (XAIOS-32).

The server runs as a real subprocess (``sys.executable -m aios.servers.evidence``) and is
driven through the MCP client library. Everything lives under ``tmp_path``: no fixed ports,
nothing under the repository's ``var/``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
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


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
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

