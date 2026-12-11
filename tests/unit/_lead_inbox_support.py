"""Helpers for the lead inbox tests (XAIOS-132): fixture builders and subprocess runners. No network, no var/."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
NOW = 1_796_904_000.0   # 2026-12-10 12:00 UTC: in the past, so a marker stamped by the real clock is later than the misses
AI_M1 = "712020:m1-account"
AI_M2 = "712020:m2-account"
HUMAN = "70121:boris"
LEAD_ID = "m2/orch-20261209-3ec8"
WORKER_ID = "m1/orch-20261209-w001"

AGENTS_YAML = f"""agents:
  - id: m1
    jira_account_id: "{AI_M1}"
  - id: m2
    jira_account_id: "{AI_M2}"
"""
PROFILE_YAML = """jira:
  states:
    Done: 完成
"""


def ts(minutes_ago: float) -> str:
    t = datetime.fromtimestamp(NOW - minutes_ago * 60, tz=UTC)
    return t.strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def comment(cid, text, minutes_ago, author_id=AI_M1, author="AI team1"):
    return {"id": str(cid), "author": author, "authorId": author_id, "text": text, "created": ts(minutes_ago), "updated": ts(minutes_ago)}


def ticket(status="進行中", labels=(), comments=()):
    return {"status": status, "labels": list(labels), "comments": list(comments)}


def claims(lead=("m2", "orch-20261209-3ec8"), others=(), started=NOW - 36000):
    """`started` = when the lead session took `_lead` (epoch; None = a claim without a start time). Default: hours before NOW."""
    row = {"key": "_lead", "machine": lead[0], "session": lead[1], "sha": "aaaa", "age_min": 1.0, "stale": False} if lead else None
    if row:
        row["started"] = started          # None = the claim carries no start time: the scan falls back to its own first-scan time
    rows = [row] if lead else []
    rows += list(others)
    return {"ok": True, "claims": rows, "lead": rows[0] if lead else None}


def make_repo(tmp_path: Path, tickets=None, claim_data=None, fail_jira=False, fail_claims=False) -> tuple[Path, Path]:
    """A project dir with config + a fixture file. Returns (repo, fixture path)."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo = tmp_path / "proj"
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "agents.yaml").write_text(AGENTS_YAML, encoding="utf-8")
    (repo / "project-profile.yaml").write_text(PROFILE_YAML, encoding="utf-8")
    fx = tmp_path / "fixture.json"
    write_fixture(fx, tickets or {}, claim_data if claim_data is not None else claims(), fail_jira, fail_claims)
    return repo, fx


def write_fixture(fx: Path, tickets, claim_data, fail_jira=False, fail_claims=False) -> None:
    fx.write_text(json.dumps({"tickets": tickets, "claims": claim_data, "fail_jira": fail_jira, "fail_claims": fail_claims}, ensure_ascii=False), encoding="utf-8")


def clean_env(tmp_path: Path, fx: Path, **extra) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AIOS_", "CLAUDE_", "SDLC_", "LEAD_INBOX_"))}
    env.update({"LEAD_INBOX_TEST_RUN": "1", "LEAD_INBOX_TEST_JIRA": str(tmp_path / "proj" / "scripts" / "jira.py"), "LEAD_INBOX_FIXTURE": str(fx), "LEAD_INBOX_NOW": str(NOW), "AIOS_LEAD_FREEZE_DIR": str(tmp_path / "freeze"),
                "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home")})
    env.update({k: str(v) for k, v in extra.items()})
    return env


def run_inbox(repo: Path, env: dict, *args: str) -> tuple[int, dict]:
    r = subprocess.run([sys.executable, "-I", "-X", "utf8", str(REPO / "scripts" / "lead_inbox.py"), "--repo", str(repo), *args],
                       capture_output=True, env=env, timeout=60, check=False)
    out = r.stdout.decode("utf-8").strip()
    return r.returncode, (json.loads(out.splitlines()[-1]) if out else {})


def buffered_events(repo: Path, event="lead_miss") -> list[dict]:
    d = repo / ".tmp" / "events"
    out = []
    if d.is_dir():
        for p in sorted(d.glob("*.jsonl")):
            for ln in p.read_text(encoding="utf-8").splitlines():
                e = json.loads(ln)
                if e["event"] == event:
                    out.append(e)
    return out


def hook(repo: Path, env: dict, payload: dict, event: str | None = None) -> subprocess.CompletedProcess:
    """Run the real hook script as Claude Code does: JSON on stdin."""
    script = REPO / ".claude" / "hooks" / "lead_inbox_hook.py"
    e = dict(env, CLAUDE_PROJECT_DIR=str(repo))
    body = dict(payload)
    if event:
        body["hook_event_name"] = event
    return subprocess.run([sys.executable, "-X", "utf8", str(script)], input=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                          capture_output=True, env=e, timeout=60, check=False, cwd=str(repo))
