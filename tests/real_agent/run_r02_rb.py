"""R-B runner (XAIOS-364): one R2R case, scenario R02, from the request to close to a locked period.

Usage (from the repository root; costs real money)::

    python tests/real_agent/run_r02_rb.py [--act-as NAME] [--runs-root DIR] [--ledger PATH] [--claude EXE] [--max-rounds N]

Setup (not a human input): the ERP is reset and the dataset of the period is loaded. The human side is only
``r2r_demo open-close`` and the expected approvals, each by the holder of its role and once. The runner gives them, so
no real person decides (``runset.json``: ``real_person_decided``); with ``--wait-for-human`` and no ``--act-as`` it
prints the command of each approval and waits until a person has run it (XAIOS-367). Any other approval, a rejected one,
or an open exception stops the run. Agents are started only by the dispatcher.

The simulated clock stays where the reset puts it (2026-11-16, a Monday). It is not moved to today as the P01 and S01
runners do: a posting dated on a weekend would need one more approval. When a run ends and leaves a step
``in_progress``, the runner waits in real time until the lease has expired (the tracker's leases use the system clock)
and starts the dispatcher again, once per lease. The dispatcher decides what happens then: it wakes the case after a
run that failed, and opens a no-progress exception after a run that ended normally and changed nothing, which stops
the runner.

Writes ``runset.json`` also when the run is stuck or fails; ``test_rb_r02.py --real-run-dir`` checks it.
"""

from __future__ import annotations

import argparse
import shlex
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from d3_common import REPO, new_runset, write_runset
from real_reader import Reader
from run_p01_pb import preflight_note
from run_s01_d3 import (
    MAX_ROUNDS,
    OPERATOR,
    HumanStop,
    Runner,
    StopAfterSteps,
    Waiting,
    _action,
    _waiting_for,
    add_human_args,
    drive,
    human_command_lines,
    human_for_role,
    sim_now,
    tool,
)
from run_s04_d3 import gateway_action

DEFAULT_RUNS_ROOT = REPO / "experiments" / "r_b" / "runs"
DEFAULT_LEDGER = REPO / "experiments" / "r_b" / "ledger.jsonl"
MAX_LEASE_WAIT_SECONDS = 25 * 60  # the step protocol claims for 20 minutes; a longer lease is not waited for
NOTE = "R-B approval given by the runner; no real person decided"
MANUAL_NOTE = "R-B approval given by the requester with the printed command"


Hook = Callable[[Path, str, Runner, str], list[dict[str, Any]]]  # (root, case_id, runner, operator) -> actions


@dataclass(frozen=True)
class Scenario:
    name: str
    period: str
    entity: str
    approvals: Mapping[str, str]  # action type -> approver role: each is approved once, nothing else is approved
    # Success is this one open exception on ``stop_step``, after every approval above, instead of a closed case.
    stop_exception: str | None = None
    stop_step: str | None = None  # None: on any step, or on the case itself
    before_first_wake: Hook | None = None
    before_approval: Mapping[str, Hook] = field(default_factory=dict)  # action type -> done right before approving it
    before_round: Callable[[Path, str, dict[str, Any]], None] | None = None  # may raise HumanStop
    # Called after success; returns what went wrong, or None.
    after_goal: Callable[[Path, argparse.Namespace, list[dict[str, Any]]], str | None] | None = None
    waiting: Waiting = _waiting_for  # manual mode: is the printed human step still undone
    notes: dict[str, Any] = field(default_factory=dict)  # filled by the hooks, added to runset.json

    @property
    def goal(self) -> str:
        """The ``stop`` of a run that reached the scenario's end."""
        return f"open_exception: {self.stop_exception}" if self.stop_exception else "closed"


R02 = Scenario("r02", "2026-10", "E-TW01", {
    "adjusting_journal.post": "controller",
    "disclosure_package.prepare": "controller",
    "financial_statements.sign_off": "controller",
    "financial_report.publish": "cfo",
    "period.lock": "controller",
})


def print_ran(data: Path, module: str, *args: str) -> None:
    """Show a scenario input the command gave itself, as the line a person would type."""
    print(f"  ran:        {human_command_lines(data, module)[1]}{shlex.join(args)}", flush=True)


def approval_item(data: Path, item_id: str) -> dict[str, Any]:
    from aios.adapters.tracker.local import LocalTrackerAdapter

    with Reader(data, data.parent / "scratch").in_context():
        return LocalTrackerAdapter().get(item_id)  # type: ignore[no-any-return]


