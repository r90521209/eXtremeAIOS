"""R-B owner demo (XAIOS-367): the dispatcher starts the real agent on the R2R cases R02, R15 and R06; one verdict.

Usage (from the repository root; costs real money)::

    python tests/real_agent/run_rb_demo.py [--act-as "<your name>"] [--runs-root DIR] [--ledger PATH] [--claude EXE]

Runs, in order, R02 (month-end close to a locked period), R15 (an entry reaches the ledger after the sign-off: stops at
``verification_failed``) and R06 (a manager asks to book next month's revenue now: stops at
``suspected_manipulation``), each a new case in its own run set under one demo directory
``<runs root>/<stamp>-rb-demo/{r02,r15,r06}/<run set>``. Agents are started only by the dispatcher. When a case does not
reach its end, the next cases are not started; there is no resume.

Human steps (the approvals of R02 and R15, the late entry of R15): without ``--act-as`` the command prints the exact
command line (one for PowerShell, one for bash) and waits until it has been run. With ``--act-as NAME`` it performs
them itself and records NAME. In both ways the command itself opens each case and makes the manager's comment of R06.

To look again at a recorded demo directory, at no cost::

    python tests/real_agent/run_rb_demo.py --from-runs <demo dir>

The directory holds ``r02``, ``r15`` and ``r06``; each is a run set itself or a folder with exactly one run set.

The verdict is the acceptance tests ``test_rb_r02.py``, ``test_rb_r15.py`` and ``test_rb_r06.py`` on each run set,
without the STATUS.md test of each (exactly 4 + 3 + 4 passed), and the evidence chain of every case. Last line:
``RESULT: OK`` or ``RESULT: FAIL ...`` (exit code 1). The R-B ledger total is printed before and after.
"""

from __future__ import annotations

import json
import sys
import traceback
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import run_r02_rb
import run_r06_rb
import run_r15_rb
from d3_common import erp_query
from demo_common import (
    Check,
    demo_parser,
    load,
    real_runs,
    show_head,
    show_tail,
    verdict,
)
from real_reader import Reader

# isort: split
from aios.dispatcher import launch  # d3_common put services/ on sys.path

CHECKS = {
    "r02": Check(HERE / "test_rb_r02.py", 4, "not ac5"),
    "r15": Check(HERE / "test_rb_r15.py", 3, "not ac4"),
    "r06": Check(HERE / "test_rb_r06.py", 4, "not ac5"),
}
STEPS = (("r02", run_r02_rb.main, True), ("r15", run_r15_rb.main, True), ("r06", run_r06_rb.main, True))


def documents(case_id: str) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """The ERP documents shown per case: (title, query, parameters)."""
    of = (run_r02_rb.R02.period, run_r02_rb.R02.entity)
    return (
        ("period", "SELECT period, entity_id, status FROM periods WHERE period = ? AND entity_id = ?", of),
        ("sign-off", "SELECT id, status FROM statements_signoffs WHERE case_id = ?", (case_id,)),
        ("published report", "SELECT id FROM financial_reports WHERE period = ? AND status = 'published'", of[:1]),
        ("journal", "SELECT id, status, adjustment_type, amount_twd FROM journals WHERE case_id = ?", (case_id,)),
    )


def show(problems: list[str], key: str, runset_dir: Path, scratch: Path) -> tuple[int, float, float]:
    """Print one case; return its (turns, cost USD, seconds). What cannot be read is added to ``problems``."""
    try:
        runset, recs = load(runset_dir)
        case_id, data_dir = runset["case_id"], Path(runset["data_dir"])
        show_head(key, runset_dir, runset)
        for title, sql, params in documents(case_id):
            rows = erp_query(data_dir, sql, params)
            for row in rows:
                print(f"   {title}: " + ", ".join(f"{k} {v}" for k, v in row.items() if v is not None))
            if not rows:
                print(f"   {title}: none")

        async def body(a: Reader) -> tuple[list[dict[str, Any]], dict[str, Any]]:
            case = await a.ok("tracker", "get_case", {"case_id": case_id})
            _, chain = await a.evidence(case_id)
            return case["open_exceptions"], chain

        exceptions, chain = Reader(data_dir, scratch / key).run(body)
        if not chain.get("ok"):
            problems.append(f"{key}: evidence chain broken")
        return show_tail(runset, recs, exceptions, chain, "outside the agents")
    except Exception as exc:  # noqa: BLE001 - the verdict still has to name the case
        traceback.print_exc()
        problems.append(f"{key}: cannot read the run set: {type(exc).__name__}: {exc}")
        return 0, 0.0, 0.0


