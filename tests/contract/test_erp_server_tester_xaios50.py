"""XAIOS-50 independent verification: hostile input, stdout purity, writes and startup gaps.

Complements ``test_erp_server.py`` and reuses its server harness. Everything lives under ``tmp_path``.
"""

from __future__ import annotations

import hashlib
import json
import queue
import shutil
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from conftest import REPO
from mcp import types
from test_erp_server import CONTRACT, GOOD_CALLS, SLICE_A, Erp, assert_error


@pytest.fixture
def server(tmp_path: Path, erp_template: Path) -> Erp:
    return Erp(tmp_path).seed(erp_template)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_no_name_variant_reaches_a_tool(erp_readonly: Erp) -> None:
    names = [
        *[n for n, s in CONTRACT["tools"].items() if s["subset"] == "undeclared"],
        "GET_CUSTOMER",
        "Get_Customer",
        "get_customer ",
        " get_customer",
        "get_customer\x00",
        "get-customer",
        "mcp__erp__get_customer",
        "erp.get_customer",
        "read_tools.get_customer",
        "_customer",
        "_connect",
        "connect_readwrite",
        "__class__",
        "",
    ]
    results = erp_readonly.results([(n, {"customer_id": "C-1001"}) for n in names] + [("get_customer", {"customer_id": "C-1001"})])
    for name, result in zip(names, results[:-1], strict=True):
        assert set(result) == {"error"}, name
        assert result["error"]["code"] == "SCHEMA_VIOLATION", name
    assert results[-1]["customer"]["id"] == "C-1001"


def test_forged_scope_arguments_are_refused_on_every_tool(erp_readonly: Erp) -> None:
    keys = ["tenant", "Tenant_ID", "AIOS_TENANT", "AIOS_DATA_DIR", "data_dir", "db_path", "actor", "__proto__"]
    calls = [(name, {**good, key: "../other"}) for name, good in GOOD_CALLS.items() for key in keys]
    for (name, _), result in zip(calls, erp_readonly.results(calls), strict=True):
        assert_error(result, name, "SCHEMA_VIOLATION")


HOSTILE: list[tuple[str, dict[str, Any]]] = [
    ("get_price", {"product_id": "P-CN-0401", "qty": 10**400}),
    ("get_price", {"product_id": "P-CN-0401", "qty": 0}),
    ("get_price", {"product_id": "P-CN-0401", "qty": -1}),
    ("find_products", {"query": "", "limit": 10**30}),
    ("find_products", {"query": "", "limit": -1}),
    ("find_customers", {"query": "a" * 100_000}),
    ("get_customer", {"customer_id": "a" * 100_000}),
    ("get_customer", {"customer_id": "C-1001\x00"}),
    ("get_customer", {"customer_id": "C-1001'; DELETE FROM customers;--"}),
    ("get_document", {"doc_type": "../../etc/passwd", "doc_id": "1"}),
    ("search_documents", {"doc_type": "quotation", "filters": {"1=1;DROP TABLE customers;--": "x"}}),
    ("search_documents", {"doc_type": "quotation", "filters": {"status": {"$ne": ""}}}),
    ("get_events", {"types": [1, {}]}),
    ("get_events", {"types": ["x"] * 300_000}),
]


def test_hostile_values_are_error_data_without_internals_and_write_nothing(erp_readonly: Erp) -> None:
    before, files = _digest(erp_readonly.database), erp_readonly.files()
    results = erp_readonly.results([*HOSTILE, ("get_product", {"product_id": "P-CN-0401"})])
    for (name, _), result in zip(HOSTILE, results[:-1], strict=True):
        assert set(result) == {"error"}, name
        assert result["error"]["code"] in CONTRACT["tools"][name]["errors"], (name, result["error"]["code"])
        message = result["error"]["message"]
        for internal in ("Traceback", 'File "', str(erp_readonly.tmp_path), str(REPO), erp_readonly.tmp_path.as_posix()):
            assert internal not in message, (name, internal)
    assert results[-1]["product"]["id"] == "P-CN-0401"
    assert _digest(erp_readonly.database) == before
    assert erp_readonly.files() == files