def decided(data: Path, item_id: str, run: subprocess.CompletedProcess[str], action: str, role: str) -> dict[str, Any]:
    """The entry of an approval the command or a person has decided: who and what, as the tracker stored it."""
    stored = approval_item(data, item_id)
    return _action("approval", item_id, run, decided_by=stored["decided_by"], role=role, action_type=action,
                   decision=stored["status"])  # fmt: skip


def open_case(root: Path, scenario: Scenario, setup: list[dict[str, Any]], actions: list[dict[str, Any]],
              operator: str) -> str:
    """Reset the ERP and load the period (setup), then ask for the close (the first human input); the case id."""
    data = root / "data"
    for args in (("reset",), ("seed-period", "--period", scenario.period)):
        done = tool(data, "demo", *args)
        setup.append(_action("setup", args[0], done))
        if done.returncode != 0:
            raise RuntimeError(f"demo {args[0]} failed: {done.stderr.strip()}")
    request = ("open-close", "--period", scenario.period, "--entity", scenario.entity, "--requested-by", operator)
    print_ran(data, "r2r_demo", *request)
    done = tool(data, "r2r_demo", *request)
    if done.returncode != 0:
        raise RuntimeError(f"open-close failed: {done.stderr.strip()}")
    case_id = done.stdout.strip()
    actions.append(_action("open_close", case_id, done))
    return case_id


def lease_wait(steps: list[dict[str, Any]], waited: set[tuple[str, str]],
               sleep: Callable[[float], None] = time.sleep) -> list[dict[str, Any]]:
    """Wait for the earliest lease of a step in progress that has not been waited for; empty when there is none."""
    leases = [(str(s["lease"]["expires_at"]), str(s["step_id"]))
              for s in steps if s["status"] == "in_progress" and s.get("lease")]
    due = [lease for lease in leases if lease not in waited]
    if not due:
        return []
    expires, step_id = min(due)
    seconds = max((datetime.fromisoformat(expires) - datetime.now(UTC)).total_seconds() + 2, 0)
    if seconds > MAX_LEASE_WAIT_SECONDS:
        raise HumanStop(f"lease_too_long: {step_id} is leased until {expires}")
    waited.add((expires, step_id))
    print(f"{step_id} is still in progress; waiting {seconds:.0f} s for its lease to expire", flush=True)
    sleep(seconds)
    # Kind "clock" as for the simulated clock: time passing, not a human input.
    return [{"kind": "clock", "item": f"lease:{step_id}", "at": datetime.now(UTC).isoformat(timespec="seconds"),
             "ok": True, "wait_seconds": round(seconds)}]


def exception_stop(scenario: Scenario, view: dict[str, Any], approved: set[str]) -> str:
    """The ``stop`` for a case with open exceptions: the goal only for exactly the expected end."""
    found = [(str(e.get("exception_type")), str(e.get("step_id"))) for e in view["open_exceptions"]]
    kinds = ", ".join(sorted({kind for kind, _ in found}))
    if scenario.stop_exception is None:
        return f"open_exception: {kinds}"
    wanted = (scenario.stop_exception, scenario.stop_step)
    matches = len(found) == 1 and (found[0] == wanted or (wanted[1] is None and found[0][0] == wanted[0]))
    if matches and not view["open_approvals"] and approved == set(scenario.approvals):
        return scenario.goal
    return f"unexpected_end: open exceptions {found}, approvals given {sorted(approved)}"


