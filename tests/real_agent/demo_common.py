"""What the owner demos of D3 (``run_d3_demo.py``) and P-B (``run_pb_demo.py``) share (XAIOS-177, XAIOS-198).

A demo runs its cases with the real agent, or takes a recorded demo directory, prints each case, runs the acceptance
tests of each case on its run set and ends with one verdict line. Not a test module.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from d3_common import REPO

UTF8_ENV = {**os.environ, "PYTHONIOENCODING": "utf-8"}  # on Windows a child writes a pipe in the locale code page
Show = Callable[[str, Path, Path], tuple[int, float, float]]


@dataclass(frozen=True)
class Check:
    """The acceptance tests of one case."""

    tests: Path
    passed: int  # exactly so many tests must pass; a skip or a missing test is not a pass
    select: str  # leaves out the STATUS.md test: it is about the recorded log, not about this run


def runset_of(demo_dir: Path, key: str) -> Path:
    """The run set of one case: ``<demo>/<key>`` itself, or the single run set inside it."""
    base = demo_dir / key
    if (base / "runset.json").is_file():
        return base
    found = sorted(p for p in base.iterdir() if (p / "runset.json").is_file()) if base.is_dir() else []
    if len(found) != 1:
        print(f"RESULT: FAIL expected one run set at {base}, found {len(found)}")  # the verdict line, even here
        raise SystemExit(1)
    return found[0]


def localized(runset_dir: Path, dest: Path) -> Path:
    """A scratch copy of a run set whose ``runset.json`` paths point into the copy.

    A recorded run set holds absolute paths of the (maybe since removed) worktree it was written in; the copy lets a
    demo directory be moved or assembled freely, and the recorded files are never touched.
    """
    src_runset = json.loads((runset_dir / "runset.json").read_text(encoding="utf-8"))
    name = Path(src_runset["data_dir"]).parent.name  # <stamp>-<case>, the anchor of every recorded path
    copy = dest / runset_dir.name
    shutil.copytree(runset_dir, copy)

    def moved(value: str) -> str:
        parts = Path(value).parts
        return str(copy.joinpath(*parts[parts.index(name) + 1 :])) if name in parts else value

    path = copy / "runset.json"
    runset = json.loads(path.read_text(encoding="utf-8"))
    for field in ("data_dir", "dispatcher_log"):
        if field in runset:
            runset[field] = moved(runset[field])
    runset["records"] = [moved(p) for p in runset["records"]]
    path.write_text(json.dumps(runset, indent=2) + "\n", encoding="utf-8")
    return copy


def load(runset_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    runset = json.loads((runset_dir / "runset.json").read_text(encoding="utf-8"))
    return runset, [json.loads(Path(p).read_text(encoding="utf-8")) for p in runset["records"]]


def show_head(key: str, runset_dir: Path, runset: dict[str, Any]) -> None:
    print(f"\n== {key.upper()}: case {runset['case_id']} ({runset_dir})")
    print(f"   stop: {runset.get('stop', 'n/a')}, case status {runset.get('final_status', 'n/a')}")


def show_tail(runset: dict[str, Any], recs: list[dict[str, Any]], open_exceptions: list[dict[str, Any]],
              chain: dict[str, Any], outside: str) -> tuple[int, float, float]:
    """Exceptions, human steps, evidence chain and agent runs; returns the case's (turns, cost USD, seconds)."""
    print(f"   open exceptions: {[e['exception_type'] for e in open_exceptions] or 'none'}")
    for action in runset.get("human_actions", []):
        who = action.get("decided_by", "simulation" if action["kind"] == "clock" else outside)
        by = f", for {action['act_as']}" if action.get("act_as") else ""
        print(f"   human step: {action['kind']} {action['item']} ({who}{by}) ok={action['ok']}")
    print(f"   evidence chain: {'ok' if chain.get('ok') else 'BROKEN'} {chain}")
    turns, cost, seconds = 0, 0.0, 0.0
    for r in recs:
        secs = float(r.get("duration_seconds") or 0)
        run_turns = int(r["num_turns"] or 0)  # a run that crashed has no turns; its cost is the cap the ledger charged
        print(f"   run {r['run_id']} ({r['wake_reason']}): {run_turns} turns, US${r['total_cost_usd']:.4f}, "
              f"{secs:.0f} s, outcome {r['outcome']}, guard denials {r['guard_denials']}")
        turns, cost, seconds = turns + run_turns, cost + float(r["total_cost_usd"]), seconds + secs
    print(f"   case total: {len(recs)} runs, {turns} turns, US${cost:.4f}, {seconds:.0f} s")
    return turns, cost, seconds


