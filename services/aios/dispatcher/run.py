"""The dispatcher main loop (milestone D3, XAIOS-173): wake an orchestrator run when something changed.

``python -m aios.dispatcher.run --data-dir <dir> [--until-idle] [--ledger P] [--runs-dir D] [--claude EXE]
[--max-iterations N] [--poll-seconds S] [--cap-usd X] [--stop-with-parent]``. Spec: docs/specs/dispatcher.md
sections 1-3 and 8, decisions D50 and D77.

``--stop-with-parent`` (off by default) ends the dispatcher, with the claude it started, when its stdin reaches end
of file, which happens when the process that holds the other end of the pipe dies, however it dies.

``--cap-usd`` only lowers the milestone and stop thresholds of the ``budget`` section. A case whose facts say
``handler = "script"`` or that is listed in ``dispatcher/parked.json`` is never woken (an unreadable list wakes
nothing). A ``dispatcher/running.json`` left by a killed process is charged to the ledger at start.

No process logic and no model call live here. Each iteration reads the cases from the tracker and the events from
the ERP, evaluates ``wake_rules`` of ``config/runtime/dispatcher.yaml`` in order for every open case and starts
ONE run at a time through :func:`aios.dispatcher.launch.launch_run`. The first iteration is the full scan.

Controls: preflight first (a failure exits 1 and starts no agent); one lock file per case; every ERP event wakes at
most one run (consumed ids are saved before the run); while a step has a pending approval, each decision on
its other approvals wakes at most one run that ends normally (consumed ids are saved after it); a run that leaves
the step with nothing to wait for opens an exception; spend limits of the ``budget`` section (per run, per case, milestone); exceptions are opened through
the tracker rules layer as ``service:dispatcher``.

Waits without an answer (D85): when no wake rule matches, a step that has been ``waiting`` longer than its
``waits_for.timeout_days`` (ERP time since the dispatcher first saw this wait) gets a ``wait_timeout`` exception and is
blocked. No run is started. The same check must hold in two passes with a pause between them, so an answer that is
given right after the simulated clock jumped is read first.

Resumed cases (D89): ``held_cases`` remembers the cases seen ``on_hold``. When such a case is ``open`` again, has
no open exception and no other wake rule matches, the last rule ``case_resumed`` wakes it. A run that ended normally
removes the case from the list, whatever woke it, unless it is on hold again.

State under ``<data-dir>/<tenant>/``: ``dispatcher/state.json`` (consumed events and approvals, blocked cases,
error counts, waits seen, held cases),
``dispatcher/dispatcher-log.jsonl`` (one line per decision) and ``locks/<case_id>.lock``.
Exit codes: 0 done, 1 preflight failed, 3 milestone budget stop (the lead opens a HUMAN-INPUT ticket).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from aios.common.errors import ToolError
from aios.common.filelock import FileLock
from aios.dispatcher import launch, preflight

__all__ = ["DEMO_LOCK", "Dispatcher", "main", "park", "parked_path", "read_parked"]

HANDLER_SCRIPT = "script"
PARK_LOCK_TIMEOUT = 10.0
DEMO_LOCK = "demo-dispatcher"  # below the data root; held by a dispatcher started with --stop-with-parent
DEMO_LOCK_TIMEOUT = 5.0


def parked_path(base: Path) -> Path:
    """``dispatcher/parked.json`` of the tenant directory ``base``: case ids that are never woken (D77)."""
    return base / "dispatcher" / "parked.json"


def read_parked(base: Path) -> frozenset[str] | None:
    """The parked case ids; none while there is no file, ``None`` when the file cannot be read (wake nothing)."""
    try:
        data = json.loads(parked_path(base).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return frozenset()
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        return None
    return frozenset(data)


def park(base: Path, case_ids: Iterable[str]) -> None:
    """Add ``case_ids`` to ``parked.json``: the only writer of the list, under its file lock.

    A list that cannot be read is never overwritten (``ValueError``; it already wakes nothing). A failed lock or write
    raises as it is.
    """
    path = parked_path(base)
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(path, timeout=PARK_LOCK_TIMEOUT):
        parked = read_parked(base)
        if parked is None:
            raise ValueError("dispatcher/parked.json cannot be read")
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(sorted(parked | set(case_ids))) + "\n", encoding="utf-8")
        launch.replace_file(temp, path)


REPO_ROOT = launch.REPO_ROOT
DEFAULT_RUNS_DIR = REPO_ROOT / "experiments" / "d3" / "runs"
EXIT_OK = 0
EXIT_PREFLIGHT = 1
EXIT_USAGE = 2
EXIT_MILESTONE = launch.EXIT_REFUSED
SERVICE_ACTOR = "service:dispatcher"
BUDGET_SUBTYPES = ("error_max_budget_usd", "error_max_turns")
NO_PROGRESS_RULES = ("new_case", "step_ready", "lease_expired")  # rules that can fire again on an unchanged case
PREFLIGHT_TIMEOUT = 120.0
PARENT_LOST_GRACE = 15.0  # seconds a clean exit may take after the parent is gone before the group is killed
DECIDED = ("approved", "rejected")  # approval statuses that are a human's decision


class _ErpClockUnreadable(Exception):
    """The ERP time cannot be read, so whether a ``wake_at`` has passed is unknown."""


class _RolesUnreadable(Exception):
    """The human roles cannot be read, so whether an approval decision is valid is unknown."""


def _now() -> datetime:
    return datetime.now(UTC)


def _wake_time() -> datetime:
    """The time a step's ``wake_at`` is compared with: the ERP's (docs/specs/dispatcher.md section 2).

    With ``world_simulation.clock: simulated`` due dates are simulated time; with ``real`` it is the system time,
    as before. Lease expiry and lock staleness never use it.
    """
    from aios.adapters.erp.mock import sim_clock
    from aios.common import clock

    try:
        if sim_clock.clock_mode() == "simulated":
            return sim_clock.ErpClock().now()
    except Exception as exc:
        raise _ErpClockUnreadable(f"{type(exc).__name__}: {exc}") from exc
    return clock.now()


def _parse(text: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


class Dispatcher:
    """One data directory, one tenant; :meth:`iterate` is one pass of the main loop."""

    parked: frozenset[str] = frozenset()  # read again by every iteration

    def __init__(
        self,
        data_dir: Path,
        *,
        tenant: str = launch.DEFAULT_TENANT,
        ledger: Path | None = None,
        runs_dir: Path = DEFAULT_RUNS_DIR,
        claude: str | None = None,
        config_path: Path = launch.DISPATCHER_YAML,
        cap_usd: float | None = None,
    ) -> None:
        from aios.adapters.tracker.local import LocalTrackerAdapter
        from aios.common.config import load_for_service
        from aios.evidence.sources import ActionSource, StepSource
        from aios.gateway.store import read_action_state
        from aios.tracker.rules import TrackerRules

        self.data_dir = Path(data_dir).resolve()
        self.tenant = tenant
        self.runs_dir = Path(runs_dir)
        self.claude = claude
        self.config_path = config_path
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        self.wake_rules = [rule["id"] for rule in config["wake_rules"]]
        self.lock_stale = timedelta(minutes=float(config["concurrency"]["lock_stale_after_minutes"]))
        budget = config["budget"]
        self.per_run = float(budget["per_run_usd"])
        self.per_case = float(budget["per_case_usd"])
        self.milestone = float(budget["milestone_usd"])
        self.stop_usd = self.milestone * float(budget["stop_fraction"])
        if cap_usd is not None:  # it can only lower the two thresholds, never raise them
            self.milestone, self.stop_usd = min(self.milestone, cap_usd), min(self.stop_usd, cap_usd)
        self.ledger = Path(ledger) if ledger is not None else REPO_ROOT / budget["ledger"]
        self.interval = float(config["poll"]["tracker_interval_seconds"])
        self.base = self.data_dir / tenant
        self.state_path = self.base / "dispatcher" / "state.json"
        self.log_path = self.base / "dispatcher" / "dispatcher-log.jsonl"
        self.lock_dir = self.base / "locks"
        self.iteration = 0
        self.paused = True  # the last pass did nothing, so the loop slept before this one (also true at the start)
        self.adapter = LocalTrackerAdapter()
        loaded = load_for_service()
        self.processes = loaded.processes
        self.rules = TrackerRules(
            self.adapter,
            roster=loaded.roster,
            processes=loaded.processes,
            business_rules=loaded.tenant["business_rules"],
            action_state=read_action_state,
            evidence_sources=(StepSource(self.adapter), ActionSource()),  # D64: case close checks step evidence
        )
        self.state = self._load_state()

    # --- state and log ------------------------------------------------------------------------------

    def _load_state(self) -> dict[str, Any]:
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            state = {}
        state.setdefault("consumed_events", [])
        state.setdefault("consumed_approvals", [])
        state.setdefault("blocked_cases", {})
        state.setdefault("error_counts", {})
        state.setdefault("fingerprints", {})
        state.setdefault("waits", {})  # by step item id: version, started, since (ERP time), overdue
        state.setdefault("held_cases", [])  # cases seen on hold and not yet handled after a resume (D89)
        return state

    def _note_held_cases(self) -> None:
        """Remember every case that is on hold; forget the closed and cancelled ones."""
        statuses = {case["id"]: case["status"] for case in self.adapter.search(type="case")}
        held = {i for i in self.state["held_cases"] if statuses.get(i) not in ("closed", "cancelled")}
        held |= {i for i, status in statuses.items() if status == "on_hold"}
        if held != set(self.state["held_cases"]):
            self.state["held_cases"] = sorted(held)
            self._save_state()

    def _fingerprint(self, case_id: str) -> list[list[Any]]:
        """What a run can change on the case: every item's id, status and version (XAIOS-173 no-progress guard)."""
        items = self.adapter.search(case_id=case_id)
        return sorted([str(i["id"]), str(i.get("status")), int(i.get("version") or 0)] for i in items)

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.state_path.with_suffix(".tmp")
        temp.write_text(json.dumps(self.state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        launch.replace_file(temp, self.state_path)

    def _log(self, case_id: str, woken: bool, reason: str | None, detail: str = "") -> None:
        line = {"time": _now().isoformat(), "iteration": self.iteration, "case_id": case_id,
                "woken": woken, "reason": reason, "detail": detail}  # fmt: skip
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8", newline="") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")

    # --- wake evaluation (spec section 2) -----------------------------------------------------------

    def _approvals_of(self, items: list[dict[str, Any]], step: dict[str, Any]) -> list[dict[str, Any]]:
        """The approval items of the actions linked to ``step``; an invalid decision shows as pending."""
        linked = step.get("action_ids") or []
        try:
            return [
                {**a, "status": "pending"} if self.rules.invalid_decision_reason(a) else a
                for a in items
                if a["type"] == "approval" and a.get("action_id") in linked
            ]
        except ToolError as exc:
            raise _RolesUnreadable(str(exc)) from exc

    def _events_for(self, case_id: str) -> list[dict[str, Any]]:
        from aios.adapters.erp.mock import read_tools

        return list(read_tools.get_events(case_id=case_id)["events"])

    def _left_alone(self, case: dict[str, Any]) -> str | None:
        """Why the dispatcher does nothing on this case, whatever its steps say; ``None``: it looks at the steps."""
        if case["status"] != "open":
            return f"case is {case['status']}"
        if (case.get("facts") or {}).get("handler") == HANDLER_SCRIPT:
            return "handled by a script (facts.handler); never woken"
        if case["id"] in self.parked:
            return "parked (dispatcher/parked.json); never woken"
        return None

    def evaluate(
        self, case: dict[str, Any]
    ) -> tuple[str | None, str, list[int], tuple[str, datetime] | None, tuple[str, list[str]] | None]:
        """``(wake reason, detail, event seqs to consume, timer, approvals)``; the first matching rule of
        ``wake_rules`` wins.

        ``timer`` is ``(step id, wake_at)`` of the step a ``timer_due`` wake is for, otherwise ``None``.
        ``approvals`` is ``(step item id, approval item ids)`` of an ``approval_decided`` wake: the decisions of
        that step that exist now and have not woken a run yet (all of them when none of its approvals is
        pending). A decision made later is not in the list.
        """
        from aios.common import clock

        case_id = case["id"]
        left_alone = self._left_alone(case)
        if left_alone is not None:
            return None, left_alone, [], None, None
        items = self.adapter.search(case_id=case_id)
        steps = [i for i in items if i["type"] == "step"]
        exceptions = [i for i in items if i["type"] == "exception"]
        open_exceptions = [e for e in exceptions if e["status"] == "open"]
        now = clock.now()
        for rule in self.wake_rules:
            if rule == "new_case" and not steps and not open_exceptions:
                return rule, "case is open with no step items and no open exceptions", [], None, None
            if rule == "step_ready":
                ready = [s["step_id"] for s in steps if s["status"] == "ready"]
                if ready:
                    return rule, f"ready: {', '.join(ready)}", [], None, None
            if rule == "lease_expired":
                for step in steps:
                    expiry = _parse((step.get("lease") or {}).get("expires_at"))
                    if step["status"] == "in_progress" and expiry is not None and expiry <= now:
                        return rule, f"lease of {step['step_id']} expired", [], None, None
            if rule == "approval_decided":
                consumed_approvals = set(self.state["consumed_approvals"])
                for step in steps:
                    if step["status"] != "awaiting_approval":
                        continue
                    approvals = self._approvals_of(items, step)
                    # A consumed decision stays quiet only while the step has another approval to wait for. With
                    # nothing pending (such as a withdrawn request) no rule would ever wake the case: one more run,
                    # and _consume_approvals opens an exception if that run does not move the step either.
                    pending = any(a["status"] == "pending" for a in approvals)
                    decisions = [
                        a for a in approvals
                        if a["status"] in DECIDED and not (pending and a["id"] in consumed_approvals)
                    ]  # fmt: skip
                    if decisions:
                        detail = ", ".join(f"approval {a['id']} is {a['status']}" for a in decisions)
                        return rule, detail, [], None, (step["id"], [a["id"] for a in decisions])
            if rule == "event_arrived":
                waiting = [s for s in steps if s["status"] == "waiting" and s.get("wake_on")]
                if waiting:
                    consumed = set(self.state["consumed_events"])
                    wanted = {t for s in waiting for t in s["wake_on"]}
                    fresh = [e for e in self._events_for(case_id) if e["seq"] not in consumed and e["type"] in wanted]
                    if fresh:
                        detail = "events " + ", ".join(f"{e['type']}#{e['seq']}" for e in fresh)
                        return rule, detail, [e["seq"] for e in fresh], None, None
            if rule == "timer_due":
                # The earliest one: it is the step the orchestrator delegates for this wake reason.
                timers = [(due, str(s["step_id"])) for s in steps
                          if s["status"] == "waiting" and (due := _parse(s.get("wake_at"))) is not None]  # fmt: skip
                if timers and min(timers)[0] <= _wake_time():
                    due, step_id = min(timers)
                    # The step is passed as a field: _after_run needs it and must not parse the detail text.
                    return rule, f"wake_at of {step_id} is due", [], (step_id, due), None
            if rule == "exception_resolved":
                for step in steps:
                    mine = [e for e in exceptions if e.get("step_id") == step["step_id"]]
                    if step["status"] == "blocked" and mine and all(e["status"] == "resolved" for e in mine):
                        return rule, f"exceptions of {step['step_id']} are resolved", [], None, None
            if rule == "case_resumed" and case_id in self.state["held_cases"] and not open_exceptions:
                return rule, "case was on hold and is open again", [], None, None
        return None, "no wake rule matched", [], None, None

    # --- lock (spec section 3 step 1) ---------------------------------------------------------------

    def _acquire(self, case_id: str) -> Path | None:
        self.lock_dir.mkdir(parents=True, exist_ok=True)
        path = self.lock_dir / f"{case_id}.lock"
        for _ in range(2):
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                try:
                    held = _parse(json.loads(path.read_text(encoding="utf-8")).get("time"))
                except (OSError, ValueError, AttributeError):
                    held = None
                if held is not None and _now() - held <= self.lock_stale:
                    return None
                path.unlink(missing_ok=True)  # stale or unreadable: take over, then try once more
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"pid": os.getpid(), "time": _now().isoformat()}))
            return path
        return None

    # --- exceptions as service:dispatcher -----------------------------------------------------------

    def _open_exception(self, case_id: str, key: str, title: str, summary: str) -> None:
        out = self.rules.create_item(
            SERVICE_ACTOR, f"dispatcher-{self.iteration}", "exception", case_id,
            {"exception_type": "other", "title": title, "summary_md": summary}, key,
        )  # fmt: skip
        self.state["blocked_cases"][case_id] = out["item"]["id"]
        self._save_state()

    def _is_blocked(self, case_id: str) -> bool:
        item_id = self.state["blocked_cases"].get(case_id)
        if item_id is None:
            return False
        if self.adapter.get(item_id)["status"] == "open":
            return True
        del self.state["blocked_cases"][case_id]  # a human resolved it
        self._save_state()
        return False

    # --- waits without an answer (spec section 2, D85) ------------------------------------------------

    def _forget_ended_waits(self) -> None:
        """Drop the waits of steps that are not waiting any more."""
        waiting = {step["id"] for step in self.adapter.search(type="step", status=["waiting"])}
        if not waiting.issuperset(self.state["waits"]):
            self.state["waits"] = {k: v for k, v in self.state["waits"].items() if k in waiting}
            self._save_state()

    def _overdue_waits(self, case: dict[str, Any]) -> list[tuple[dict[str, Any], str]]:
        """``(step, text for the exception)`` of each wait over its limit, in this pass and before the last pause.

        The time is counted from the pass that first saw the wait. A comment on the step changes its version but not
        the wait; a step that was resumed and waits again is a new wait. A step whose own ``wake_at`` is still to
        come is not overdue: the agent chose that time, and ``timer_due`` wakes it then.
        """
        waits = self.state["waits"]
        definitions = self.processes.get(case["process_id"], {}).get("steps", {})
        found = []
        for step in self.adapter.search(type="step", status=["waiting"], case_id=case["id"]):
            definition = definitions.get(step["step_id"]) or {}
            limit = definition.get("waits_for") or {}
            if limit.get("on_timeout") != "exception":
                continue
            now = _wake_time()
            entry = waits.get(step["id"]) or {}
            since = _parse(entry.get("since"))
            if since is None or entry.get("version") != step["version"]:
                started = self.rules.last_move_version(step)
                if since is None or entry.get("started") != started:
                    since, entry = now, {"started": started, "since": now.isoformat(), "overdue": False}
            planned = _parse(step.get("wake_at"))
            overdue = now - since > timedelta(days=limit["timeout_days"]) and (planned is None or planned <= now)
            if overdue and entry["overdue"] and self.paused:
                events = "、".join(step.get("wake_on") or limit["events"])
                text = (
                    f"步驟 {step['step_id']}（{definition['name']}）從 {since.astimezone().date()} 起等待（{events}），"
                    f"期限 {limit['timeout_days']} 天，到期仍沒有收到。案件已停在這個步驟，請向負責的一方查明原因並決定怎麼處理；"
                    "解決這張例外單後，案件會自動繼續。"
                )
                found.append((step, text))
            entry = {**entry, "version": step["version"], "overdue": overdue}
            if waits.get(step["id"]) != entry:
                waits[step["id"]] = entry
                self._save_state()
        return found

    def _time_out_waits(self, case: dict[str, Any]) -> int:
        """Hand every overdue wait of a case that no wake rule matches to a person; how many. Starts no run."""
        case_id = case["id"]
        if self._left_alone(case) is not None:
            return 0
        done = 0
        try:
            overdue = self._overdue_waits(case)
            lock = self._acquire(case_id) if overdue else None
            if lock is None:
                return 0
            try:
                parked = read_parked(self.base)  # again, as before a run: it may have been parked in this pass
                if parked is None or case_id in parked:
                    return 0
                for step, text in overdue:
                    out = self.rules.time_out_wait(
                        SERVICE_ACTOR, f"dispatcher-{self.iteration}", step["id"], step["version"], text)  # fmt: skip
                    self._log(case_id, False, "wait_timeout",
                              f"{step['step_id']} is over its time limit; exception {out['exception']['id']}")  # fmt: skip
                    done += 1
            finally:
                launch.remove_file(lock)
        except ToolError as exc:  # a step that still waits is looked at again by the next pass
            self._log(case_id, False, "wait_timeout", f"the wait could not be timed out: {exc}")
        return done

    # --- one run ------------------------------------------------------------------------------------

    def _waiting_timers(self, case_id: str) -> dict[str, datetime]:
        """The parsed ``wake_at`` of each waiting step that has one, by step id."""
        return {str(s["step_id"]): due for s in self.adapter.search(type="step", status=["waiting"], case_id=case_id)
                if (due := _parse(s.get("wake_at"))) is not None}  # fmt: skip

    def _run_case(self, case: dict[str, Any], reason: str, detail: str, seqs: list[int],
                  timer: tuple[str, datetime] | None = None,
                  approvals: tuple[str, list[str]] | None = None) -> tuple[int, bool]:  # fmt: skip
        """``(exit code, acted)``: the code is EXIT_MILESTONE when the milestone budget stops the dispatcher."""
        case_id = case["id"]
        spent = launch.cumulative_usd(self.ledger, case_id=case_id, cap_usd=self.milestone)
        if spent >= self.per_case:
            # A new key each time: after a human resolves the previous one, an idempotent replay would return
            # the resolved item and the case would spin without any open exception (review of XAIOS-173).
            hits = self.state.setdefault("cap_hits", {})
            hits[case_id] = hits.get(case_id, 0) + 1
            self._open_exception(
                case_id, f"dispatcher:{case_id}:per-case-cap:{hits[case_id]}", "Per-case spending cap reached",
                f"Per-case cap reached: the model cost of this case is {spent:.2f} USD, the cap is "
                f"{self.per_case:.2f} USD. No run was started; a human must decide how to continue.",
            )  # fmt: skip
            self._log(case_id, False, reason, f"per-case cap reached ({spent:.2f} USD)")
            return 0, True
        total = launch.cumulative_usd(self.ledger, cap_usd=self.milestone)
        if total >= self.stop_usd:
            print(
                f"REFUSED: milestone cost {total:.2f} USD is at the stop level {self.stop_usd:.2f} USD "
                f"({self.milestone:.0f} USD milestone). The lead must open a HUMAN-INPUT ticket.",
                file=sys.stderr,
            )  # fmt: skip
            self._log(case_id, False, reason, "milestone budget stop")
            return EXIT_MILESTONE, False
        lock = self._acquire(case_id)
        if lock is None:
            self._log(case_id, False, reason, "lock held for this case")
            return 0, False
        try:
            # Read again immediately before the run: a case may have been parked during this iteration.
            parked = read_parked(self.base)
            if parked is None or case_id in parked:
                self._log(case_id, False, reason, "parked since this iteration began, or the list cannot be read")
                return 0, False
            self.state["consumed_events"] = sorted({*self.state["consumed_events"], *seqs})
            self._save_state()  # before the run: an event wakes at most one run
            budget = min(self.per_run, self.per_case - spent)
            before = self._fingerprint(case_id) if reason == "case_resumed" else None
            self._log(case_id, True, reason, f"{detail}; max budget {budget:.2f} USD")
            code, record_path = launch.launch_run(
                case_id, process_id=case["process_id"], wake_reason=reason, tenant=self.tenant,
                data_dir=self.data_dir, ledger=self.ledger, runs_dir=self.runs_dir, claude=self.claude,
                run_id="d3-" + _now().strftime("%Y%m%dT%H%M%S%fZ"), config_path=self.config_path,
                max_budget_usd=budget, stop_usd=self.stop_usd, cap_usd=self.milestone,
            )  # fmt: skip
            if code != 0 or record_path is None:
                return code, True
            self._after_run(case, json.loads(record_path.read_text(encoding="utf-8")), seqs, timer, approvals, before)
        finally:
            launch.remove_file(lock)
        return 0, True

    def _after_run(self, case: dict[str, Any], record: dict[str, Any], seqs: list[int],
                   timer: tuple[str, datetime] | None = None,
                   approvals: tuple[str, list[str]] | None = None,
                   resumed_from: list[list[Any]] | None = None) -> None:  # fmt: skip
        """``resumed_from`` is the fingerprint before a ``case_resumed`` run, otherwise ``None``."""
        case_id = case["id"]
        on_hold = self.adapter.get(case_id)["status"] == "on_hold"
        held = set(self.state.setdefault("held_cases", []))
        if on_hold and case_id not in held:  # also after a failed run: a person may resume before the next pass
            self.state["held_cases"] = sorted(held | {case_id})
            self._save_state()
        subtype = record.get("subtype")
        if record.get("is_error") and subtype in BUDGET_SUBTYPES:
            self._open_exception(
                case_id, f"dispatcher:{case_id}:{record['run_id']}:per-run-cap", "Per-run spending cap reached",
                f"Per-run cap reached: run {record['run_id']} ended with {subtype} after "
                f"{record.get('total_cost_usd')} USD. It is not retried; a human must decide how to continue.",
            )  # fmt: skip
            return
        errors = self.state["error_counts"]
        if record.get("is_error"):
            errors[case_id] = errors.get(case_id, 0) + 1
            if seqs and errors[case_id] == 1:  # the retry must be able to see the same events again
                self.state["consumed_events"] = sorted(set(self.state["consumed_events"]) - set(seqs))
            self._save_state()
            if errors[case_id] > 1:  # failure_handling.run_error_retries: 1
                self._open_exception(
                    case_id, f"dispatcher:{case_id}:{record['run_id']}:run-error", "Runs keep failing",
                    f"Run {record['run_id']} failed ({subtype}); the retry also failed. A human must look at the case.",
                )  # fmt: skip
            return
        errors.pop(case_id, None)
        self.state["fingerprints"][case_id] = self._fingerprint(case_id)
        again = self._waiting_timers(case_id).get(timer[0]) if timer is not None else None
        if timer is not None and again is not None:
            # No progress for a timer (XAIOS-195). The NO_PROGRESS_RULES comparison cannot serve here: time passing
            # changes no item, so every first timer wake would match it. Waiting again for a future time is fine.
            try:
                now = _wake_time()
            except _ErpClockUnreadable:
                now = timer[1]  # at least the same time again; the next evaluate() reports the clock
            if again <= now:
                self._open_exception(
                    case_id, f"dispatcher:{case_id}:{record['run_id']}:timer-not-handled", "Timer not handled",
                    f"Step {timer[0]} still waits for a time that has passed ({again.isoformat()}) after run "
                    f"{record['run_id']} was woken for it. It would be woken again at once.",
                )  # fmt: skip
        if seqs:
            types = {e["type"] for e in self._events_for(case_id) if e["seq"] in seqs}
            still = [s for s in self.adapter.search(type="step", status=["waiting"], case_id=case_id)
                     if types & set(s.get("wake_on") or [])]  # fmt: skip
            if still:
                self._open_exception(
                    case_id, f"dispatcher:{case_id}:{record['run_id']}:event-not-handled", "Event not handled",
                    f"Step {still[0]['step_id']} is still waiting after run {record['run_id']} woke it for "
                    f"{', '.join(sorted(types))}. The event is consumed and will not wake another run.",
                )  # fmt: skip
        if approvals is not None:
            self._consume_approvals(case_id, record["run_id"], *approvals)
        if not on_hold:
            if resumed_from is not None and self._nothing_left_to_wake(case_id, resumed_from):
                # The mark stays: as after "no progress", resolving this exception wakes one more run.
                self._open_exception(
                    case_id, f"dispatcher:{case_id}:{record['run_id']}:resume-not-handled", "Agent made no progress",
                    f"Run {record['run_id']} was woken for the resumed case and changed nothing. Every step of the "
                    f"case is finished, so no rule would wake it again. A human must look at the case; resolving "
                    f"this exception wakes one more run.",
                )  # fmt: skip
            else:
                self.state["held_cases"] = [i for i in self.state["held_cases"] if i != case_id]
        self._save_state()

    def _nothing_left_to_wake(self, case_id: str, before: list[list[Any]]) -> bool:
        """An open case with steps, all finished, that a run left as it was: only ``case_resumed`` could wake it."""
        if self.adapter.get(case_id)["status"] != "open" or self._fingerprint(case_id) != before:
            return False
        steps = self.adapter.search(type="step", case_id=case_id)
        return bool(steps) and all(step["status"] in ("done", "cancelled") for step in steps)

    def _consume_approvals(self, case_id: str, run_id: str, step_item_id: str, approval_ids: list[str]) -> None:
        """After a run that ended normally: these decisions wake no other while the step has a pending approval.

        When the step still awaits approval with nothing pending and no newer decision, no rule could wake the
        case again, so an exception is opened instead. The decisions are then not consumed: the open exception
        keeps the case asleep, and once a human resolves it they wake one more run.
        """
        handled = {*self.state["consumed_approvals"], *approval_ids}
        items = self.adapter.search(case_id=case_id)
        step = next((i for i in items if i["id"] == step_item_id), None)
        try:
            approvals = [] if step is None else self._approvals_of(items, step)
        except _RolesUnreadable as exc:
            self._log(case_id, False, "approval_decided", f"roles cannot be read, decisions not consumed: {exc}")
            return  # the next evaluation reports it
        if step is not None and step["status"] == "awaiting_approval" and not any(
            a["status"] == "pending" or (a["status"] in DECIDED and a["id"] not in handled) for a in approvals
        ):
            self._open_exception(
                case_id, f"dispatcher:{case_id}:{run_id}:approval-not-handled", "Approval decision not handled",
                f"Step {step['step_id']} still awaits approval after run {run_id} was woken for the decision, and "
                f"no approval of the step is pending. Resolving this exception wakes one more run for the decision.",
            )  # fmt: skip
            return
        self.state["consumed_approvals"] = sorted(handled)

    # --- the loop -----------------------------------------------------------------------------------

    def iterate(self) -> tuple[int, int]:
        """One pass: ``(actions, exit code)``; ``actions`` counts runs started and exceptions opened."""
        self.iteration += 1
        actions = 0
        parked = read_parked(self.base)
        if parked is None:
            self._log("", False, None, "dispatcher/parked.json cannot be read; no case is woken in this iteration")
            return 0, 0
        self.parked = parked
        self._forget_ended_waits()
        self._note_held_cases()
        for case in self.adapter.search(type="case", status=["open"]):
            case_id = case["id"]
            if self._is_blocked(case_id):
                self._log(case_id, False, None, "an exception opened by the dispatcher is still open")
                continue
            try:
                reason, detail, seqs, timer, approvals = self.evaluate(case)
                timed_out = self._time_out_waits(case) if reason is None else 0
            except _ErpClockUnreadable as exc:
                # Not woken (the due time is unknown) and not silent: an exception blocks the case for a human.
                self._open_exception(
                    case_id, f"dispatcher:{case_id}:erp-clock:{_now().isoformat()}", "ERP clock cannot be read",
                    f"A step of this case waits for a time and the ERP clock cannot be read ({exc}). No run was "
                    f"started; a human must look at the ERP.",
                )  # fmt: skip
                self._log(case_id, False, "timer_due", f"ERP clock cannot be read: {exc}")
                actions += 1
                continue
            except _RolesUnreadable as exc:
                self._open_exception(
                    case_id, f"dispatcher:{case_id}:roles:{_now().isoformat()}", "Approver roles cannot be read",
                    f"A step of this case has a decided approval and the human roles cannot be read ({exc}). No "
                    f"run was started; a human must look at the tracker identities.",
                )  # fmt: skip
                self._log(case_id, False, "approval_decided", f"roles cannot be read: {exc}")
                actions += 1
                continue
            if reason is None:
                self._log(case_id, False, None, detail)
                actions += timed_out
                continue
            if reason in NO_PROGRESS_RULES and self.state["fingerprints"].get(case_id) == self._fingerprint(case_id):
                # The last run ended normally and nothing on the case changed since: waking the agent again
                # for the same state would only spend the per-case budget (D50).
                self._open_exception(
                    case_id, f"dispatcher:{case_id}:no-progress:{self.iteration}", "Agent made no progress",
                    f"The last run on this case ended without error but changed nothing, and the case would be "
                    f"woken again for the same state ({reason}: {detail}). A human must look at the case.",
                )  # fmt: skip
                self._log(case_id, False, reason, "no progress since the last run")
                actions += 1
                continue
            code, acted = self._run_case(case, reason, detail, seqs, timer, approvals)
            if code != 0:
                return actions, code
            actions += int(acted)
        self.paused = actions == 0
        return actions, 0


