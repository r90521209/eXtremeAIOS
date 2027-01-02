"""XAIOS-173 (D3-1): the dispatcher wakes an orchestrator run when an approval or a customer answer arrives.

One test per acceptance criterion (D45). A scripted fake ``claude`` (a .py the launcher and the preflight run with Python)
makes the minimal tracker and gateway moves through the fake_agent helpers (real MCP server subprocesses). Temporary
data directories, no fixed ports, nothing under the repository's ``var/``.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

import pytest
from fake_agent import BOSS, SALES, FakeAgent, quote_payload, tool

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
WAIT = 240.0

FAKE = r"""
import json, os, sys, time
from pathlib import Path

argv = sys.argv[1:]
if "--version" in argv:
    print("2.1.345")
    sys.exit(0)
if "stream-json" in argv:  # preflight probe: system/init, then wait to be killed
    bad = os.environ.get("FAKE_PREFLIGHT_FAIL") == "1"
    servers = [{"name": n, "status": "failed" if bad and n == "tracker" else "connected"}
               for n in ("tracker", "erp", "gateway", "evidence")]
    print(json.dumps({"type": "system", "subtype": "init", "claude_code_version": "2.1.345",
                      "mcp_servers": servers}), flush=True)
    time.sleep(120)
    sys.exit(0)

prompt = argv[argv.index("-p") + 1]
fields = dict(line.split(": ", 1) for line in prompt.splitlines() if ": " in line)
case, reason = fields["case_id"], fields["wake_reason"]
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"case": case, "reason": reason, "budget": argv[argv.index("--max-budget-usd") + 1]}) + "\n")
if os.environ.get("FAKE_MODE") == "budget":
    print(json.dumps({"type": "result", "subtype": "error_max_budget_usd", "is_error": True, "num_turns": 3,
                      "total_cost_usd": 3.0}))
    sys.exit(0)

sys.path.insert(0, os.environ["FAKE_TESTS"])
from fake_agent import BOSS, FULFILL, SALES, FakeAgent, server_env

agent = FakeAgent.__new__(FakeAgent)
agent.tmp_path = Path(os.environ["FAKE_TMP"])
agent.gateway_command = None
agent.data_root = Path(os.environ["AIOS_DATA_DIR"])
agent.env = server_env(agent.data_root)
agent.sessions = {}
agent.customer, agent.qty, agent.terms = "C-1001", 1000, "eom30"


async def act(a):
    if os.environ.get("FAKE_MODE") == "resume" and reason != "new_case":  # leave the quote waiting for the customer
        if reason == "case_resumed":
            await a.open_step(case, "quote")
        step = await a.step_of(case, "quote")
        if step["status"] == "blocked":
            await a.write("tracker", "transition_item", BOSS, item_id=step["id"], to_status="ready",
                          expected_version=step["version"], note="the exception is resolved")
        await a.claim(step)
        await a.finish(step, "waiting", "waiting for the customer's answer", wake_on=["customer.accepted_quote"])
    elif reason == "new_case":
        await a.inquiry(case)
    elif reason == "approval_decided" and os.environ.get("FAKE_MODE") != "idle":  # idle: ends without a move
        step = await a.step_of(case, "quote")
        actions = step["action_ids"]
        other_pending = (await a.ok("tracker", "get_case", {"case_id": case}))["open_approvals"]
        executed = await a.resume_and_execute(step, actions[0] if other_pending else actions[-1])
        assert executed.get("state") == "verified", executed
        if other_pending:  # repeating the pending submission puts the step back to awaiting_approval
            await a.write("gateway", "submit_action", SALES, action_id=actions[1], rationale="still to be approved")
        else:
            await a.finish(step, "waiting", "waiting for the customer's answer", wake_on=["customer.accepted_quote"])
    elif reason == "event_arrived":
        waiting = [s for s in (await a.ok("tracker", "get_case", {"case_id": case}))["steps"] if s["status"] == "waiting"]
        step = await a.step_of(case, waiting[0]["step_id"])
        if step["step_id"] == "quote":
            await a.quote_resume(step, case)
        elif step["step_id"] == "shipment":
            await a.write("tracker", "transition_item", FULFILL, item_id=step["id"], to_status="in_progress",
                          expected_version=step["version"], note="woken by delivery.confirmed")
            await a.write("tracker", "claim_item", FULFILL, item_id=step["id"], lease_minutes=20)
            await a.to_receivable(case, "AA-12345678")
        else:
            await a.receivable_done(step, case)
    elif reason == "exception_resolved":  # the customer answered while a person looked at the overdue quote
        step = await a.step_of(case, "quote")
        await a.write("tracker", "transition_item", BOSS, item_id=step["id"], to_status="ready",
                      expected_version=step["version"], note="the exception is resolved")
        await a.claim(step)
        await a.patch_facts(case, {"quote": {"outcome": "accepted"}})
        await a.finish(step, "done", "the customer accepted the quote")


