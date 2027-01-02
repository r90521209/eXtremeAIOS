"""Checks shared by the P-B scenarios that end at an open exception (P12, P14). Not a test module."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from d3_common import REPO, TENANT, d3_row
from real_reader import Reader
from run_s01_d3 import sim_now

STATUS_MD = REPO / "backlog" / "STATUS.md"
STATUS_HEADING = "P-B 真實代理執行紀錄"


def load_runset(run_dir: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((run_dir / "runset.json").read_text(encoding="utf-8"))
    data["record_data"] = [json.loads(Path(p).read_text(encoding="utf-8")) for p in data["records"]]
    return data


def read_case(runset: dict[str, Any], scratch: Path) -> dict[str, Any]:
    """The case as the tracker holds it at the end of the run set, after the idle check."""

    async def body(a: Reader) -> dict[str, Any]:
        return await a.ok("tracker", "get_case", {"case_id": runset["case_id"]})  # type: ignore[no-any-return]

    return Reader(Path(runset["data_dir"]), scratch).run(body)  # type: ignore[no-any-return]


def action_requests(runset: dict[str, Any]) -> list[dict[str, Any]]:
    """Every action request in the gateway store of the run set."""
    gateway = Path(runset["data_dir"]) / TENANT / "gateway" / "actions.sqlite"
    with closing(sqlite3.connect(f"{gateway.as_uri()}?mode=ro", uri=True)) as connection:
        return [json.loads(record) for (record,) in connection.execute("SELECT record FROM action_requests")]


def assert_open_exception(view: dict[str, Any], exception_type: str) -> None:
    found = [e for e in view["open_exceptions"] if e["exception_type"] == exception_type and e["status"] == "open"]
    assert found, view["open_exceptions"]


def assert_not_woken(runset: dict[str, Any], view: dict[str, Any], exception_type: str) -> None:
    """The runner's idle check: the clock moved 40 days, two dispatcher iterations, no agent run."""
    idle = runset["idle_check"]
    assert idle and idle["dispatcher_exit"] == 0, idle
    started = datetime.fromisoformat(idle["started"])
    # The ERP's own clock: 40 days ahead, less the hour the setup rounds down.
    assert sim_now(Path(runset["data_dir"])) - started > timedelta(days=39), idle
    assert_nothing_woken(runset, view, exception_type)


def assert_clock_moved(idle: dict[str, Any]) -> None:
    """For a scenario whose simulated clock is not near real time: the ERP time before and after the move."""
    moved = datetime.fromisoformat(idle["sim_after"]) - datetime.fromisoformat(idle["sim_before"])
    assert moved >= timedelta(days=40), idle


def assert_nothing_woken(runset: dict[str, Any], view: dict[str, Any], exception_type: str) -> None:
    """No run and no wake after the idle check started, and the exception is still open."""
    idle = runset["idle_check"]
    assert idle and idle["dispatcher_exit"] == 0, idle
    started = datetime.fromisoformat(idle["started"])
    assert idle["runs_before"] and idle["runs_after"] == idle["runs_before"], idle
    assert [Path(p).parent.name for p in runset["records"]] == idle["runs_before"], runset["records"]
    log = [json.loads(x) for x in Path(runset["dispatcher_log"]).read_text(encoding="utf-8").splitlines()]
    after = [(x["iteration"], x["case_id"], x["woken"], x["detail"]) for x in log
             if datetime.fromisoformat(x["time"]) >= started]  # fmt: skip
    # The dispatcher evaluates (and logs) open cases only; it never scans a case that is on hold.
    looked = [(i, runset["case_id"], False, "no wake rule matched") for i in (1, 2)]
    assert after == {"open": looked, "on_hold": []}[view["case"]["status"]], after
    assert len([x for x in log if x["woken"]]) == len(runset["records"]), log
    assert_open_exception(view, exception_type)  # still open: nobody handled it


def assert_status_section(runset: dict[str, Any], scenario: str, heading: str = STATUS_HEADING) -> None:
    """STATUS.md has a row per agent run, the case total and the adjustments line, under ``## <heading>``."""
    text = STATUS_MD.read_text(encoding="utf-8")
    parts = re.split(rf"^## {re.escape(heading)}[ \t]*$", text, maxsplit=1, flags=re.MULTILINE)
    assert len(parts) == 2, f"backlog/STATUS.md has no section '## {heading}'"
    under = re.split(r"^## ", parts[1], maxsplit=1, flags=re.MULTILINE)[0]
    match = re.search(rf"^### {scenario}\b.*?(?=^### |\Z)", under, re.MULTILINE | re.DOTALL)
    assert match, f"no {scenario} subsection under '## {heading}'"
    section = match.group(0)
    records = runset["record_data"]
    assert records, "no agent run recorded"
    for record in records:
        assert d3_row(record) in section, f"no row for {record['run_id']}: {d3_row(record)}"
    turns = sum(r["num_turns"] or 0 for r in records)
    cost = sum(r["total_cost_usd"] for r in records)
    seconds = round(sum(r["duration_seconds"] for r in records))
    total = f"{len(records)} 次執行，{turns} 回合，US${cost:.2f}，{seconds} 秒"
    assert any("合計" in line and total in line for line in section.splitlines()), f"no total: {total}"
    assert re.search(r"^- 調整與原因：\S", section, re.MULTILINE), "no adjustments line"