def _exit_cleanly_on_sigterm() -> None:
    """A stop runs the ``finally`` blocks: the probe or run in progress is killed, charged and its lock released."""
    def stop(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    try:
        signal.signal(signal.SIGTERM, stop)
    except ValueError:  # not the main thread (called in-process): nothing to install
        pass


def _kill_own_group() -> None:
    """POSIX: kill what this process started, when it leads its own process group (never a caller's group)."""
    if os.name != "nt" and os.getpgrp() == os.getpid():
        os.killpg(os.getpid(), signal.SIGKILL)


def _watch_parent() -> threading.Event:
    """Read stdin until end of file in a daemon thread, then end the dispatcher; the event says the parent is gone.

    POSIX: SIGTERM to the main thread, the clean exit of a stop (claude killed, its cost written, lock released).
    Windows: a blocked main thread runs no signal handler, so the own process tree is killed; the next start charges
    the run from ``running.json``.
    """
    lost = threading.Event()
    main_thread = threading.main_thread().ident
    assert main_thread is not None

    def watch() -> None:
        try:
            while os.read(sys.stdin.fileno(), 4096):  # not sys.stdin.read: its lock would be held at shutdown
                pass
        except (OSError, ValueError):
            pass  # a stdin that cannot be read is a parent that cannot be watched: end too
        lost.set()
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(os.getpid())], capture_output=True,
                           stdin=subprocess.DEVNULL, check=False)  # fmt: skip
            return
        signal.pthread_kill(main_thread, signal.SIGTERM)
        time.sleep(PARENT_LOST_GRACE)  # only reached when the clean exit hangs
        _kill_own_group()

    threading.Thread(target=watch, name="parent-watch", daemon=True).start()
    return lost


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aios.dispatcher.run")
    parser.add_argument("--data-dir", required=True, help="data root for all AIOS services")
    parser.add_argument("--tenant", default=os.environ.get("AIOS_TENANT") or launch.DEFAULT_TENANT)
    parser.add_argument("--until-idle", action="store_true", help="exit 0 when an iteration wakes nothing")
    parser.add_argument("--ledger", help="cost ledger (default: budget.ledger of the config)")
    parser.add_argument("--runs-dir", default=str(DEFAULT_RUNS_DIR))
    parser.add_argument("--claude", help=f"claude executable (default ${launch.CLAUDE_BIN_ENV}, else PATH)")
    parser.add_argument("--max-iterations", type=int)
    parser.add_argument("--poll-seconds", type=float, help="wait between iterations (default poll.tracker_interval_seconds)")
    parser.add_argument("--cap-usd", type=float, help="lower the milestone and stop thresholds to this (never raises)")
    parser.add_argument("--stop-with-parent", action="store_true", help="end when stdin reaches end of file")
    args = parser.parse_args(argv)
    if args.cap_usd is not None and not (math.isfinite(args.cap_usd) and args.cap_usd > 0):
        parser.error("--cap-usd must be a finite number above 0")  # exit 2

    _exit_cleanly_on_sigterm()
    # A dispatcher of the demo console holds this lock as long as it lives (the OS releases it at its death), so that
    # the next demo start does not move the data of one that is still ending (XAIOS-345).
    alive = FileLock(Path(args.data_dir).resolve() / DEMO_LOCK, timeout=DEMO_LOCK_TIMEOUT) if args.stop_with_parent else None
    if alive is not None:
        alive.acquire()
    parent_lost = _watch_parent() if args.stop_with_parent else None
    try:
        return _serve(args)
    finally:
        if parent_lost is not None and parent_lost.is_set():
            _kill_own_group()  # what claude left behind; the run is already charged and the lock released
        if alive is not None:
            alive.release()


