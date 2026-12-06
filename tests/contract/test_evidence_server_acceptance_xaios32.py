"""Independent acceptance tests for the evidence MCP server skeleton (XAIOS-32).

Each test drives ``python -m aios.servers.evidence`` as a real subprocess through the MCP client
library. Self-contained: own helpers, tmp_path only, dynamic everything, nothing under ``var/``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
import yaml
from aios.common import context
from aios.common.errors import RETRYABLE
from aios.common.filelock import FileLock
from aios.evidence import chain
from conftest import drive_interactive
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parents[2]
SERVICES = REPO / "services"
TENANT = "demo-tw-mfg"
RUN = "r-t"
ULID_RE = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
ACTOR = {"type": "agent", "id": "o2c-sales", "session_id": "s1"}

_CONTRACT = yaml.safe_load(
    (REPO / "contracts" / "evidence.tools.yaml").read_text(encoding="utf-8")
)
ALLOWED_CODES = set(_CONTRACT["tools"]["verify_chain"]["errors"]) | {"TIMEOUT"}


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.root = tmp_path / "data"
        self.root.mkdir()
        self.stderr_file = tmp_path / "stderr.txt"
        env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
        env.update(
            PYTHONPATH=str(SERVICES),
            AIOS_TENANT=TENANT,
            AIOS_MODE="build",
            AIOS_RUN_ID=RUN,
            AIOS_DATA_DIR=str(self.root),
            PYTHONIOENCODING="utf-8",
        )
        self.env = env

    @property
    def tdir(self) -> Path:
        return self.root / TENANT

    def chain_path(self, case: str = "C-1") -> Path:
        return self.tdir / "evidence" / f"{case}.jsonl"

    def spool_path(self) -> Path:
        return self.tdir / "spool" / f"{RUN}.jsonl"

    def tree(self) -> list[str]:
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*"))

    def seed(self, mp: pytest.MonkeyPatch, case: str = "C-1", n: int = 3) -> None:
        for key in ("AIOS_TENANT", "AIOS_RUN_ID", "AIOS_DATA_DIR"):
            mp.setenv(key, self.env[key])
        context._reset_for_tests()
        try:
            for i in range(n):
                chain.append(case, "tool_call", ACTOR, f"call {i}")
        finally:
            context._reset_for_tests()

    def put_spool(self, case: str = "C-1", raw: bytes | None = None) -> Path:
        line = {
            "ts": "2026-01-02T03:04:05.123+00:00",
            "tenant_id": TENANT,
            "case_id": case,
            "run_id": RUN,
            "actor": ACTOR,
            "kind": "tool_call",
            "summary": "mcp__erp__get 0",
            "data": {"n": 0},
        }
        path = self.spool_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw if raw is not None else json.dumps(line).encode() + b"\n")
        return path

    def lines(self, case: str = "C-1") -> list[bytes]:
        return self.chain_path(case).read_bytes().split(b"\n")[:-1]

    def session(
        self,
        body: Callable[[ClientSession], Awaitable[Any]],
        env: dict[str, str] | None = None,
    ) -> Any:
        server_env = {**self.env, **(env or {})}

        async def go() -> Any:
            params = StdioServerParameters(
                command=sys.executable,
                args=["-m", "aios.servers.evidence"],
                env=server_env,
            )
            with (
                self.stderr_file.open("w", encoding="utf-8") as err,
                anyio.fail_after(90),
            ):
                async with (
                    stdio_client(params, errlog=err) as (r, w),
                    ClientSession(r, w) as s,
                ):
                    init = await s.initialize()
                    return init, await body(s)

        return anyio.run(go)

    def stderr(self) -> str:
        return (
            self.stderr_file.read_text(encoding="utf-8")
            if self.stderr_file.exists()
            else ""
        )

    def raw(
        self, env: dict[str, str] | None = None, stdin: bytes = b""
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [sys.executable, "-m", "aios.servers.evidence"],
            input=stdin,
            capture_output=True,
            env={**self.env, **(env or {})},
            timeout=10,
            check=False,
        )


@pytest.fixture
def ev(tmp_path: Path) -> Env:
    return Env(tmp_path)


async def call(s: ClientSession, tool: str, args: dict[str, Any]) -> dict[str, Any]:
    res = await s.call_tool(tool, args)
    assert res.isError is False, res.content
    assert res.structuredContent is not None
    assert json.loads(res.content[0].text) == res.structuredContent  # type: ignore[union-attr]
    return res.structuredContent


def assert_error(res: dict[str, Any], code: str, ev: Env) -> None:
    assert set(res) == {"error"}, res
    err = res["error"]
    assert set(err) == {"code", "message", "retryable"}
    assert err["code"] == code
    assert err["code"] in ALLOWED_CODES
    assert err["retryable"] is (code in RETRYABLE)
    assert err["message"].strip()
    assert "Traceback" not in err["message"]
    assert (
        str(ev.tmp) not in err["message"]
        and ".jsonl" not in err["message"]
        and "\\" not in err["message"]
    )


# ---------------------------------------------------------------- startup -----------------------
@pytest.mark.parametrize("mode", ["build", "runtime", "assurance", None])
def test_initialize_all_modes_and_tool_listing(ev: Env, mode: str | None) -> None:
    env = {"AIOS_MODE": mode} if mode else {}
    if mode is None:
        del ev.env["AIOS_MODE"]  # unset means build (context.py)

    async def body(s: ClientSession) -> Any:
        return (await s.list_tools()).tools

    init, tools = ev.session(body, env)
    assert init.serverInfo.name == "evidence"
    assert "verify_chain" in {t.name for t in tools}


def test_tool_schema_has_only_case_id_and_no_tenant(ev: Env) -> None:
    async def body(s: ClientSession) -> Any:
        return (await s.list_tools()).tools

    _, tools = ev.session(body)
    tool = next(t for t in tools if t.name == "verify_chain")
    props = tool.inputSchema.get("properties", {})
    assert set(props) == {"case_id"}
    assert props["case_id"].get("type") == "string"
    assert "tenant" not in json.dumps(tool.inputSchema).lower()


def test_stdout_carries_only_protocol_messages(
    ev: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev.seed(monkeypatch)
    ev.put_spool()
    msgs = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "verify_chain", "arguments": {"case_id": "C-1"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "verify_chain", "arguments": {"case_id": "../x"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "verify_chain", "arguments": {"case_id": "nope"}},
        },
    ]
    # stdin stays open until the responses to ids 1-4 have arrived (no EOF race)
    steps = [(m, m.get("id")) for m in msgs]
    code, out, _ = drive_interactive(ev.env, steps)
    assert code == 0
    parsed = [json.loads(line) for line in out]  # every stdout line is JSON
    assert all(p.get("jsonrpc") == "2.0" for p in parsed)
    assert {p.get("id") for p in parsed} == {1, 2, 3, 4}


@pytest.mark.parametrize(
    "bad",
    [
        {"AIOS_MODE": "Runtime"},
        {"AIOS_MODE": "dev"},
        {"AIOS_MODE": ""},
        {"AIOS_MODE": " build"},
        {"AIOS_TENANT": None},
        {"AIOS_TENANT": ""},
        {"AIOS_TENANT": "Demo"},
        {"AIOS_TENANT": "no-such-tenant"},
        {"AIOS_RUN_ID": "../x"},
        {"AIOS_DATA_DIR": "relative/dir"},
        {"AIOS_DATA_DIR": ""},
    ],
    ids=lambda d: "-".join(f"{k}={v!r}" for k, v in d.items()),
)
def test_refuses_to_start(ev: Env, bad: dict[str, str | None]) -> None:
    for k, v in bad.items():
        if v is None:
            ev.env.pop(k, None)
        else:
            ev.env[k] = v
    proc = ev.raw()
    assert proc.returncode not in (0, None)
    assert proc.stdout == b""
    assert proc.stderr.strip()
    assert ev.tree() == []


def test_refusal_reason_names_the_variable(ev: Env) -> None:
    ev.env["AIOS_MODE"] = "Runtime"
    assert b"AIOS_MODE" in ev.raw().stderr
    ev.env["AIOS_MODE"] = "build"
    ev.env.pop("AIOS_TENANT")
    assert b"AIOS_TENANT" in ev.raw().stderr
    ev.env["AIOS_TENANT"] = "no-such-tenant"
    assert b"no-such-tenant" in ev.raw().stderr or b"missing" in ev.raw().stderr.lower()


# ---------------------------------------------------------------- verify_chain ----------------
def test_happy_path_then_tamper_line_two(
    ev: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev.seed(monkeypatch)
    spool = ev.put_spool()
    spool_bytes = spool.read_bytes()
    second_id = json.loads(ev.lines()[1])["record_id"]

    async def first(s: ClientSession) -> Any:
        a = await call(s, "verify_chain", {"case_id": "C-1"})
        b = await call(
            s, "verify_chain", {"case_id": "C-1"}
        )  # two in a row, idempotent
        return a, b

    _, (a, b) = ev.session(first)
    assert a == {"ok": True, "records": 4, "first_break_at": None}
    assert b == a
    assert set(a) == {"ok", "records", "first_break_at"}
    assert spool.read_bytes() == spool_bytes and spool.exists()
    assert not list(spool.parent.glob("*.ingested*"))
    assert len(ev.lines()) == 4

    lines = ev.lines()
    lines[1] = lines[1].replace(b'"summary":"call 1"', b'"summary":"call X"')
    ev.chain_path().write_bytes(b"\n".join(lines) + b"\n")

    async def second(s: ClientSession) -> Any:
        return await call(s, "verify_chain", {"case_id": "C-1"})

    _, res = ev.session(second)
    assert res == {"ok": False, "records": 1, "first_break_at": second_id}
    assert "error" not in res


def test_broken_chain_with_pending_spool_still_reports_break(
    ev: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev.seed(monkeypatch)
    lines = ev.lines()
    lines[-1] = b"this is not json"
    ev.chain_path().write_bytes(b"\n".join(lines) + b"\n")
    spool = ev.put_spool()
    before_chain, before_spool = ev.chain_path().read_bytes(), spool.read_bytes()

    async def body(s: ClientSession) -> Any:
        return await call(s, "verify_chain", {"case_id": "C-1"})

    _, res = ev.session(body)
    assert res["ok"] is False and res["records"] == 2 and "error" not in res
    assert set(res) == {"ok", "records", "first_break_at"}
    assert ev.chain_path().read_bytes() == before_chain
    assert spool.read_bytes() == before_spool


def test_nonexistent_case_probe(ev: Env) -> None:
    async def body(s: ClientSession) -> Any:
        return await call(s, "verify_chain", {"case_id": "never-written"})

    _, res = ev.session(body)
    assert res == {"ok": True, "records": 0, "first_break_at": None}
    assert ev.tree() == [], f"server created files for a read-only call: {ev.tree()}"


# ---------------------------------------------------------------- errors ----------------------
BAD_IDS: list[Any] = [
    "../x",
    "",
    "CON",
    "con",
    "con.txt",
    "NUL",
    "nul.x",
    "COM1",
    "lpt9.log",
    "a/b",
    "a\\b",
    "C-1\n",
    "C\x001",
    "案件",
    "C-１",
    "-x",
    ".x",
    "a b",
    "a" * 129,
    "a" * 200_000,
    5,
    True,
    None,
    ["C-1"],
    {"a": 1},
    1.5,
]


def test_schema_violations_and_server_keeps_serving(
    ev: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev.seed(monkeypatch)

    async def body(s: ClientSession) -> Any:
        out = []
        for bad in BAD_IDS:
            out.append(
                (repr(bad)[:30], await call(s, "verify_chain", {"case_id": bad}))
            )
        out.append(("missing", await call(s, "verify_chain", {})))
        good = await call(s, "verify_chain", {"case_id": "C-1"})
        return out, good

    _, (results, good) = ev.session(body)
    for label, res in results:
        try:
            assert_error(res, "SCHEMA_VIOLATION", ev)
        except AssertionError as exc:
            raise AssertionError(f"case_id={label}: {res}") from exc
    assert good == {"ok": True, "records": 3, "first_break_at": None}
    assert len(ev.stderr()) < 5000  # no flood


def test_lock_timeout_returns_retryable_timeout(
    ev: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev.seed(monkeypatch)

    async def body(s: ClientSession) -> Any:
        with FileLock(ev.chain_path(), timeout=5):
            held = await call(s, "verify_chain", {"case_id": "C-1"})
        return held, await call(s, "verify_chain", {"case_id": "C-1"})

    _, (held, after) = ev.session(body)
    assert_error(held, "TIMEOUT", ev)
    assert held["error"]["retryable"] is True
    assert str(os.getpid()) not in held["error"]["message"]
    assert after == {"ok": True, "records": 3, "first_break_at": None}


def test_unexpected_failure_is_internal_error_with_id(
    ev: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev.seed(monkeypatch)
    ev.seed(monkeypatch, case="C-2")
    # C-3's chain "file" is a directory: reading it fails in a way nobody anticipated.
    ev.chain_path("C-3").mkdir(parents=True)

    async def body(s: ClientSession) -> Any:
        bad = await call(s, "verify_chain", {"case_id": "C-3"})
        return bad, await call(s, "verify_chain", {"case_id": "C-2"})

    _, (bad, good) = ev.session(body)
    assert_error(bad, "INTERNAL_ERROR", ev)
    assert bad["error"]["retryable"] is False
    ids = ULID_RE.findall(bad["error"]["message"])
    assert len(ids) == 1
    err = ev.stderr()
    assert ids[0] in err and "Traceback" in err
    assert good["ok"] is True


def test_ingest_failure_never_reports_ok(
    ev: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev.seed(monkeypatch)
    ev.chain_path("_platform").mkdir(
        parents=True
    )  # a malformed spool line must be written here
    ev.put_spool(raw=b"garbage not json\n")

    async def body(s: ClientSession) -> Any:
        return await call(s, "verify_chain", {"case_id": "C-1"})

    _, res = ev.session(body)
    assert_error(res, "INTERNAL_ERROR", ev)
    assert "ok" not in res


# ---------------------------------------------------------------- probes ----------------------
def test_unknown_tool_and_extra_arguments_do_not_kill_server(
    ev: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    ev.seed(monkeypatch)

    async def body(s: ClientSession) -> Any:
        unknown = await s.call_tool("append_decision", {"case_id": "C-1"})
        extra = await s.call_tool(
            "verify_chain", {"case_id": "C-1", "tenant": "other-tenant"}
        )
        after = await call(s, "verify_chain", {"case_id": "C-1"})
        return unknown, extra, after

    _, (unknown, extra, after) = ev.session(body)
    assert unknown.isError is True  # no such tool in this ticket
    print(
        "\nPROBE extra args:",
        extra.isError,
        extra.structuredContent,
        [c.text for c in extra.content][:1],
    )  # type: ignore[union-attr]
    assert after == {"ok": True, "records": 3, "first_break_at": None}
    assert not ev.tree() or all("other-tenant" not in p for p in ev.tree())
