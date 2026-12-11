"""XAIOS-66: the dispatcher preflight, run against the real claude CLI and real MCP servers.

Everything lives under tmp_path (AIOS_DATA_DIR); no fixed ports; the repo's var/ is untouched.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
SERVERS = ("tracker", "erp", "gateway", "evidence")
TENANT = "demo-tw-mfg"

pytestmark = pytest.mark.xdist_group("preflight")


@pytest.fixture(autouse=True)
def _require_claude() -> None:
    if shutil.which("claude") is None:
        if os.environ.get("CI"):
            pytest.fail("claude CLI is not on PATH in CI")
        pytest.skip("claude CLI is not on PATH")


def _run(data_dir: Path, *extra: str) -> tuple[int, dict[str, Any], str]:
    env = dict(os.environ)
    env["AIOS_DATA_DIR"] = str(data_dir)
    env["AIOS_TENANT"] = TENANT
    env["PYTHONPATH"] = str(REPO / "services")
    proc = subprocess.run(
        [sys.executable, "-m", "aios.dispatcher.preflight", *extra],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
        check=False,
    )
    return proc.returncode, json.loads(proc.stdout), proc.stdout


def _mcp_config(path: Path, broken: str | None = None) -> Path:
    servers = {}
    for name in SERVERS:
        module = "aios.servers.does_not_exist" if name == broken else f"aios.servers.{name}"
        servers[name] = {
            "type": "stdio",
            "command": sys.executable,
            "args": ["-m", module],
            "env": {
                "PYTHONPATH": str(REPO / "services"),
                "AIOS_TENANT": TENANT,
                "AIOS_MODE": "runtime",
                "AIOS_RUN_ID": "preflight-test",
            },
        }
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8", newline="")
    return path


def test_all_servers_connected_and_config_valid_passes(tmp_path: Path) -> None:
    code, result, out = _run(tmp_path)
    assert code == 0, out
    assert result["ok"] is True, out
    assert {n: result["mcp_servers"][n] for n in SERVERS} == dict.fromkeys(SERVERS, "connected"), out
    assert isinstance(result["claude_code_version"], str) and result["claude_code_version"], out
    assert result["validate_config"]["ok"] is True, out


def test_server_that_cannot_start_fails_preflight(tmp_path: Path) -> None:
    cfg = _mcp_config(tmp_path / "mcp.json", broken="erp")
    code, result, out = _run(tmp_path, "--mcp-config", str(cfg))
    assert code != 0, out
    assert result["ok"] is False, out
    assert result["mcp_servers"]["erp"] != "connected", out
    assert any("erp" in f for f in result["failures"]), out
    for name in ("tracker", "gateway", "evidence"):
        assert result["mcp_servers"][name] == "connected", out


def test_failing_validate_config_fails_preflight(tmp_path: Path) -> None:
    cmd = f'"{sys.executable}" -c "import sys; sys.exit(1)"'
    code, result, out = _run(tmp_path, "--validate-command", cmd)
    assert code != 0, out
    assert result["ok"] is False, out
    assert result["validate_config"]["ok"] is False, out
    assert result["validate_config"]["exit_code"] == 1, out
    assert any("validate_config" in f for f in result["failures"]), out
    assert {n: result["mcp_servers"][n] for n in SERVERS} == dict.fromkeys(SERVERS, "connected"), out


def test_child_killed_after_init_and_result_file_written(tmp_path: Path) -> None:
    var = REPO / "var"
    before = sorted(p.name for p in var.rglob("*")) if var.exists() else None
    code, result, out = _run(tmp_path)
    assert code == 0, out
    assert result["model_called"] is False, out
    assert not {"assistant", "result", "total_cost_usd"} & set(result), out
    written = tmp_path / TENANT / "dispatcher" / "preflight.json"
    assert written.read_text(encoding="utf-8") == out, out
    after = sorted(p.name for p in var.rglob("*")) if var.exists() else None
    assert after == before, out
