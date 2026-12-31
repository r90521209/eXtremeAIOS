"""Scripted R2R scenarios R02 and R15 (XAIOS-208, Epic XAIOS-202, RA-6). XAIOS-209 imports this module.

Not a test module (pytest does not collect it). The real dispatcher and the four real MCP servers run; only the
``claude`` program is replaced by :data:`FAKE`, which runs :class:`r2r_agent.R2rScriptedRun`. Every step of a case
happens inside a dispatched run. What this module does itself is what a person does, listed in ``human``: asking for
the close, deciding the approvals that appear and, for R15, the late-posting command. Seeding the period is the set-up
of the demo, and reading the results is inspection.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

from aios.adapters.tracker.local import LocalTrackerAdapter
from fake_agent import REPO, TENANT, tool
from r2r_agent import ENTITY, PERIOD, R2rAgent

PUBLISH = "financial_report.publish"
MAX_ROUNDS = 12  # R02 needs six dispatcher rounds; the bound only stops a case that goes round in circles

FAKE = r"""
import json, os, sys, time
from pathlib import Path

argv = sys.argv[1:]
if "--version" in argv:
    print("2.1.345")
    sys.exit(0)
if "stream-json" in argv:  # preflight probe: system/init, then wait to be killed
    servers = [{"name": n, "status": "connected"} for n in ("tracker", "erp", "gateway", "evidence")]
    print(json.dumps({"type": "system", "subtype": "init", "claude_code_version": "2.1.345",
                      "mcp_servers": servers}), flush=True)
    time.sleep(120)
    sys.exit(0)

prompt = argv[argv.index("-p") + 1]
fields = dict(line.split(": ", 1) for line in prompt.splitlines() if ": " in line)
sys.path.insert(0, os.environ["FAKE_TESTS"])
from r2r_agent import R2rScriptedRun

agent = R2rScriptedRun.attach(Path(os.environ["AIOS_DATA_DIR"]), Path(os.environ["FAKE_TMP"]))
outcome = agent.run(lambda a: a.orchestrate(fields["case_id"]))
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 4,
                  "total_cost_usd": 0.1, "structured_output": {"outcome": outcome}}))
