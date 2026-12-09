"""Tests for scripts/ci_push_skip.py (rule N1, D40) and its wiring in .github/workflows/ci.yml.

Every decision test injects the data through a fake `fetch`; nothing touches the network.
A wrong heavy=false silently skips the test run, so each condition a-e is broken on its own.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ci_push_skip.py"
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"

_spec = importlib.util.spec_from_file_location("ci_push_skip", SCRIPT)
mod = importlib.util.module_from_spec(_spec)
sys.modules["ci_push_skip"] = mod
_spec.loader.exec_module(mod)

R = "o/r"
S = "a" * 40
H = "b" * 40
BEFORE = "c" * 40
TREE = "d" * 40

PR_KEY = f"repos/{R}/commits/{S}/pulls?per_page=100"
CHK_KEY = f"repos/{R}/commits/{H}/check-runs?per_page=100"
CMP_KEY = f"repos/{R}/compare/{BEFORE}...{H}"
TREE_S = f"repos/{R}/git/commits/{S}"
TREE_H = f"repos/{R}/git/commits/{H}"


def run(name, conclusion="success", status="completed", app="github-actions"):
    return {"name": name, "status": status, "conclusion": conclusion, "app": {"slug": app}}


def checks(*runs):
    return {"total_count": len(runs), "check_runs": list(runs)}


def pr(**kw):
    p = {"number": 7, "merged_at": "2026-12-09T00:00:00Z", "merge_commit_sha": S,
         "base": {"ref": "main"}, "head": {"sha": H}}
    p.update(kw)
    return p


def good_data(**edits):
    d = {
        PR_KEY: [pr()],
        TREE_S: {"tree": {"sha": TREE}},
        TREE_H: {"tree": {"sha": TREE}},
        CMP_KEY: {"status": "ahead"},
        CHK_KEY: checks(run("changes"), run("quality"), run("quality-windows")),
    }
    d.update(edits)
    return d


def decide(data, sha=S, before=BEFORE):
    def fetch(path):
        v = data[path]
        if isinstance(v, Exception):
            raise v
        return v

    return mod.decide(R, sha, before, fetch)


def test_all_conditions_hold_skips():
    heavy, log = decide(good_data())
    assert heavy is False
    assert any("all of a-e hold" in line for line in log)


CASES = {
    "trees differ": good_data(**{TREE_H: {"tree": {"sha": "e" * 40}}}),
    "before not ancestor (diverged)": good_data(**{CMP_KEY: {"status": "diverged"}}),
    "before not ancestor (behind)": good_data(**{CMP_KEY: {"status": "behind"}}),
    "no PR (direct push)": good_data(**{PR_KEY: []}),
    "two PRs": good_data(**{PR_KEY: [pr(), pr(number=8)]}),
    "PR not merged": good_data(**{PR_KEY: [pr(merged_at=None)]}),
    "PR merge commit is another sha": good_data(**{PR_KEY: [pr(merge_commit_sha="f" * 40)]}),
    "PR base not main": good_data(**{PR_KEY: [pr(base={"ref": "x"})]}),
    "quality failure": good_data(**{CHK_KEY: checks(run("quality", "failure"), run("quality-windows"))}),
    "quality cancelled": good_data(**{CHK_KEY: checks(run("quality", "cancelled"), run("quality-windows"))}),
    "quality not completed": good_data(
        **{CHK_KEY: checks(run("quality", None, "in_progress"), run("quality-windows"))}
    ),
    "quality missing": good_data(**{CHK_KEY: checks(run("quality-windows"))}),
    "windows skipped": good_data(**{CHK_KEY: checks(run("quality"), run("quality-windows", "skipped"))}),
    "windows missing": good_data(**{CHK_KEY: checks(run("quality"))}),
    "windows failure": good_data(**{CHK_KEY: checks(run("quality"), run("quality-windows", "failure"))}),
    "D32 whitelist skip on H (quality skipped)": good_data(
        **{CHK_KEY: checks(run("quality", "skipped"), run("quality-windows", "skipped"))}
    ),
    "success from a foreign app": good_data(
        **{CHK_KEY: checks(run("quality", app="evil"), run("quality-windows"))}
    ),
    "a rerun of quality failed": good_data(
        **{CHK_KEY: checks(run("quality"), run("quality", "failure"), run("quality-windows"))}
    ),
    "check list truncated": good_data(**{CHK_KEY: {"total_count": 150, "check_runs": [run("quality")] * 100}}),
}


@pytest.mark.parametrize("name", list(CASES))
def test_any_condition_failing_runs_everything(name):
    heavy, log = decide(CASES[name])
    assert heavy is True, log


@pytest.mark.parametrize("key", [PR_KEY, TREE_S, TREE_H, CMP_KEY, CHK_KEY])
@pytest.mark.parametrize("failure", [RuntimeError("api"), TimeoutError("slow"), {}, None, "junk"])
def test_fetch_failure_is_fail_closed(key, failure):
    heavy, log = decide(good_data(**{key: failure}))
    assert heavy is True, log


@pytest.mark.parametrize("sha,before", [("", BEFORE), (S, ""), (S, "0" * 40), ("xyz", BEFORE), (S, "short")])
def test_bad_event_values_are_heavy(sha, before):
    assert decide(good_data(), sha=sha, before=before)[0] is True


def test_cli_prints_only_heavy_line_and_exits_zero_without_network(tmp_path):
    # gh is not on PATH here, so every fetch fails: the CLI must say heavy=true and exit 0.
    env = {"PATH": str(tmp_path), "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "REPO": R, "HEAD_SHA": S, "BEFORE_SHA": BEFORE}
    r = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert r.returncode == 0
    assert r.stdout.strip() == "heavy=true"
    assert "N1 e:" in r.stderr


def test_cli_with_empty_env_is_heavy():
    r = subprocess.run([sys.executable, "-I", str(SCRIPT)], env={}, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False)
    assert r.returncode == 0 and r.stdout.strip() == "heavy=true"


# ---- workflow wiring -------------------------------------------------------------------

QUALITY_SHA256 = "4e09d63f1bd244d34f493ac44c57184bc1d6126be78242024489f3b2df0a4b97"
WINDOWS_SHA256 = "30742bbae40c8d1757757cf6532b52b6312e70363f7b2006d05b78fa44091842"


def jobs():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def digest(job):
    return hashlib.sha256(json.dumps(job, sort_keys=True).encode()).hexdigest()


def test_quality_jobs_are_unchanged():
    # Changing quality or quality-windows needs the requester's agreement (XAIOS-103 H1): if you
    # change them on purpose, update the digests in the same PR and say so in the gate report.
    j = jobs()
    assert digest(j["quality"]) == QUALITY_SHA256
    assert digest(j["quality-windows"]) == WINDOWS_SHA256


def test_windows_coverage_not_reduced():
    j = jobs()
    win = j["quality-windows"]
    assert win["if"] == "needs.changes.outputs.heavy == 'true' && github.event_name == 'pull_request'"
    assert win["runs-on"] == "windows-latest"
    assert [s["name"] for s in win["steps"] if "name" in s] == [
        "Ensure python3", "Check python3", "Install dependencies", "Validate configuration",
        "SDLC integration tests", "Lint", "Unit tests with coverage gate",
        "Contract tests (MCP servers as subprocesses)",
    ]
    assert j["quality"]["if"] == "needs.changes.outputs.heavy == 'true'"


def test_changes_job_wires_n1_for_push_only_via_env():
    step = next(s for s in jobs()["changes"]["steps"] if s.get("id") == "scope")
    run_text = step["run"]
    assert "scripts/ci_push_skip.py" in run_text
    assert '"$EVENT_NAME" = "push"' in run_text
    for name in ("REPO", "HEAD_SHA", "BEFORE_SHA", "EVENT_NAME", "GH_TOKEN"):
        assert name in step["env"]
    assert "${{" not in run_text                       # event values only through env
    assert jobs()["changes"]["permissions"].get("checks") == "read"
    # anything but an explicit heavy=false stays heavy
    assert "n1=heavy=true" in run_text and "heavy=false) heavy=false" in run_text


def test_no_new_third_party_actions():
    uses = {s["uses"] for j in jobs().values() for s in j["steps"] if "uses" in s}
    assert uses == {"actions/checkout@v4", "actions/setup-python@v5"}
