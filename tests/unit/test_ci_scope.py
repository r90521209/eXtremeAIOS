"""Tests for scripts/ci_scope.py and the job wiring in .github/workflows/ci.yml (D32).

A wrong "heavy=false" silently skips the test run, so the classifier is tested both ways:
every kind of file that must trigger the checks, and the few kinds that may skip them.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ci_scope.py"
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"


def run_scope(paths: list[str]) -> str:
    r = subprocess.run(
        [sys.executable, str(SCRIPT)], input="\n".join(paths), capture_output=True, text=True, check=True
    )
    return r.stdout.strip()


@pytest.mark.parametrize(
    "paths",
    [
        ["metrics/events/XAIOS-46.m1.jsonl", "metrics/events/_session-m1.jsonl"],
        ["docs/decisions.md"],
        ["docs/specs/gateway.md", "docs/04-control-tower.md"],
        ["backlog/STATUS.md", "backlog/BACKLOG.md"],
        ["README.md", "docs/02-o2c-process.md"],
    ],
)
def test_safe_only_changes_skip_the_heavy_checks(paths):
    assert run_scope(paths) == "heavy=false"


@pytest.mark.parametrize(
    "paths",
    [
        [],
        [""],
        ["services/aios/common/errors.py"],
        ["tests/unit/test_errors.py"],
        ["config/gates.yaml"],
        ["contracts/gateway.tools.yaml"],
        ["assurance/scenarios/o2c.yaml"],
        [".claude/settings.json"],
        [".claude/agents/o2c-sales.md"],
        [".github/workflows/ci.yml"],
        [".mcp.json"],
        ["scripts/validate_config.py"],
        ["requirements.txt"],
        ["pyproject.toml"],
        ["project-profile.yaml"],
        ["experiments/m1/a.md"],
        ["metrics/events/notes.md"],             # not a .jsonl event file
        ["metrics/events/sub/x.jsonl"],          # nested path is not a housekeeping file
        ["metrics/other.jsonl"],
        ["READMEx.md"],
        ["docsx/a.md"],
        ["docs/ok.md", "services/aios/x.py"],    # one heavy file makes the whole change heavy
        ["docs/../config/gates.yaml"],           # path tricks
        ["/docs/a.md"],
        ["docs\a.md"],
    ],
)
def test_anything_else_runs_the_heavy_checks(paths):
    assert run_scope(paths) == "heavy=true"


def test_workflow_wiring_keeps_the_checks_and_skips_windows_on_push():
    wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    jobs = wf["jobs"]
    assert {"changes", "quality", "quality-windows"} <= set(jobs)
    for name in ("quality", "quality-windows"):
        assert jobs[name]["needs"] in ("changes", ["changes"])
        assert "needs.changes.outputs.heavy == 'true'" in jobs[name]["if"]
    assert "pull_request" in jobs["quality-windows"]["if"]
    assert "pull_request" not in jobs["quality"]["if"]       # Linux also runs on push to main
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "scripts/ci_scope.py" in text
