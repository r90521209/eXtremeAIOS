"""XAIOS-170: the real-run launcher, driven by a fake ``claude`` (no model call).

The fake mimics what Claude Code does with ``.mcp.json``: the evidence server gets the
parent environment plus the ``env`` block of its entry. The fake builds that environment from
the real ``.mcp.json`` entry and writes one guard_denial spool line where the server's context
says the data directory is.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
LEDGER_FIELDS = {"time", "run_id", "case_id", "total_cost_usd", "cumulative_usd"}

FAKE = r"""
import json, os, re, subprocess, sys
from pathlib import Path

if "--version" in sys.argv[1:]:
    print("9.9.9-fake")
    sys.exit(0)
Path(os.environ["FAKE_MARK"]).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
repo = Path(os.environ["FAKE_REPO"])
entry = json.loads((repo / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"]["evidence"]
server_env = dict(os.environ)
for key, value in entry["env"].items():
    m = re.fullmatch(r"\$\{(\w+)(?::-(.*))?\}", value)
    server_env[key] = os.environ.get(m.group(1), m.group(2)) if m else value
code = (
    "import json, os\n"
    "from aios.common.context import load_context\n"
    "c = load_context(dict(os.environ))\n"
    "p = c.data_dir / 'spool' / (c.run_id + '.jsonl'); p.parent.mkdir(parents=True, exist_ok=True)\n"
    "rec = {'ts': '2026-12-13T00:00:00Z', 'tenant_id': c.tenant, 'case_id': c.case_id,\n"
    "       'run_id': c.run_id, 'actor': {'type': 'agent', 'id': 'x', 'session_id': None},\n"
    "       'kind': 'guard_denial', 'summary': 'denied', 'data': {}}\n"
    "p.write_text(json.dumps(rec) + '\\n', encoding='utf-8')\n"
)
server_env["PYTHONPATH"] = str(repo / "services")
subprocess.run([sys.executable, "-c", code], env=server_env, check=True)
print(json.dumps({
    "type": "result", "subtype": "success", "is_error": False, "num_turns": 7,
    "total_cost_usd": 1.25, "structured_output": {"outcome": "waiting"},
}))
"""


def _install_fake(bin_dir: Path) -> Path:
    bin_dir.mkdir()
    script = bin_dir / "fake_claude.py"
    script.write_text(FAKE, encoding="utf-8", newline="")
    return script


def _launch(tmp_path: Path, ledger: Path) -> subprocess.CompletedProcess[str]:
    launcher = _install_fake(tmp_path / "bin")
    env = dict(os.environ)
    env.update(
        PYTHONPATH=str(REPO / "services"),
        AIOS_CLAUDE_BIN=str(launcher),
        FAKE_MARK=str(tmp_path / "invoked.json"),
        FAKE_REPO=str(REPO),
    )
    env.pop("AIOS_DATA_DIR", None)
    return subprocess.run(
        [
            sys.executable, "-m", "aios.dispatcher.launch", "CASE-1",
            "--data-dir", str(tmp_path / "data"),
            "--ledger", str(ledger),
            "--runs-dir", str(tmp_path / "runs"),
        ],
        cwd=REPO, env=env, capture_output=True, text=True, encoding="utf-8",
        timeout=120, check=False,
    )  # fmt: skip


def _var_files() -> set[str]:
    var = REPO / "var"
    return {str(p) for p in var.rglob("*")} if var.exists() else set()


def _ledger_line(cost: float) -> str:
    line = {"time": "t", "run_id": "old", "case_id": "c", "total_cost_usd": cost,
            "cumulative_usd": cost}  # fmt: skip
    return json.dumps(line) + "\n"


def test_launch_records_run_and_ledger(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(_ledger_line(2.0), encoding="utf-8")
    var_before = _var_files()
    proc = _launch(tmp_path, ledger)
    assert proc.returncode == 0, proc.stderr
    records = list((tmp_path / "runs").glob("*/record.json"))
    assert len(records) == 1
    record = json.loads(records[0].read_text(encoding="utf-8"))
    assert record["case_id"] == "CASE-1"
    assert record["run_id"].startswith("d1-")
    assert record["wake_reason"] == "new_case"
    assert record["claude_code_version"] == "9.9.9-fake"
    assert record["model"] == "sonnet"
    assert (record["num_turns"], record["total_cost_usd"]) == (7, 1.25)
    assert (record["is_error"], record["subtype"], record["outcome"]) == (False, "success", "waiting")
    assert record["guard_denials"] == 1  # spool written under AIOS_DATA_DIR by the server env
    assert record["adjustments"] == "無"
    lines = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2 and set(lines[1]) == LEDGER_FIELDS
    assert lines[1]["run_id"] == record["run_id"]
    assert lines[1]["total_cost_usd"] == 1.25 and lines[1]["cumulative_usd"] == 3.25
    assert list((tmp_path / "data").rglob("*.ingested")), "spool must be ingested into the data dir"
    assert _var_files() == var_before
    args = json.loads((tmp_path / "invoked.json").read_text(encoding="utf-8"))
    assert args[args.index("--max-budget-usd") + 1] == "3"  # D50: per-run cap 5 -> 3 (owner, 2026-12-13)
    assert args[args.index("--agent") + 1] == "o2c-orchestrator"
    expected = yaml.safe_load((REPO / "config/runtime/dispatcher.yaml").read_text("utf-8"))
    expected = expected["launch"]["args"]
    assert len(args) == len(expected)
    for got, want in zip(args, expected, strict=True):
        if "{" not in str(want):
            assert got == str(want)


def test_launch_refused_at_budget_threshold(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(_ledger_line(40.0), encoding="utf-8")
    proc = _launch(tmp_path, ledger)
    assert proc.returncode == 3
    assert "HUMAN-INPUT" in proc.stderr
    assert not (tmp_path / "invoked.json").exists()
    assert not (tmp_path / "runs").exists()
    assert len(ledger.read_text(encoding="utf-8").splitlines()) == 1
