"""XAIOS-166: a claude version that differs from the pinned one fails the preflight."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]

FAKE = """\
import json
servers = [{"name": n, "status": "connected"} for n in ("tracker", "erp", "gateway", "evidence")]
print(json.dumps({"type": "system", "subtype": "init", "mcp_servers": servers,
                  "claude_code_version": "0.0.0"}), flush=True)
"""


def _install_fake_claude(bin_dir: Path) -> None:
    bin_dir.mkdir()
    script = bin_dir / "fake_claude.py"
    script.write_text(FAKE, encoding="utf-8", newline="")
    if os.name == "nt":
        (bin_dir / "claude.cmd").write_text(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8", newline=""
        )
    else:
        launcher = bin_dir / "claude"
        launcher.write_text(
            f'#!{sys.executable}\nimport runpy\nrunpy.run_path({str(script)!r}, run_name="__main__")\n',
            encoding="utf-8",
            newline="",
        )
        launcher.chmod(0o755)


def test_version_differing_from_pinned_fails_preflight(tmp_path: Path) -> None:
    cfg = yaml.safe_load((REPO / "config/runtime/dispatcher.yaml").read_text(encoding="utf-8"))
    assert cfg["preflight"]["pinned_claude_code_version"] is not None
    bin_dir = tmp_path / "bin"
    _install_fake_claude(bin_dir)
    env = dict(os.environ)
    env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
    env["PYTHONPATH"] = str(REPO / "services")
    env["AIOS_DATA_DIR"] = str(tmp_path / "data")
    env["AIOS_TENANT"] = "demo-tw-mfg"
    proc = subprocess.run(
        [
            sys.executable, "-m", "aios.dispatcher.preflight", "--timeout", "20",
            "--data-dir", str(tmp_path / "data"),
            "--validate-command", f'"{sys.executable}" -c "import sys; sys.exit(0)"',
        ],
        cwd=REPO, env=env, capture_output=True, text=True, encoding="utf-8", timeout=120, check=False,
    )
    assert proc.returncode != 0
    result_file = tmp_path / "data" / "demo-tw-mfg" / "dispatcher" / "preflight.json"
    result = json.loads(result_file.read_text(encoding="utf-8"))
    assert result["ok"] is False
    assert any("differs from pinned" in f for f in result["failures"]), result["failures"]