def test_locked_database_is_retryable_erp_unavailable(server: Erp) -> None:
    with closing(sqlite3.connect(server.database)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        (result,) = server.results([("get_customer", {"customer_id": "C-1001"})])
        writer.rollback()
    assert_error(result, "get_customer", "ERP_UNAVAILABLE")
    assert result["error"]["retryable"] is True


def _message(identifier: int | None, method: str, params: dict[str, Any]) -> bytes:
    if identifier is None:
        model: Any = types.JSONRPCNotification(jsonrpc="2.0", method=method, params=params)
    else:
        model = types.JSONRPCRequest(jsonrpc="2.0", id=identifier, method=method, params=params)
    return model.model_dump_json(by_alias=True, exclude_none=True).encode("utf-8") + b"\n"


def test_stdout_carries_only_protocol_messages_with_a_legacy_console_encoding(server: Erp) -> None:
    """Errors, warnings, garbage input and Chinese text must never put a stray line on stdout."""
    with closing(sqlite3.connect(server.database)) as con, con:
        con.execute("INSERT INTO quotations VALUES ('Q-壞', 'CASE-2', 'C-1001', '{no', 'NET30', '2026-12-31', 'issued')")
    env = {**server.env, "PYTHONIOENCODING": "cp1252", "PYTHONUTF8": "0"}
    calls = [
        ("get_customer", {"customer_id": "C-9001"}),
        ("get_document", {"doc_type": "quotation", "doc_id": "Q-壞"}),  # INTERNAL_ERROR, traceback
        ("未知工具", {}),
        ("get_customer", {"customer_id": "C-9001", "租戶": "x"}),
        ("get_product", {"product_id": "P-CN-0401"}),
    ]
    stderr_file = server.tmp_path / "raw-stderr.txt"
    lines: queue.Queue[bytes] = queue.Queue()
    with stderr_file.open("wb") as errlog:
        process = subprocess.Popen(
            [sys.executable, "-m", "aios.servers.erp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=errlog,
            env=env,
        )
        assert process.stdin and process.stdout
        reader = threading.Thread(target=lambda: [lines.put(x) for x in iter(process.stdout.readline, b"")], daemon=True)
        reader.start()
        seen: list[dict[str, Any]] = []

        def exchange(data: bytes, wait_for: int | None) -> None:
            process.stdin.write(data)
            process.stdin.flush()
            while wait_for is not None:
                seen.append(json.loads(lines.get(timeout=30).decode("utf-8")))
                if seen[-1].get("id") == wait_for:
                    return

        try:
            hello = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
            exchange(_message(1, "initialize", hello), 1)
            exchange(_message(None, "notifications/initialized", {}), None)
            exchange(b"this is not json\n", None)
            for number, (name, arguments) in enumerate(calls, start=2):
                exchange(_message(number, "tools/call", {"name": name, "arguments": arguments}), number)
            process.stdin.close()
            assert process.wait(timeout=30) == 0
            reader.join(10)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            process.stdout.close()
    while not lines.empty():
        seen.append(json.loads(lines.get().decode("utf-8")))
    assert all(message["jsonrpc"] == "2.0" for message in seen)
    answers = {m["id"]: m["result"]["structuredContent"] for m in seen if m.get("id", 0) > 1}
    assert answers[2]["customer"]["name"]["untrusted"]
    assert answers[3]["error"]["code"] == "INTERNAL_ERROR"
    assert answers[6]["product"]["id"] == "P-CN-0401"
    assert b"Traceback" in stderr_file.read_bytes()


def _start_on_repo_copy(server: Erp, root: Path) -> subprocess.CompletedProcess[bytes]:
    code = (
        "import functools, sys\n"
        "from pathlib import Path\n"
        "from aios.servers import erp\n"
        "erp.startup_or_exit = functools.partial(erp.startup_or_exit, Path(sys.argv[1]))\n"
        "erp.main()\n"
    )
    return subprocess.run(
        [sys.executable, "-c", code, str(root)], input=b"", capture_output=True, env=server.env, timeout=60, check=False
    )


def test_invalid_configuration_of_an_existing_tenant_stops_the_server(tmp_path: Path) -> None:
    server = Erp(tmp_path)  # no database
    root = tmp_path / "repo-copy"
    for part in ("config", "contracts", "assurance", ".claude/agents", ".claude/skills", ".claude/hooks"):
        shutil.copytree(REPO / part, root / part, ignore=shutil.ignore_patterns("__pycache__"))
    for name in (".mcp.json", ".claude/settings.json"):
        shutil.copyfile(REPO / name, root / name)
    intact = _start_on_repo_copy(server, root)
    assert intact.returncode == 0, intact.stderr  # the copy itself is valid
    (root / "config" / "platform.yaml").write_text("mcp_servers: [", encoding="utf-8")
    broken = _start_on_repo_copy(server, root)
    assert broken.returncode == 1, broken.stderr
    assert broken.stdout == b""
    assert "platform.yaml" in broken.stderr.decode("utf-8", "replace")
    assert server.files() == []


def test_a_missing_data_directory_is_never_created(tmp_path: Path) -> None:
    server = Erp(tmp_path)
    missing = tmp_path / "not-there"
    server.env["AIOS_DATA_DIR"] = str(missing)
    assert set(server.tools()) == SLICE_A
    for (name, _), result in zip(GOOD_CALLS.items(), server.results(list(GOOD_CALLS.items())), strict=True):
        assert_error(result, name, "ERP_UNAVAILABLE")
    assert not missing.exists()