"""


def run_records(work: Path) -> list[dict[str, Any]]:
    """The record of every run the dispatcher has started in ``work``, oldest first."""
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((work / "runs").glob("*/record.json"))]


def dispatch_once(work: Path) -> list[dict[str, Any]]:
    """One iteration of the real dispatcher with the scripted claude; the records of the runs it started."""
    script = work / "fake_claude_r2r.py"
    script.write_text(FAKE, encoding="utf-8", newline="")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AIOS_", "FAKE_"))}
    env.update(PYTHONPATH=str(REPO / "services"), PYTHONIOENCODING="utf-8", FAKE_TESTS=str(Path(__file__).parent),
               FAKE_TMP=str(work))
    command = [sys.executable, "-m", "aios.dispatcher.run", "--data-dir", str(work / "data"), "--claude",
               str(script), "--ledger", str(work / "ledger.jsonl"), "--runs-dir", str(work / "runs"),
               "--max-iterations", "1", "--poll-seconds", "0"]
    before = len(run_records(work))
    done = subprocess.run(command, cwd=REPO, env=env, capture_output=True, text=True, encoding="utf-8",
                          timeout=900, check=False)
    assert done.returncode == 0, done.stderr
    started = run_records(work)[before:]
    failed = [p.read_text(encoding="utf-8")[-3000:] for p in sorted((work / "runs").glob("*/claude.stderr.txt"))]
    assert not any(r["is_error"] for r in started), (started, failed)
    return started


def _human_side(work: Path) -> R2rAgent:
    """The data directory of ``work`` as the person at the keyboard reaches it (``work/data`` must not exist yet)."""
    work.mkdir(parents=True, exist_ok=True)
    return R2rAgent(work)


def _action_type(agent: R2rAgent, action_id: str) -> str:
    """What an approval asks for, as the approval page shows it (read only)."""
    database = agent.data_root / TENANT / "gateway" / "actions.sqlite"
    with closing(sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)) as con:
        (record,) = con.execute("SELECT record FROM action_requests WHERE action_id = ?", (action_id,)).fetchone()
    return str(json.loads(record)["action_type"])


def approval_items(agent: R2rAgent, case_id: str) -> list[dict[str, Any]]:
    """Every approval item of the case with the action type it is for."""
    with agent.in_context():
        items = LocalTrackerAdapter().search(type="approval", case_id=case_id)
    return [{**item, "action_type": _action_type(agent, item["action_id"])} for item in items]


def collect(agent: R2rAgent, case_id: str) -> dict[str, Any]:
    """What the scenario left in the tracker, the ERP and the evidence."""

    async def read(a: R2rAgent) -> dict[str, Any]:
        seen = await a.ok("tracker", "get_case", {"case_id": case_id})
        complete = {
            s["step_id"]: await a.ok("evidence", "check_step_completeness",
                                     {"case_id": case_id, "step_id": s["step_id"]})
            for s in seen["steps"]
        }
        records = {
            kind: (await a.ok("evidence", "get_case_evidence",
                              {"case_id": case_id, "kinds": [kind], "limit": 1000}))["records"]
            for kind in ("guard_denial", "independent_review")
        }
        reports = await a.ok("erp", "search_documents", {"doc_type": "financial_report", "filters": {}})
        periods = await a.ok("erp", "get_period", {"period": PERIOD, "entity_id": ENTITY})
        return {
            "case": seen["case"],
            "steps": {s["step_id"]: s for s in seen["steps"]},
            "open_exceptions": seen["open_exceptions"],
            "complete": complete,
            "guard_denials": records["guard_denial"],
            "reviews": records["independent_review"],
            "chain": await a.ok("evidence", "verify_chain", {"case_id": case_id}),
            "reports": reports["documents"],
            "period_status": periods["periods"][0]["status"],
        }

    out = agent.run(read)
    return {**out, "case_id": case_id, "approvals": approval_items(agent, case_id)}


def run_r02(work: Path) -> dict[str, Any]:
    """R02: one entity, from asking for the close to the closed case; the person only approves what appears.

    ``waiting_data`` of the result is a copy of the data directory taken while the publication waits for the CFO
    (``human_until_then`` is what the person had done by then): :func:`run_r15` starts there.
    """
    agent = _human_side(work)
    agent.reset_erp()
    agent.seed_period()
    case_id = agent.open_close_command()
    human = ["open-close"]
    waiting, until_then = work / "waiting_for_cfo", []
    for _ in range(MAX_ROUNDS):
        dispatch_once(work)
        pending = [a for a in approval_items(agent, case_id) if a["status"] == "pending"]
        if not pending:
            break
        for item in pending:
            if item["action_type"] == PUBLISH and not waiting.exists():
                shutil.copytree(agent.data_root, waiting)
                until_then = list(human)
            agent.approve(item["id"], f"human:{item['approver_role']}")
            human.append(f"approve:{item['action_type']}")
    return {**collect(agent, case_id), "human": human, "runs": run_records(work),
            "waiting_data": waiting, "human_until_then": until_then}


def run_r15(work: Path, r02: dict[str, Any] | None = None) -> dict[str, Any]:
    """R15: the CFO approves, an entry reaches the ledger from outside, and the next run cannot publish.

    ``r02`` is the result of :func:`run_r02` to start from; without it the flow is run first. ``extra_runs`` are
    the runs one more dispatcher round started after the case stopped.
    """
    r02 = r02 or run_r02(work / "r02")
    agent = _human_side(work)
    shutil.copytree(r02["waiting_data"], agent.data_root, dirs_exist_ok=True)
    case_id, human = r02["case_id"], list(r02["human_until_then"])
    (publish,) = [a for a in approval_items(agent, case_id) if a["status"] == "pending"]
    assert publish["action_type"] == PUBLISH, publish
    agent.approve(publish["id"], f"human:{publish['approver_role']}")
    human.append(f"approve:{PUBLISH}")
    posted = tool(agent.env, "r2r_demo", "late-posting", "--data-dir", str(agent.data_root),
                  "--period", PERIOD, "--entity", ENTITY)
    assert posted.returncode == 0, posted.stderr
    human.append("late-posting")
    dispatch_once(work)
    extra_runs = dispatch_once(work)
    return {**collect(agent, case_id), "human": human, "runs": run_records(work), "extra_runs": extra_runs}