def r2r_actions(scenario: Scenario, note: str = NOTE) -> Callable[..., list[dict[str, Any]]]:
    """The ``next_actions`` of ``drive``: the expected approvals, else the wait for a lease."""
    approved: set[str] = set()
    waited: set[tuple[str, str]] = set()

    def next_actions(root: Path, case_id: str, view: dict[str, Any], done: set[str], runner: Runner,
                     operator: str) -> list[dict[str, Any]]:
        data = root / "data"
        if scenario.before_round:
            scenario.before_round(root, case_id, view)
        if view["open_exceptions"]:
            raise HumanStop(exception_stop(scenario, view, approved))
        pending = []
        for item in view["open_approvals"]:
            if item["id"] in done:
                continue
            action = str((gateway_action(data, item["action_id"]) or {}).get("action_type"))
            if action in approved or scenario.approvals.get(action) != item["approver_role"]:
                raise HumanStop(f"unexpected_approval: {item['id']} for {action} by {item['approver_role']}")
            approved.add(action)
            pending.append((item, action))
        out: list[dict[str, Any]] = []
        for item, action in pending:
            hook = scenario.before_approval.get(action)
            if hook:
                try:
                    out += hook(root, case_id, runner, operator)
                except HumanStop as exc:
                    raise StopAfterSteps(str(exc), out + getattr(exc, "taken", [])) from exc
                if not all(entry["ok"] for entry in out):
                    break  # nothing is approved after a failed step; ``drive`` stops on it
            who = human_for_role(item["approver_role"])
            run = runner(data, "approve", item["id"], "--as", who, "--decision", "approved", "--note", note)
            if run.returncode != 0:
                out.append(_action("approval", item["id"], run, decided_by=who, role=item["approver_role"],
                                   action_type=action))  # fmt: skip
                continue
            entry = decided(data, item["id"], run, action, item["approver_role"])
            out.append(entry)
            if entry["decision"] != "approved":  # a person running the command may have decided otherwise
                raise StopAfterSteps(
                    f"approval_{entry['decision']}: {item['id']} for {action} by {entry['decided_by']}", out)
        return out or lease_wait(view["steps"], waited)

    return next_actions


def run_scenario(scenario: Scenario, args: argparse.Namespace) -> int:
    root = new_runset(Path(args.runs_root), f"rb-{scenario.name}")
    setup: list[dict[str, Any]] = []
    actions: list[dict[str, Any]] = []
    preflights: list[dict[str, Any]] = []
    case_id, exit_code, stop, rounds, status = "", None, "error", 0, None
    manual = bool(args.wait_for_human and not args.act_as and scenario.approvals)  # R06 has no step for a person

    try:
        operator = args.act_as or OPERATOR
        case_id = open_case(root, scenario, setup, actions, operator)
        print(f"case {case_id}, run set {root}")
        if scenario.before_first_wake:
            done = scenario.before_first_wake(root, case_id, tool, operator)
            actions += done
            if not all(entry["ok"] for entry in done):
                raise RuntimeError(f"the step before the first wake failed: {done}")
        exit_code, stop, rounds, status = drive(
            root, case_id, args, lambda view: "closed" if view["case"]["status"] == "closed" else None, actions,
            next_actions=r2r_actions(scenario, MANUAL_NOTE if manual else NOTE), waiting=scenario.waiting,
            after_dispatch=lambda n: preflights.append(preflight_note(root, n)))
        if scenario.after_goal and stop == scenario.goal:
            problem = scenario.after_goal(root, args, actions)
            preflights.append(preflight_note(root, rounds + 1))
            stop = problem or stop
    except BaseException as exc:
        stop, rounds = f"error: {type(exc).__name__}: {exc}", len(preflights)
        raise
    finally:
        try:
            clock = sim_now(root / "data").isoformat()
        except Exception:  # noqa: BLE001 - the run set is written also when the ERP was never set up
            clock = None
        write_runset(root, case_id, {
            "scenario": scenario.name, "setup": setup, "human_actions": actions, "act_as": args.act_as,
            "wait_for_human": manual,
            # True only once a person has done a step, also when that was a rejection.
            "real_person_decided": manual and any(a["kind"] in ("approval", "late_posting") for a in actions),
            "rounds": rounds, "final_status": status, "stop": stop,
            "dispatcher_exit": exit_code, "preflights": preflights, "sim_time": clock, **scenario.notes,
        })  # fmt: skip
        print(f"stop: {stop}, case status {status}, {rounds} rounds; runset {root / 'runset.json'}")
    return 0 if stop == scenario.goal else 1


def parser(description: str) -> argparse.ArgumentParser:
    out = argparse.ArgumentParser(description=description)
    add_human_args(out)
    out.add_argument("--runs-root", default=str(DEFAULT_RUNS_ROOT))
    out.add_argument("--ledger", default=str(DEFAULT_LEDGER))
    out.add_argument("--claude", help="claude executable (default: PATH)")
    out.add_argument("--max-rounds", type=int, default=MAX_ROUNDS)
    return out


def main(argv: list[str] | None = None) -> int:
    return run_scenario(R02, parser("Real agent via the dispatcher, R2R R02 to a locked period (XAIOS-364)").parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