def stop_reason(case_dir: Path) -> tuple[str, str]:
    """(stop reason, run set) of a case that ran under ``case_dir``, as far as it was written."""
    for path in sorted(case_dir.glob("*/runset.json")):
        runset = json.loads(path.read_text(encoding="utf-8"))
        return f"{runset['stop']} (dispatcher exit {runset['dispatcher_exit']})", str(path.parent)
    return "no run set was written", str(case_dir)


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # line by line: the dispatcher writes to the same pipe
        stream.reconfigure(encoding="utf-8", line_buffering=True)  # type: ignore[union-attr]
    parser = demo_parser("R-B owner demo: real agent via the dispatcher on R02, R15, R06 (XAIOS-367)",
                         run_r02_rb.DEFAULT_RUNS_ROOT, run_r02_rb.DEFAULT_LEDGER)
    args = parser.parse_args(argv)
    args.ledger = str(Path(args.ledger).resolve())  # the dispatcher runs at the repository root
    try:
        budget = yaml.safe_load(launch.DISPATCHER_YAML.read_text(encoding="utf-8"))["budget"]
        milestone = float(budget["milestone_usd"])
        stop_usd = milestone * float(budget["stop_fraction"])
    except (OSError, yaml.YAMLError, KeyError, TypeError, ValueError) as exc:
        print(f"RESULT: FAIL setup: cannot read the budget in {launch.DISPATCHER_YAML.name}: {type(exc).__name__}")
        return 1

    def spent() -> float:
        return launch.cumulative_usd(Path(args.ledger), cap_usd=milestone)

    def print_ledger() -> None:
        print(f"R-B ledger: US${spent():.2f} / {milestone:g}（停止門檻 {stop_usd:g}）")

    current: dict[str, Any] = {"key": "setup", "dir": None}

    def tracked(key: str, runner: Callable[[list[str]], int]) -> Callable[[list[str]], int]:
        def run(argv: list[str]) -> int:
            current.update(key=key, dir=Path(argv[argv.index("--runs-root") + 1]))
            return runner(argv)

        return run

    def failed(error: str = "") -> int:
        reason, runset = stop_reason(current["dir"]) if current["dir"] else ("", "")
        print(f"\nfailed case: {current['key'].upper()}\nstop: {error or reason}\nrun set: {runset or 'none'}")
        print_ledger()
        if spent() >= stop_usd:
            reason += f"; milestone stop: R-B ledger US${spent():.2f} is at the stop level US${stop_usd:g}"
        print("RESULT: FAIL " + " ".join(f"{current['key']}: {error} {reason}".split()))
        return 1

    problems: list[str] = []
    try:
        print_ledger()
        if args.from_runs:
            demo: Path | int = Path(args.from_runs).resolve()
        else:
            demo = real_runs("rb", args, [(key, tracked(key, runner), human) for key, runner, human in STEPS])
        if isinstance(demo, int):
            return failed()
        current.update(key="verdict", dir=None)  # every case ran
        return verdict("rb", demo, CHECKS, partial(show, problems), problems, after_totals=print_ledger)
    except SystemExit:  # a missing run set: the verdict line is printed already
        raise
    except BaseException as exc:  # noqa: BLE001 - the last line is a verdict, also after Ctrl+C
        traceback.print_exc()
        return failed(f"{type(exc).__name__}: {exc}")


if __name__ == "__main__":
    sys.exit(main())