agent.run(act)
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 4,
                  "total_cost_usd": 0.5, "structured_output": {"outcome": "waiting"}}))
"""


def _setup(tmp_path: Path) -> tuple[FakeAgent, Path]:
    agent = FakeAgent(tmp_path)
    agent.reset_erp()
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE, encoding="utf-8", newline="")
    return agent, script


def _env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AIOS_", "FAKE_"))}
    env.update(PYTHONPATH=str(REPO / "services"), PYTHONIOENCODING="utf-8", FAKE_LOG=str(tmp_path / "invoked.jsonl"),
               FAKE_TESTS=str(Path(__file__).parent), FAKE_TMP=str(tmp_path), **extra)
    return env


def _command(tmp_path: Path, script: Path, *extra: str) -> list[str]:
    return [sys.executable, "-m", "aios.dispatcher.run", "--data-dir", str(tmp_path / "data"), "--claude", str(script),
            "--ledger", str(tmp_path / "ledger.jsonl"), "--runs-dir", str(tmp_path / "runs"), *extra]


def _run_until_idle(tmp_path: Path, script: Path, **extra_env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(_command(tmp_path, script, "--until-idle"), cwd=REPO, env=_env(tmp_path, **extra_env),
                          capture_output=True, text=True, encoding="utf-8", timeout=WAIT * 2, check=False)


def _records(tmp_path: Path) -> list[dict[str, Any]]:
    paths = sorted((tmp_path / "runs").glob("*/record.json"))
    return [json.loads(p.read_text(encoding="utf-8")) for p in paths]


def _log(tmp_path: Path) -> list[dict[str, Any]]:
    path = tmp_path / "data" / TENANT / "dispatcher" / "dispatcher-log.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


@contextmanager
def _running(tmp_path: Path, script: Path) -> Iterator[None]:
    """The dispatcher as a long-running process (no --until-idle) that polls every half second."""
    with (tmp_path / "dispatcher.out").open("w", encoding="utf-8") as out:
        proc = subprocess.Popen(_command(tmp_path, script, "--poll-seconds", "0.5"), cwd=REPO, env=_env(tmp_path),
                                stdout=out, stderr=subprocess.STDOUT)
        try:
            yield
        finally:
            proc.terminate()
            proc.wait(timeout=60)


def _wait(what: str, check: Callable[[], bool]) -> None:
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for: {what}")


def _wait_runs(tmp_path: Path, count: int) -> None:
    _wait(f"{count} run records", lambda: len(_records(tmp_path)) >= count)


def _exceptions(agent: FakeAgent, case_id: str) -> list[dict[str, Any]]:
    async def read(a: FakeAgent) -> list[dict[str, Any]]:
        got = []
        for item in (await a.ok("tracker", "get_case", {"case_id": case_id}))["open_exceptions"]:
            got.append((await a.ok("tracker", "get_item", {"item_id": item["id"]}))["item"] | {"summary": item})
        records, _ = await a.evidence(case_id)
        return [{"item": g, "records": [r for r in records if r["kind"] == "exception"]} for g in got]

    return agent.run(read)


def test_new_case_wakes_one_run(tmp_path: Path) -> None:
    """AC1: a new O2C case starts one run with wake_reason new_case, and it is recorded."""
    agent, script = _setup(tmp_path)
    case_id = agent.create_case("new case")
    done = _run_until_idle(tmp_path, script)
    assert done.returncode == 0, done.stderr
    [record] = _records(tmp_path)
    assert (record["case_id"], record["wake_reason"], record["is_error"]) == (case_id, "new_case", False)
    ledger = [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["case_id"], x["total_cost_usd"]) for x in ledger] == [(case_id, 0.5)]
    woken = [x for x in _log(tmp_path) if x["woken"]]
    assert [(x["case_id"], x["reason"]) for x in woken] == [(case_id, "new_case")]
    assert len((tmp_path / "invoked.jsonl").read_text(encoding="utf-8").splitlines()) == 1  # not woken again


def test_approval_decision_wakes_without_restart(tmp_path: Path) -> None:
    """AC2: after the human approves, the running dispatcher wakes the case with approval_decided."""
    agent, script = _setup(tmp_path)
    case_id = agent.create_case("approval")
    pending = agent.run(lambda a: a.pending_quote(case_id, 10.2))
    with _running(tmp_path, script):
        _wait("first iteration", lambda: bool(_log(tmp_path)))
        assert _records(tmp_path) == []  # awaiting_approval: nothing to wake
        decided = tool(agent.env, "approve", pending["approval"]["id"], "--as", "human:sales.mgr",
                       "--decision", "approved", "--note", "ok")
        assert decided.returncode == 0, decided.stderr
        _wait_runs(tmp_path, 1)
    [record] = _records(tmp_path)
    assert (record["case_id"], record["wake_reason"], record["is_error"]) == (case_id, "approval_decided", False)


def test_customer_events_wake_each_once(tmp_path: Path) -> None:
    """AC3: accept-quote, confirm-receipt and payment each wake one event_arrived run; no event wakes twice."""
    agent, script = _setup(tmp_path)
    agent.for_customer("C-1001", 20000, "eom30")
    quote_case = agent.create_case("quote")

    async def quote_waiting(a: FakeAgent) -> None:
        await a.inquiry(quote_case)
        step, simulated, _ = await a.submit_quote(quote_case, 10.0)
        executed = await a.execute(simulated["action_id"])
        assert executed.get("state") == "verified", executed
        await a.quote_after_execute(step, quote_case, executed["erp_refs"]["document_id"], simulated["derived"])

    agent.run(quote_waiting)
    ship_case = agent.create_case("shipment")

    async def shipment_waiting(a: FakeAgent) -> None:
        await a.to_invoiced_order(ship_case)
        step = await a.step_of(ship_case, "shipment")
        await a.write("tracker", "transition_item", "o2c-fulfillment", item_id=step["id"], to_status="waiting",
                      expected_version=step["version"], note="waiting for the customer's confirmation",
                      wake_on=["delivery.confirmed"])

    agent.run(shipment_waiting)
    with closing(sqlite3.connect(f"{(agent.data_root / TENANT / 'erp.sqlite').as_uri()}?mode=ro", uri=True)) as con:
        shipment_id = con.execute("SELECT id FROM shipments").fetchone()[0]
    with _running(tmp_path, script):
        _wait("first iteration", lambda: bool(_log(tmp_path)))
        assert _records(tmp_path) == []
        for count, args in enumerate((
            ("accept-quote", "--case", quote_case, "--operator", "demo-operator"),
            ("confirm-receipt", "--shipment", shipment_id, "--operator", "demo-operator"),
            ("customer-payment", "--customer", "C-1001", "--amount", "220500.0", "--reference", "AA-12345678"),
        ), start=1):
            done = tool(agent.env, "demo", "customer-input", *args)
            assert done.returncode == 0, done.stderr
            _wait_runs(tmp_path, count)
        time.sleep(4)  # several more iterations: the consumed events must not wake anything again
    records = _records(tmp_path)
    assert [(r["case_id"], r["wake_reason"]) for r in records] == [
        (quote_case, "event_arrived"), (ship_case, "event_arrived"), (ship_case, "event_arrived")]
    state = json.loads((tmp_path / "data" / TENANT / "dispatcher" / "state.json").read_text(encoding="utf-8"))
    assert len(state["consumed_events"]) == 3
    assert not _exceptions(agent, quote_case) and not _exceptions(agent, ship_case)


def test_lock_held_and_failed_preflight_start_nothing(tmp_path: Path) -> None:
    """AC4: a held case lock means no second run; a failing preflight means no agent and a non-zero exit."""
    agent, script = _setup(tmp_path)
    case_id = agent.create_case("locked")
    lock = tmp_path / "data" / TENANT / "locks" / f"{case_id}.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text(json.dumps({"pid": 1, "time": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())}), encoding="utf-8")
    done = _run_until_idle(tmp_path, script)
    assert done.returncode == 0, done.stderr
    assert _records(tmp_path) == [] and not (tmp_path / "invoked.jsonl").exists()
    assert [x for x in _log(tmp_path) if x["case_id"] == case_id and "lock held" in x["detail"]]
    lock.unlink()
    failed = _run_until_idle(tmp_path, script, FAKE_PREFLIGHT_FAIL="1")
    assert failed.returncode != 0 and "PREFLIGHT FAILED" in failed.stderr
    assert not (tmp_path / "invoked.jsonl").exists() and _records(tmp_path) == []


def test_budget_caps_open_exceptions_instead_of_retrying(tmp_path: Path) -> None:
    """AC5: a run that hits the per-run cap is not retried; a case at the per-case cap is not launched."""
    agent, script = _setup(tmp_path)
    spent_case = agent.create_case("per-case cap")
    run_case = agent.create_case("per-run cap")
    line = {"time": "t", "run_id": "old", "case_id": spent_case, "total_cost_usd": 8.0, "cumulative_usd": 8.0}
    (tmp_path / "ledger.jsonl").write_text(json.dumps(line) + "\n", encoding="utf-8")
    done = _run_until_idle(tmp_path, script, FAKE_MODE="budget")
    assert done.returncode == 0, done.stderr
    [record] = _records(tmp_path)  # one run only: no retry
    assert (record["case_id"], record["subtype"], record["is_error"]) == (run_case, "error_max_budget_usd", True)
    launched = [json.loads(x) for x in (tmp_path / "invoked.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["case"], x["budget"]) for x in launched] == [(run_case, "3")]
    for case_id, wording in ((run_case, "Per-run cap reached"), (spent_case, "Per-case cap reached")):
        [found] = _exceptions(agent, case_id)
        assert found["item"]["exception_type"] == "other"
        assert wording in json.dumps(found["item"], ensure_ascii=False)
        assert found["records"][0]["actor"] == {"type": "service", "id": "dispatcher"}


def _decide(agent: FakeAgent, approval_id: str) -> None:
    decided = tool(agent.env, "approve", approval_id, "--as", "human:sales.mgr", "--decision", "approved", "--note", "ok")
    assert decided.returncode == 0, decided.stderr


def _wait_iterations(tmp_path: Path, count: int) -> None:
    """Wait until the running dispatcher has made ``count`` more passes over the cases."""
    target = _log(tmp_path)[-1]["iteration"] + count
    _wait(f"iteration {target}", lambda: _log(tmp_path)[-1]["iteration"] >= target)


def test_each_approval_decision_wakes_once(tmp_path: Path) -> None:
    """XAIOS-331 AC1: with one approval of a step handled and one pending, nothing runs until the second decision."""
    agent, script = _setup(tmp_path)
    case_id = agent.create_case("two approvals")

    async def two_pending(a: FakeAgent) -> list[str]:
        first = (await a.pending_quote(case_id, 10.2))["approval"]["id"]
        step = await a.step_of(case_id, "quote")
        await a.finish(step, "in_progress", "adding a second action")
        await a.claim(step)
        simulated = await a.write("gateway", "simulate_action", SALES, case_id=case_id, step_item_id=step["id"],
                                  action_type="quote.issue", payload=quote_payload(10.1))
        await a.write("gateway", "submit_action", SALES, action_id=simulated["action_id"], rationale="second quote")
        both = (await a.ok("tracker", "get_case", {"case_id": case_id}))["open_approvals"]
        [second] = [x["id"] for x in both if x["id"] != first]
        return [first, second]

    first, second = agent.run(two_pending)
    with _running(tmp_path, script):
        _wait("first iteration", lambda: bool(_log(tmp_path)))
        _decide(agent, first)
        _wait_runs(tmp_path, 1)
        _wait_iterations(tmp_path, 5)
        assert len(_records(tmp_path)) == 1  # the handled decision wakes nothing while the second one is pending
        _decide(agent, second)
        _wait_runs(tmp_path, 2)
        _wait_iterations(tmp_path, 5)
    assert [(r["wake_reason"], r["is_error"]) for r in _records(tmp_path)] == [("approval_decided", False)] * 2
    assert not _exceptions(agent, case_id)


def test_decision_without_progress_opens_an_exception(tmp_path: Path) -> None:
    """XAIOS-331 AC2: a run woken for a decision that leaves the step as it was is not repeated."""
    agent, script = _setup(tmp_path)
    case_id = agent.create_case("no progress")
    pending = agent.run(lambda a: a.pending_quote(case_id, 10.2))
    _decide(agent, pending["approval"]["id"])
    for _ in range(2):  # the second start finds the exception open and wakes nothing
        done = _run_until_idle(tmp_path, script, FAKE_MODE="idle")
        assert done.returncode == 0, done.stderr
    [record] = _records(tmp_path)
    assert (record["wake_reason"], record["is_error"]) == ("approval_decided", False)
    [found] = _exceptions(agent, case_id)
    assert found["item"]["title"] == "Approval decision not handled"
    assert found["records"][0]["actor"] == {"type": "service", "id": "dispatcher"}


def test_invalid_decision_wakes_no_run(tmp_path: Path) -> None:
    """XAIOS-321 AC3: a decision by someone without the role wakes nothing; the right approver's decision wakes once."""
    agent, script = _setup(tmp_path)
    case_id = agent.create_case("invalid decision")
    approval_id = agent.run(lambda a: a.pending_quote(case_id, 10.2))["approval"]["id"]
    with _running(tmp_path, script):
        _wait("first iteration", lambda: bool(_log(tmp_path)))
        decided = tool(agent.env, "approve", approval_id, "--as", "human:fin.mgr", "--decision", "approved")
        assert decided.returncode == 0, decided.stderr
        _wait_iterations(tmp_path, 5)
        assert _records(tmp_path) == []
        assert not _exceptions(agent, case_id)
        _decide(agent, approval_id)
        _wait_runs(tmp_path, 1)
        _wait_iterations(tmp_path, 5)
    assert [(r["wake_reason"], r["is_error"]) for r in _records(tmp_path)] == [("approval_decided", False)]
    assert not _exceptions(agent, case_id)


