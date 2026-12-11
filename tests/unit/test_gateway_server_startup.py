"""Gateway MCP server startup (XAIOS-63, AC5): a tenant whose approvals file is empty does not start."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

TENANT = "demo-tw-mfg"


def test_ac5_empty_approvals_file_exits_1_with_empty_stdout(repo_copy: Path, tmp_path: Path) -> None:
    (repo_copy / "config" / "tenants" / TENANT / "policy" / "approvals.yaml").write_text("", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    env.update(
        PYTHONPATH=str(repo_copy / "services"),
        AIOS_TENANT=TENANT,
        AIOS_MODE="build",
        AIOS_RUN_ID="r-t",
        AIOS_DATA_DIR=str(tmp_path / "data"),
        PYTHONIOENCODING="utf-8",
    )
    done = subprocess.run(
        [sys.executable, "-m", "aios.servers.gateway"],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 1, done.stderr
    assert done.stdout == b""
    assert b"ERROR" in done.stderr
