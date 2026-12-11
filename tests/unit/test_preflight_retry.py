"""XAIOS-140: preflight retried until the timeout still reports the real server statuses.

A fake ``claude`` (first on PATH) takes 4 s, prints one ``system/init`` line with erp "pending"
and then hangs, so the preflight has to kill it. Slow (about 20 s) by design.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SERVERS = ("tracker", "erp", "gateway", "evidence")

FAKE = """\
import json, sys, time
time.sleep(4)
servers = [
    {"name": n, "status": "pending" if n == "erp" else "connected"}
    for n in ("tracker", "erp", "gateway", "evidence")
]
print(json.dumps({"type": "system", "subtype": "init", "mcp_servers": servers,
                  "claude_code_version": "0.0.0-fake"}), flush=True)
time.sleep(600)
"""


def _install_fake_claude(bin_dir: Path) -> None:
    bin_dir.mkdir()
    script = bin_dir / "fake_claude.py"
    script.write_text(FAKE, encoding="utf-8", newline="")
    if os.name == "nt":
        (bin_dir / "claude.cmd").write_text(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n',
            encoding="utf-8",
            newline="",
        )
    else:
        launcher = bin_dir / "claude"
        launcher.write_text(
            f'#!{sys.executable}\nimport runpy, sys\nrunpy.run_path({str(script)!r}, run_name="__main__")\n',
            encoding="utf-8",
            newline="",
        )
        launcher.chmod(0o755)


def test_retry_until_timeout_reports_last_complete_probe(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    _install_fake_claude(bin_dir)
    env = dict(os.environ)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    env["PYTHONPATH"] = str(REPO / "services")
    env["AIOS_DATA_DIR"] = str(tmp_path / "data")
    validate = f'"{sys.executable}" -c "import sys; sys.exit(0)"'
    started = time.monotonic()
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "aios.dispatcher.preflight",
            "--timeout",
            "20",
            "--data-dir",
            str(tmp_path / "data"),
            "--validate-command",
            validate,
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    elapsed = time.monotonic() - started
    out = proc.stdout + proc.stderr
    assert proc.returncode != 0, out
    result = json.loads(proc.stdout)
    assert result["ok"] is False, out
    assert set(result["mcp_servers"]) == set(SERVERS), out
    expected = {n: "pending" if n == "erp" else "connected" for n in SERVERS}
    assert result["mcp_servers"] == expected, out
    assert any("erp" in f for f in result["failures"]), out
    assert result["attempts"] >= 1, out
    assert elapsed <= 30, out