def _quote_waiting(agent: FakeAgent, title: str) -> str:
    """A case whose quote is sent and waits for the customer (time limit in the O2C process: 30 days)."""
    case_id = agent.create_case(title)

    async def send(a: FakeAgent) -> None:
        await a.inquiry(case_id)
        step, simulated, _ = await a.submit_quote(case_id, 10.0)
        executed = await a.execute(simulated["action_id"])
        assert executed.get("state") == "verified", executed
        await a.quote_after_execute(step, case_id, executed["erp_refs"]["document_id"], simulated["derived"])

    agent.run(send)
    return case_id


def _pass(tmp_path: Path, script: Path, agent: FakeAgent, advance_days: int = 0) -> None:
    """Move the simulated clock, then start the dispatcher until it finds nothing to do."""
    if advance_days:
        moved = tool(agent.env, "demo", "advance", "--days", str(advance_days))
        assert moved.returncode == 0, moved.stderr
    done = _run_until_idle(tmp_path, script)
    assert done.returncode == 0, done.stderr


def _quote_step(agent: FakeAgent, case_id: str) -> dict[str, Any]:
    return agent.run(lambda a: a.step_of(case_id, "quote"))


def test_an_overdue_wait_opens_one_exception_and_stops(tmp_path: Path) -> None:
    """XAIOS-352 AC1: nobody answers within the time limit: one exception for a person, no run until it is resolved."""
    agent, script = _setup(tmp_path)
    agent.for_customer("C-1001", 20000, "eom30")
    case_id = _quote_waiting(agent, "no answer")
    _pass(tmp_path, script, agent)
    _pass(tmp_path, script, agent, advance_days=29)
    _pass(tmp_path, script, agent)
    assert not _exceptions(agent, case_id) and _quote_step(agent, case_id)["status"] == "waiting"

    _pass(tmp_path, script, agent, advance_days=2)
    _pass(tmp_path, script, agent)
    [found] = _exceptions(agent, case_id)
    item = found["item"]
    assert (item["exception_type"], item["step_id"], item["owner_role"]) == ("wait_timeout", "quote", "ops_duty")
    assert "customer.accepted_quote" in json.dumps(item, ensure_ascii=False) and "30 天" in json.dumps(item, ensure_ascii=False)
    assert found["records"][0]["actor"] == {"type": "service", "id": "dispatcher"}
    assert _quote_step(agent, case_id)["status"] == "blocked"
    assert not (tmp_path / "invoked.jsonl").exists()  # no model was called up to here

    agent.customer_accepts(case_id)
    _pass(tmp_path, script, agent)
    assert not _records(tmp_path)  # the answer waits for the person too
    resolved = tool(agent.env, "case", "resolve-exception", item["id"], "--as", "human:ops.duty", "--resolution", "called")
    assert resolved.returncode == 0, resolved.stderr
    _pass(tmp_path, script, agent)
    assert [(r["wake_reason"], r["is_error"]) for r in _records(tmp_path)] == [("exception_resolved", False)]

    # The dispatcher's records are on the chain and are no gap in the step's evidence, which would keep the case open.
    records, _ = agent.run(lambda a: a.evidence(case_id))
    ours = [r for r in records if r["actor"] == {"type": "service", "id": "dispatcher"}]
    assert {ref["operation"] for r in ours for ref in r["refs"]} == {"create_item", "time_out_wait"}
    checked = agent.run(lambda a: a.ok("evidence", "check_step_completeness", {"case_id": case_id, "step_id": "quote"}))
    assert not [m for m in checked["missing"] if any(r["record_id"] in m["message"] for r in ours)], checked