def _serve(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir).resolve()
    claude = args.claude or os.environ.get(launch.CLAUDE_BIN_ENV)
    # Before anything else: a run a killed dispatcher left behind is paid for, whether or not the preflight passes.
    config = yaml.safe_load(launch.DISPATCHER_YAML.read_text(encoding="utf-8"))["budget"]
    ledger = Path(args.ledger) if args.ledger else REPO_ROOT / config["ledger"]
    launch.settle_leftover(launch.running_path(data_dir, args.tenant), ledger, float(config["per_run_usd"]))
    result = preflight.run_preflight(data_dir, None, None, PREFLIGHT_TIMEOUT, claude)
    out = data_dir / args.tenant / "dispatcher" / "preflight.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not result["ok"]:
        print("PREFLIGHT FAILED, no agent was started: " + "; ".join(result["failures"]), file=sys.stderr)
        return EXIT_PREFLIGHT

    os.environ.update(AIOS_DATA_DIR=str(data_dir), AIOS_TENANT=args.tenant, AIOS_MODE="runtime",
                      AIOS_RUN_ID="dispatcher")  # fmt: skip
    dispatcher = Dispatcher(
        data_dir, tenant=args.tenant, ledger=Path(args.ledger) if args.ledger else None,
        runs_dir=Path(args.runs_dir), claude=claude, cap_usd=args.cap_usd,
    )  # fmt: skip
    if args.poll_seconds is not None:
        dispatcher.interval = args.poll_seconds
    while args.max_iterations is None or dispatcher.iteration < args.max_iterations:
        actions, code = dispatcher.iterate()
        if code != 0:
            return code
        if actions == 0 and args.until_idle:
            break
        if actions == 0:
            time.sleep(dispatcher.interval)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