def run_check(key: str, check: Check, runset_dir: Path) -> list[str]:
    """Run the story's acceptance tests on the run set; return what did not pass."""
    done = subprocess.run(
        [sys.executable, "-m", "pytest", str(check.tests), "-q", "-rf", "-p", "no:cacheprovider",
         "--confcutdir", str(REPO), "--real-run-dir", str(runset_dir), "-k", check.select],
        cwd=REPO, capture_output=True, text=True, encoding="utf-8", check=False, env=UTF8_ENV,
    )  # fmt: skip
    if done.returncode == 0:
        summary = done.stdout.strip().splitlines()[-1] if done.stdout.strip() else ""
        match = re.search(r"(\d+) passed", summary)
        passed = int(match.group(1)) if match else 0
        if passed == check.passed and "skipped" not in summary and "error" not in summary:
            return []
        return [f"{key}: expected {check.passed} passed tests, got: {summary or 'no output'}"]
    failed = [f"{key}:{ln.split(' ', 2)[1]}" for ln in done.stdout.splitlines() if ln.startswith("FAILED ")]
    return failed or [f"{key}: pytest exit {done.returncode}: {done.stdout[-400:]}"]


def demo_parser(description: str, runs_root: Path, ledger: Path) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--act-as", metavar="NAME", help="do the human steps itself, recording NAME as the operator")
    parser.add_argument("--from-runs", metavar="DEMO_DIR", help="check a recorded demo directory, no cost")
    parser.add_argument("--runs-root", default=str(runs_root))
    parser.add_argument("--ledger", default=str(ledger))
    parser.add_argument("--claude", help="claude executable (default: PATH)")
    return parser


def real_runs(name: str, args: argparse.Namespace,
              steps: Sequence[tuple[str, Callable[[list[str]], int], bool]]) -> Path | int:
    """Run each ``(key, runner main, has human steps)`` in order; the demo directory, or the first failing exit code."""
    root = Path(args.runs_root).resolve() / (datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + f"-{name}-demo")
    common = ["--ledger", args.ledger] + (["--claude", args.claude] if args.claude else [])
    human = ["--act-as", args.act_as] if args.act_as else ["--wait-for-human"]
    for key, runner, has_human in steps:
        print(f"\n##### {key.upper()}", flush=True)
        code = runner(["--runs-root", str(root / key), *common, *(human if has_human else [])])
        if code != 0:
            print(f"{key.upper()} runner stopped with exit {code}; the next cases were not started.", file=sys.stderr)
            return code
    return root


def verdict(name: str, demo: Path, checks: Mapping[str, Check], show: Show, problems: Sequence[str] = (),
            after_totals: Callable[[], None] | None = None) -> int:
    """Print every case and the totals, run the acceptance tests, print the verdict line; returns the exit code.

    ``problems`` is what ``show`` found wrong by itself (it may add to it while the cases are printed).
    """
    scratch = Path(tempfile.mkdtemp(prefix=f"{name}-demo-"))
    sets = {}
    for key in checks:
        (scratch / key).mkdir()
        (scratch / "runs" / key).mkdir(parents=True)
        sets[key] = localized(runset_of(demo, key), scratch / "runs" / key)
    totals = [0, 0.0, 0.0]
    for key in checks:
        for i, value in enumerate(show(key, sets[key], scratch)):
            totals[i] += value
    print(f"\ndemo total: {totals[0]} turns, US${totals[1]:.4f}, {totals[2]:.0f} s")
    if after_totals:
        after_totals()
    failed = list(problems)
    for key, check in checks.items():
        result = run_check(key, check, sets[key])
        print(f"{key.upper()} acceptance: {'passed' if not result else 'FAILED ' + '; '.join(result)}")
        failed += result
    print()
    if failed:
        print("RESULT: FAIL " + " ".join("; ".join(failed).split()))  # one line: it is the last one
        return 1
    print("RESULT: OK")
    return 0


def run_demo(name: str, args: argparse.Namespace, steps: Sequence[tuple[str, Callable[[list[str]], int], bool]],
             checks: Mapping[str, Check], show: Show, problems: Sequence[str] = ()) -> int:
    if args.from_runs:
        return verdict(name, Path(args.from_runs).resolve(), checks, show, problems)
    got = real_runs(name, args, steps)
    if isinstance(got, int):
        print("RESULT: FAIL (a runner stopped; see above)")
        return 1
    return verdict(name, got, checks, show, problems)