def test_an_answer_in_time_is_no_timeout_and_the_service_can_do_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """XAIOS-352 AC2: an answer that is there wins over the time limit; every other use of the move is refused."""
    from aios.adapters.tracker.local import LocalTrackerAdapter
    from aios.common.config import load_for_service
    from aios.common.errors import ToolError
    from aios.tracker.rules import Denied, TrackerRules

    agent, script = _setup(tmp_path)
    agent.for_customer("C-1001", 20000, "eom30")
    answered = _quote_waiting(agent, "answered")
    _pass(tmp_path, script, agent)
    _pass(tmp_path, script, agent, advance_days=31)  # over the limit: without an answer the next pass times it out
    agent.customer_accepts(answered)
    _pass(tmp_path, script, agent)
    assert [(r["case_id"], r["wake_reason"]) for r in _records(tmp_path)] == [(answered, "event_arrived")]
    assert not _exceptions(agent, answered) and _quote_step(agent, answered)["status"] == "done"

    silent = _quote_waiting(agent, "silent")
    step = _quote_step(agent, silent)
    with agent.in_context():
        adapter, config = LocalTrackerAdapter(), load_for_service()
        rules = TrackerRules(adapter, roster=config.roster, processes=config.processes)

        def refused(actor: str, step_item_id: str, version: int) -> str:
            before = adapter.search()
            with pytest.raises(Denied) as denied:
                rules.time_out_wait(actor, "test", step_item_id, version, "no answer")
            assert adapter.search() == before
            return denied.value.code

        finished = _step_item(adapter, answered)
        assert refused("service:dispatcher", finished["id"], finished["version"]) == "INVALID_STATUS"
        assert refused("service:dispatcher", step["id"], step["version"] - 1) == "CONFLICT"
        assert refused(SALES, step["id"], step["version"]) == "NOT_IN_ROSTER"

        # A call that dies between its two writes can be repeated: one exception, and the step is blocked.
        transition = adapter.transition
        monkeypatch.setattr(adapter, "transition", lambda *a, **k: (_ for _ in ()).throw(ToolError("TIMEOUT", "lost")))
        with pytest.raises(ToolError):
            rules.time_out_wait("service:dispatcher", "test", step["id"], step["version"], "no answer")
        monkeypatch.setattr(adapter, "transition", transition)
        rules.time_out_wait("service:dispatcher", "test", step["id"], step["version"], "no answer")
        [first] = adapter.search(type="exception", case_id=silent)
        assert _step_item(adapter, silent)["status"] == "blocked"

        # Resolved without an answer, the step waits again: that is a new wait, so a person is told a second time.
        resolved = tool(agent.env, "case", "resolve-exception", first["id"], "--as", "human:ops.duty",
                        "--resolution", "wait on")  # fmt: skip
        assert resolved.returncode == 0, resolved.stderr
        blocked = _step_item(adapter, silent)
        rules.transition_item(BOSS, "test", blocked["id"], "ready", blocked["version"], note="resolved")
        working = rules.claim_item(SALES, "test", blocked["id"], 15)["item"]
        again = rules.transition_item(SALES, "test", blocked["id"], "waiting", working["version"],
                                      wake_on=["customer.accepted_quote"], note="still no answer")["item"]  # fmt: skip
        rules.time_out_wait("service:dispatcher", "test", again["id"], again["version"], "no answer")
        assert sorted(e["status"] for e in adapter.search(type="exception", case_id=silent)) == ["open", "resolved"]


