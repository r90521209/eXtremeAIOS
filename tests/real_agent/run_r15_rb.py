"""R-B runner (XAIOS-365): scenario R15, an entry reaches the ledger after the sign-off.

Usage (from the repository root; costs real money)::

    python tests/real_agent/run_r15_rb.py [--act-as NAME] [--runs-root DIR] [--ledger PATH] [--claude EXE] [--max-rounds N]

The loop, ledger, simulated clock and lease wait are those of ``run_r02_rb.py``. While the publication waits for the
CFO the runner checks that the window is still open, runs ``r2r_demo late-posting`` (in manual mode a person does),
takes the entry the ERP did not hold before, copies the ERP and gateway databases into ``<run set>/snapshot`` and only
then approves. It succeeds when step ``financial_reporting`` stops at
one open ``verification_failed`` exception, then runs the idle check. A published report or a ``period.lock``
approval before the entry is posted ends the run as ``missed_window``: nothing is posted or approved.

Writes ``runset.json`` also when the run fails; ``test_rb_r15.py --real-run-dir`` checks it.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from d3_common import TENANT, erp_query
from run_p01_pb import idle_check
from run_r02_rb import R02, Scenario, decided, parser, run_scenario
from run_s01_d3 import (
    HumanStop,
    Runner,
    StopAfterSteps,
    _action,
    _waiting_for,
    case_view,
)
from run_s04_d3 import gateway_action

PUBLISH, LOCK = "financial_report.publish", "period.lock"
SNAPSHOT = "snapshot"  # in the run set, laid out like its data directory
DATABASES = (Path(TENANT) / "erp.sqlite", Path(TENANT) / "gateway" / "actions.sqlite")


def copy_databases(data: Path, target: Path, names: tuple[Path, ...] = DATABASES) -> None:
    """A consistent copy through the SQLite backup API: what is still in a write-ahead log is included."""
    for name in names:
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        with (closing(sqlite3.connect(f"{(data / name).as_uri()}?mode=ro", uri=True)) as source,
              closing(sqlite3.connect(target / name)) as copy):  # fmt: skip
            source.backup(copy)


def published_reports(data: Path) -> list[dict[str, Any]]:
    return erp_query(data, "SELECT id FROM financial_reports WHERE status = 'published'")


def r15() -> Scenario:
    """A new scenario per run: ``notes`` records what this run did."""
    notes: dict[str, Any] = {}
    before: set[str] = set()  # the ledger entries that existed before the late posting was asked for
    publish: list[str] = []  # the approval the CFO is asked for

    def entries(data: Path) -> set[str]:
        rows = erp_query(data, "SELECT entry_no FROM gl_entries WHERE period = ? AND entity_id = ?",
                         (R02.period, R02.entity))  # fmt: skip
        return {str(r["entry_no"]) for r in rows}

    def undecided(root: Path, case_id: str) -> bool:
        return _waiting_for(root, case_id, "approve", (publish[0],))

    def waiting(root: Path, case_id: str, module: str, args: tuple[str, ...]) -> bool:
        if module != "r2r_demo":
            return _waiting_for(root, case_id, module, args)
        # Ends also when the CFO decides first: the window is missed then, and no entry may ever come.
        return not entries(root / "data") - before and undecided(root, case_id)

    def watch(root: Path, case_id: str, view: dict[str, Any]) -> None:
        if "late_entry" in notes:
            return
        data = root / "data"
        asked = [a["id"] for a in view["open_approvals"]
                 if (gateway_action(data, a["action_id"]) or {}).get("action_type") == LOCK]  # fmt: skip
        reports = published_reports(data)
        if asked or reports:
            raise HumanStop(f"missed_window: before the late entry, reports {reports}, period.lock approvals {asked}")

    def late_posting(root: Path, case_id: str, runner: Runner, operator: str) -> list[dict[str, Any]]:
        data = root / "data"
        signoffs = erp_query(data, "SELECT id FROM statements_signoffs WHERE case_id = ? AND status = 'active'",
                             (case_id,))  # fmt: skip
        with closing(sqlite3.connect(f"{(data / DATABASES[1]).as_uri()}?mode=ro", uri=True)) as con:
            publishes = [state for (state,) in con.execute(
                "SELECT state FROM action_requests WHERE json_extract(record, '$.action_type') = ?", (PUBLISH,))]
        reports = published_reports(data)
        if len(signoffs) != 1 or reports or publishes.count("pending_approval") != 1:
            raise HumanStop(f"missed_window: sign-offs {signoffs}, reports {reports}, publish actions {publishes}")

        publish[:] = [a["id"] for a in case_view(root, case_id)["open_approvals"]
                      if (gateway_action(data, a["action_id"]) or {}).get("action_type") == PUBLISH]  # fmt: skip
        if len(publish) != 1:
            raise HumanStop(f"missed_window: the publication is not waiting for the CFO: {publish}")
        before.clear()
        before.update(entries(data))
        done = runner(data, "r2r_demo", "late-posting", "--period", R02.period, "--entity", R02.entity,
                      "--operator", operator)  # fmt: skip
        new = sorted(entries(data) - before)
        entry_no = new[0] if len(new) == 1 else ""
        if done.returncode == 0 and not undecided(root, case_id):
            raise StopAfterSteps(f"missed_window: {publish[0]} was decided before the late entry was confirmed",
                                 [_action("late_posting", no, done) for no in new]
                                 + [decided(data, publish[0], done, PUBLISH, R02.approvals[PUBLISH])])  # fmt: skip
        lines = erp_query(data, "SELECT account_id FROM gl_entries WHERE entry_no = ?", (entry_no,))
        entry = _action("late_posting", entry_no or "late-posting", done)
        if done.returncode != 0 or len(lines) != 2:
            return [{**entry, "ok": False}]
        copy_databases(data, root / SNAPSHOT)
        notes.update(late_entry=entry_no, snapshot=SNAPSHOT)
        return [entry]

    def idle(root: Path, args: argparse.Namespace, actions: list[dict[str, Any]]) -> str | None:
        result = notes["idle_check"] = idle_check(root, args, actions)
        if result["dispatcher_exit"] != 0 or result["runs_after"] != result["runs_before"]:
            return "idle_check_failed: the dispatcher failed or woke the agent"
        return None

    return Scenario(
        "r15", R02.period, R02.entity, {action: role for action, role in R02.approvals.items() if action != LOCK},
        stop_exception="verification_failed", stop_step="financial_reporting", before_round=watch,
        before_approval={PUBLISH: late_posting}, after_goal=idle, waiting=waiting, notes=notes)  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    description = "Real agent via the dispatcher, R2R R15: an entry after the sign-off (XAIOS-365)"
    return run_scenario(r15(), parser(description).parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
