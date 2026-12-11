"""XAIOS-132 step 2: the audit section for lead_miss and the session report template."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from _lead_inbox_support import (
    REPO,
    WORKER_ID,
    claims,
    clean_env,
    comment,
    make_repo,
    run_inbox,
    ticket,
    write_fixture,
)

READY = f"[{WORKER_ID}] ready for gate G2"


def run_audit(repo: Path, env: dict, *args: str) -> dict:
    cmd = [sys.executable, "-I", "-X", "utf8", str(REPO / "scripts" / "audit.py"), "--repo", str(repo),
           "--skip", "jira", "--skip", "github", "--skip", "artifacts", "--skip", "claims", *args]
    r = subprocess.run(cmd, capture_output=True, env=env, timeout=60, check=False)
    return json.loads(r.stdout.decode("utf-8"))


def test_audit_lists_lead_miss_count_and_lateness_and_is_present_at_zero(tmp_path: Path) -> None:
    repo, fx = make_repo(tmp_path, {})
    env = clean_env(tmp_path, fx)
    empty = run_audit(repo, env)
    assert empty["checked"]["lead_miss"]["count"] == 0 and empty["findings"] == []
    t = {"XAIOS-1": ticket(comments=[comment(10, READY, 15)]), "XAIOS-2": ticket(comments=[comment(11, f"[{WORKER_ID}] 請 lead reap", 25)])}
    write_fixture(fx, t, claims())
    run_inbox(repo, env)
    out = run_audit(repo, env, "--session", "orch-20261209-3ec8")
    lm = out["checked"]["lead_miss"]
    assert lm["count"] == 2 and lm["by_session"] == {"orch-20261209-3ec8": 2}
    assert sorted(i["minutes_late"] for i in lm["items"]) == [15.0, 25.0]
    assert [f["check"] for f in out["findings"]] == ["lead-miss", "lead-miss"]
    assert run_audit(repo, env, "--session", "someone-else")["checked"]["lead_miss"]["count"] == 0


def test_session_report_template_starts_with_the_lead_miss_line() -> None:
    first = (REPO / "templates" / "session-report.md").read_text(encoding="utf-8").splitlines()[0]
    assert first.startswith("**lead_miss") and "凍結" in first