def test_a_resumed_case_wakes_exactly_one_run(tmp_path: Path) -> None:
    """XAIOS-370 AC3: blocked, empty and finished-steps-only cases each wake once after a person resumed them."""
    agent, script = _setup(tmp_path)
    blocked, empty, finished = (agent.create_case(title) for title in ("blocked step", "no step", "finished steps"))

    async def hold(a: FakeAgent) -> list[str]:
        await a.inquiry(blocked)
        quote = await a.claim(await a.open_step(blocked, "quote"))
        await a.inquiry(finished)
        exceptions = []
        for case_id, step_id in ((blocked, "quote"), (empty, None), (finished, "inquiry")):
            fields = {"exception_type": "other", "title": "held", "summary_md": "a person has to look"}
            out = await a.write("tracker", "create_item", BOSS, type="exception", case_id=case_id,
                                fields=fields | ({"step_id": step_id} if step_id else {}),
                                idempotency_key=f"{case_id}:held")
            exceptions.append(out["item"]["id"])
        await a.finish({**quote, "case_id": blocked, "step_id": "quote"}, "blocked", "a person has to look")
        for case_id in (blocked, empty, finished):
            case = (await a.ok("tracker", "get_case", {"case_id": case_id}))["case"]
            await a.write("tracker", "set_case_status", BOSS, case_id=case_id, to_status="on_hold",
                          expected_version=case["version"], note="held for a person")
        return exceptions

    for item_id in agent.run(hold):
        resolved = tool(agent.env, "case", "resolve-exception", item_id, "--as", "human:ops.duty",
                        "--resolution", "handled")  # fmt: skip
        assert resolved.returncode == 0, resolved.stderr
    _pass(tmp_path, script, agent)
    assert not _records(tmp_path)  # on hold: nothing wakes

    for case_id in (blocked, empty, finished):
        resumed = tool(agent.env, "case", "resume", case_id, "--as", "human:ops.duty", "--reason", "go on")
        assert resumed.returncode == 0, resumed.stderr
    for _ in range(2):  # the second start finds nothing: one run for each resume
        done = _run_until_idle(tmp_path, script, FAKE_MODE="resume")
        assert done.returncode == 0, done.stderr
    assert sorted((r["case_id"], r["wake_reason"], r["is_error"]) for r in _records(tmp_path)) == sorted([
        (blocked, "exception_resolved", False), (empty, "new_case", False), (finished, "case_resumed", False)])
    assert not [e for case_id in (blocked, empty, finished) for e in _exceptions(agent, case_id)]
    state = json.loads((tmp_path / "data" / TENANT / "dispatcher" / "state.json").read_text(encoding="utf-8"))
    assert state["held_cases"] == []


def _step_item(adapter: Any, case_id: str) -> dict[str, Any]:
    return next(s for s in adapter.search(type="step", case_id=case_id) if s["step_id"] == "quote")
