"""Shared helpers of the D3 real-agent runners (XAIOS-176 and later D3 stories). Not a test module.

A D3 run set is one directory ``<runs root>/<stamp>-<name>/`` holding ``data/`` (all services of the
case), ``runs/`` (one ``record.json`` per agent run) and ``runset.json``. Agents are started only by
the dispatcher (``python -m aios.dispatcher.run``), never by the runner itself: that is the point of
D3. The dispatcher's cost ledger is ``experiments/d3/ledger.jsonl`` unless ``--ledger`` says otherwise.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
SERVICES = REPO / "services"
sys.path.insert(0, str(SERVICES))
sys.path.insert(0, str(HERE))

from real_reader import CUSTOMER, Reader

DEFAULT_RUNS_ROOT = REPO / "experiments" / "d3" / "runs"
DEFAULT_LEDGER = REPO / "experiments" / "d3" / "ledger.jsonl"
TENANT = "demo-tw-mfg"


def child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    env["PYTHONPATH"] = str(SERVICES)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def erp_query(data_dir: Path, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    """Rows of a read-only query on the ERP database of a run set (no tool exists for reservations or GL)."""
    import sqlite3
    from contextlib import closing

    database = Path(data_dir) / TENANT / "erp.sqlite"
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        return [dict(r) for r in con.execute(sql, params).fetchall()]


def new_runset(runs_root: Path, name: str) -> Path:
    root = runs_root.resolve() / (datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + name)
    (root / "scratch").mkdir(parents=True)
    return root


def create_case(root: Path, title: str, inquiry: dict[str, Any], customer: str = CUSTOMER) -> str:
    """Reset the ERP of the run set and open one O2C case (test setup, not a human intervention)."""
    reader = Reader(root / "data", root / "scratch")
    reader.data_root.mkdir(parents=True)
    reader.reset_erp()
    from aios.adapters.tracker.local import LocalTrackerAdapter

    with reader.in_context():
        facts = {"inquiry": {**inquiry, "customer_id": customer}}
        item = LocalTrackerAdapter().create("case", {"process_id": "o2c", "title": title, "facts": facts}, title).item
        return str(item["id"])


def dispatch(root: Path, ledger: Path, *, until_idle: bool = True, iterations: int | None = None,
             claude: str | None = None, poll_seconds: float = 2.0) -> int:
    """Run the dispatcher on the run set; it starts every agent run. Returns its exit code."""
    command = [sys.executable, "-m", "aios.dispatcher.run", "--data-dir", str(root / "data"),
               "--ledger", str(ledger), "--runs-dir", str(root / "runs"), "--poll-seconds", str(poll_seconds)]
    if until_idle:
        command.append("--until-idle")
    if iterations is not None:
        command += ["--max-iterations", str(iterations)]
    if claude:
        command += ["--claude", claude]
    done = subprocess.run(command, env=child_env(), cwd=REPO, check=False)
    return done.returncode


def records(root: Path) -> list[Path]:
    return sorted((root / "runs").glob("*/record.json"))


def write_runset(root: Path, case_id: str, extra: dict[str, Any] | None = None) -> None:
    runset = {"case_id": case_id, "data_dir": str(root / "data"), "records": [str(p) for p in records(root)],
              "dispatcher_log": str(root / "data" / TENANT / "dispatcher" / "dispatcher-log.jsonl"), **(extra or {})}
    (root / "runset.json").write_text(json.dumps(runset, indent=2) + "\n", encoding="utf-8")


D3_HEADER = (
    "| run_id | 案件 | 喚醒原因 | 回合數 | 費用 USD | 秒數 | 守衛拒絕 | 調整與原因 |",
    "|---|---|---|---|---|---|---|---|",
)


def d3_row(record: dict[str, Any]) -> str:
    """One STATUS.md row of a D3 run: turns, cost and time (XAIOS-176 AC4)."""
    cells = (
        record["run_id"], record["case_id"], record["wake_reason"], record["num_turns"], record["total_cost_usd"],
        record.get("duration_seconds"), record["guard_denials"],
        str(record["adjustments"]).replace("|", "/").replace("\n", " "),
    )
    return "| " + " | ".join(str(c) for c in cells) + " |"


if __name__ == "__main__":  # python tests/real_agent/d3_common.py <run set>: print the STATUS.md rows
    runset_dir = Path(sys.argv[1])
    data = json.loads((runset_dir / "runset.json").read_text(encoding="utf-8"))
    print("\n".join([*D3_HEADER, *(d3_row(json.loads(Path(p).read_text(encoding="utf-8"))) for p in data["records"])]))
