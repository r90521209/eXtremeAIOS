"""XAIOS-51 CONTROL: no MCP server can reach the ERP write functions.

The scan follows every import (top level, inside functions, relative, and module names given as
strings) from every module under ``aios/servers/``. If a write module is anywhere in that
closure the control fails. A future gateway server, which must reach the writes through the
gateway, has to change this test deliberately and under review.
"""

from __future__ import annotations

import ast
import os
import shutil
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from aios.adapters.erp.mock import db, writes
from aios.common import context
from aios.tools import demo

REPO = Path(__file__).resolve().parents[2]
SERVICES = REPO / "services"
WRITE_MODULES = {
    "aios.adapters.erp.mock.writes",
    "aios.adapters.erp.mock.write_framework",
    "aios.adapters.erp.mock.customer_input",
    "aios.adapters.erp.mock.sim_clock",  # writes clock, events and scheduled_events
}


def _module_file(services: Path, name: str) -> Path | None:
    base = services.joinpath(*name.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


def _imported_names(name: str, path: Path) -> Iterator[str]:
    package = name if path.name == "__init__.py" else name.rpartition(".")[0]
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".")
                parts = parts[: len(parts) - node.level + 1]
                base = ".".join([*parts, base] if base else parts)
            yield base
            for alias in node.names:
                yield f"{base}.{alias.name}"
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("aios."):
            yield node.value  # importlib.import_module("aios....")


def reachable_write_modules(services: Path) -> dict[str, list[str]]:
    """Write modules importable from the MCP servers, each with the import chain that reaches it."""
    servers = sorted((services / "aios" / "servers").rglob("*.py"))
    queue = [[".".join(p.relative_to(services).with_suffix("").parts).removesuffix(".__init__")] for p in servers]
    seen: set[str] = set()
    found: dict[str, list[str]] = {}
    while queue:
        chain = queue.pop(0)
        name = chain[-1]
        path = _module_file(services, name)
        if name in seen or path is None or name.split(".")[0] != "aios":
            continue
        seen.add(name)
        if name in WRITE_MODULES:
            found[name] = chain
        parent = name.rpartition(".")[0]  # importing a module runs its parent packages
        for imported in [parent, *_imported_names(name, path)]:
            if imported:
                queue.append([*chain, imported])
    return found


def test_no_mcp_server_reaches_the_write_modules():
    assert all(_module_file(SERVICES, name) for name in WRITE_MODULES)
    assert list((SERVICES / "aios" / "servers").glob("*.py"))
    assert reachable_write_modules(SERVICES) == {}


FAKE_TOOLS = {
    "direct": "from aios.adapters.erp.mock.writes import MockErpWriter\n",
    "module_from_package": "from aios.adapters.erp.mock import writes\n",
    "plain_import": "import aios.adapters.erp.mock.write_framework\n",
    "inside_the_handler": (
        "def fake_tool():\n    from aios.adapters.erp.mock import writes\n"
        "    return writes.MockErpWriter().create_quotation\n"
    ),
    "relative": "from ..adapters.erp.mock import writes\n",
    "by_name": "import importlib\nm = importlib.import_module('aios.adapters.erp.mock.writes')\n",
    "sim_clock_direct": "from aios.adapters.erp.mock import sim_clock\n",
    "sim_clock_plain_import": "import aios.adapters.erp.mock.sim_clock\n",
    "through_a_helper": "from aios.common import fake_helper\n",
}


@pytest.mark.parametrize("variant", sorted(FAKE_TOOLS))
def test_the_scan_reports_a_fake_tool_that_calls_a_write(tmp_path: Path, variant: str):
    services = tmp_path / "services"
    shutil.copytree(SERVICES, services, ignore=shutil.ignore_patterns("__pycache__"))
    (services / "aios" / "common" / "fake_helper.py").write_text(
        "from aios.adapters.erp.mock import writes\n", encoding="utf-8"
    )
    assert reachable_write_modules(services) == {}  # the helper alone is not reachable
    (services / "aios" / "servers" / "fake.py").write_text(FAKE_TOOLS[variant], encoding="utf-8")
    assert reachable_write_modules(services)


def test_importing_the_servers_does_not_load_the_write_modules():
    code = (
        "import importlib, pkgutil, sys, aios.servers\n"
        "for m in pkgutil.walk_packages(aios.servers.__path__, 'aios.servers.'):\n"
        "    importlib.import_module(m.name)\n"
        f"print(sorted(set(sys.modules) & {WRITE_MODULES!r}))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        env={**os.environ, "PYTHONPATH": str(SERVICES)},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "[]"


def test_the_erp_contract_has_no_write_tool():
    contract = yaml.safe_load((REPO / "contracts" / "erp.tools.yaml").read_text(encoding="utf-8"))
    actions = yaml.safe_load((REPO / "config" / "processes" / "o2c" / "actions.yaml").read_text(encoding="utf-8"))
    write_ops = {a[k] for a in actions["actions"].values() for k in ("erp_op", "compensation") if a[k]}
    assert set(writes.OPERATIONS) <= write_ops
    assert not set(contract["tools"]) & (write_ops | set(writes.OPERATIONS))


def test_read_only_connection_still_cannot_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AIOS_TENANT", "demo-tw-mfg")
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    try:
        assert demo.main(["reset"]) == 0
        with closing(db.connect_readonly()) as connection, pytest.raises(sqlite3.OperationalError):
            connection.execute("DELETE FROM inventory")
    finally:
        context._reset_for_tests()
