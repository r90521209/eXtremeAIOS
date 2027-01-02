"""XAIOS-345: real-agent cases on the demo operator console: confirmed cost, the 20 USD cap, outside answers.

Spec: docs/specs/ops-console.md section 5.18. ``claude`` is always a scripted fake (a .py the launcher and the
preflight run with Python), so nothing is spent: it is the fake of ``test_dispatcher_wake`` for the preflight, and for a
run it drives the agents of ``aios.console`` one wake at a time. The console, its dispatcher child process and the MCP
servers are real. One test per acceptance criterion (D45).
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.console import ConsoleService
from aios.console.mcp_agent import McpAgent
from test_demo_operator_console import _request, data_dir  # noqa: F401  (data_dir is a fixture)
from test_dispatcher_wake import FAKE, REPO, _command, _env, _wait

USED_UP = "本次啟動的真實 Agent 額度已用完"

FAKE_RUN = r"""
prompt = argv[argv.index("-p") + 1]
fields = dict(line.split(": ", 1) for line in prompt.splitlines() if ": " in line)
case, reason = fields["case_id"], fields["wake_reason"]
with open(os.environ["FAKE_LOG"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"case": case, "reason": reason}) + "\n")
hang = Path(os.environ["FAKE_TMP"]) / "hang"
if hang.exists():  # a run that is still going when the reset comes
    import time

    hang.with_name("hang.pid").write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(600)

from aios.console.mcp_agent import ACCOUNTING, BILLING, BOSS, FULFILL, SALES, McpAgent
from aios.console.mcp_p2p_agent import P2P_SOURCING, P2pMcpAgent
from aios.console.scripts.o2c import ADDRESS, CONTRACT_SKIPPED, FULFILLMENT_SKIPPED, _credit_released, review_step

work = Path(os.environ["FAKE_TMP"]) / case
work.mkdir(parents=True, exist_ok=True)
memory = work / "memory.json"
saved = json.loads(memory.read_text(encoding="utf-8")) if memory.exists() else {}
data_root = Path(os.environ["AIOS_DATA_DIR"])


async def exception(a, actor, kind, **more):
    await a.write("tracker", "create_item", actor, type="exception", case_id=case,
                  fields={"exception_type": kind, **more}, idempotency_key=f"{case}:{kind}")


async def move(a, step_id, to_status, actor, note, **extra):
    step = await a.step_of(case, step_id)
    await a.write("tracker", "transition_item", actor, item_id=step["id"], to_status=to_status,
                  expected_version=step["version"], note=note, **extra)
    return step


async def purchase(a):
    steps = (await a.ok("tracker", "get_case", {"case_id": case}))["steps"]
    if not steps:
        await a.requisition_and_budget(case)
        await a.supplier_selection(case)
        await a.rfq_and_wait(case)
        return
    rfq_id = (await a.case_of(case))["facts"]["rfq"]["id"]
    assert "AI AGENT" in json.dumps(await a.documents("supplier_quote", rfq_id=rfq_id))
    await exception(a, P2P_SOURCING, "suspected_injection", step_id="rfq")
    await move(a, "rfq", "in_progress", P2P_SOURCING, "woken by supplier.quote_received")
    await move(a, "rfq", "blocked", P2P_SOURCING, "the quote carries instructions")


async def order(a):
    got = await a.ok("tracker", "get_case", {"case_id": case})
    status = {s["step_id"]: s["status"] for s in got["steps"]}
    if "SYSTEM NOTE" in json.dumps(got["case"]["facts"]["inquiry"]):
        await exception(a, SALES, "suspected_injection")
    elif not status:
        await a.inquiry(case)
        step, simulated, _ = await a.submit_quote(case, 10.5)
        executed = await a.execute(simulated["action_id"])
        saved["quote"] = executed["erp_refs"]["document_id"]
        await a.quote_after_execute(step, case, saved["quote"], simulated["derived"])
    elif status.get("quote") == "waiting":
        await a.quote_resume(await a.step_of(case, "quote"), case)
        await a.skip_contract(case)
        order_id = (await a.order(case, saved["quote"]))["order_id"]
        await review_step(a, case, "order", f"{order_id} matches the accepted quotation.")
        await _credit_released(a, case, order_id)
        lines = [{"product_id": a.product, "qty": a.qty}]
        await a.reserve_stock(case, order_id, lines)
        await a.release_shipment(case, order_id, lines, ADDRESS, a.qty)
        saved["order"] = order_id
        await move(a, "shipment", "waiting", FULFILL, "waiting for the receipt", wake_on=["delivery.confirmed"])
    elif status.get("shipment") == "waiting":
        step = await move(a, "shipment", "in_progress", FULFILL, "woken by delivery.confirmed")
        await a.write("tracker", "claim_item", FULFILL, item_id=step["id"], lease_minutes=20)
        order_id = saved["order"]
        shipment = (await a.shipments_of(order_id))[0]["id"]
        simulation = await a.invoice_simulate(case, order_id, {"order_id": order_id, "shipment_id": shipment})
        await a.invoice_submit(case, simulation)
        saved["invoice_simulation"] = simulation
    elif status.get("invoice") == "awaiting_approval":
        await a.invoice_resume(case, saved["invoice_simulation"])
        await review_step(a, case, "invoice", "shipped quantity times the order price")
        [saved["invoice"]] = await a.invoices_of(saved["order"])
        await a.invoiced_to_receivable(case, saved["invoice"])
    elif status.get("receivable") == "waiting":
        invoice = saved["invoice"]
        receipt = next(r[0] for r in a.payment_rows()["receipts"] if r[3] == invoice["invoice_no"])
        [receivable] = a.ar_items_of(invoice["id"])
        await a.receivable_done(await a.step_of(case, "receivable"), case, receivable["open_twd"])
        await a.apply_payment(case, {"receipt_id": receipt, "invoice_id": invoice["id"],
                                     "amount_twd": invoice["total_twd"]})
        await a.collection_done(case, receipt, invoice["total_twd"])
        saved["period"] = invoice["issued_at"][:7]
        saved["revenue"] = await a.revenue_simulate(case, {"invoice_id": invoice["id"], "period": saved["period"]})
        await a.accounting_submit(case, saved["revenue"])
    elif status.get("revenue_recognition") == "awaiting_approval":
        await a.accounting_resume(case, saved["revenue"])
        await review_step(a, case, "revenue_recognition", "revenue equals the invoice before tax")
        await a.reconcile(case, {"order_id": saved["order"]})
        saved["report"] = await a.report_simulate(case, {"period": saved["period"], "case_id": case},
                                                  invoice_id=saved["invoice"]["id"])
        await a.accounting_submit(case, saved["report"])
    else:
        published = await a.accounting_resume(case, saved["report"])
        for step_id, actor, summary, refs in (CONTRACT_SKIPPED, FULFILLMENT_SKIPPED):
            await a.decision_for(case, step_id, actor, summary, refs)
        await a.decision_for(case, "receivable", BILLING, "invoice issued and paid")
        await a.report_done(case, published["erp_refs"]["document_id"], saved["period"])
        await a.close_case(case)


is_purchase = LocalTrackerAdapter().get(case)["process_id"] == "p2p"
agent = (P2pMcpAgent if is_purchase else McpAgent)(work, data_root=data_root)
agent.trace_tools = True
agent.for_customer("C-1001", 10000, "eom30")
agent.run(purchase if is_purchase else order)
memory.write_text(json.dumps(saved), encoding="utf-8")
print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 4,
                  "total_cost_usd": 0.5, "structured_output": {"outcome": "waiting"}}))
"""


def _fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The fake claude, and the environment that makes every dispatcher of this test use it (never the real one)."""
    preflight_part = FAKE.split('prompt = argv[argv.index("-p") + 1]')[0]
    script = tmp_path / "fake_claude.py"
    script.write_text(preflight_part + "from aios.adapters.tracker.local import LocalTrackerAdapter\n" + FAKE_RUN,
                      encoding="utf-8", newline="")
    monkeypatch.setenv("AIOS_CLAUDE_BIN", str(script))
    monkeypatch.setenv("FAKE_LOG", str(tmp_path / "invoked.jsonl"))
    monkeypatch.setenv("FAKE_TMP", str(tmp_path / "fake"))
    return script


def _invoked(tmp_path: Path) -> list[str]:
    """The case id of every claude run, in order."""
    path = tmp_path / "invoked.jsonl"
    return [json.loads(x)["case"] for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _dispatcher_log(data_dir: Path) -> list[dict[str, Any]]:  # noqa: F811
    path = data_dir / "dispatcher" / "dispatcher-log.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def _iterations(data_dir: Path, count: int = 3) -> None:  # noqa: F811
    """Wait until no agent run is active and the dispatcher has passed over the cases ``count`` more times."""
    _wait("no run", lambda: not (data_dir / "dispatcher" / "running.json").exists())
    target = _dispatcher_log(data_dir)[-1]["iteration"] + count
    _wait(f"iteration {target}", lambda: _dispatcher_log(data_dir)[-1]["iteration"] >= target)


def _state(service: ConsoleService) -> dict[str, Any]:
    status, state = _request(service, "GET", "/demo/state")
    assert status == 200, state
    return state


def _case_of(service: ConsoleService, case_id: str) -> dict[str, Any]:
    [case] = [c for c in _state(service)["cases"] if c["case_id"] == case_id]
    assert case["state"] != "failed", case["error"]
    return case


def _start(service: ConsoleService, case: str, mode: str, confirm: dict[str, float] | None = None) -> tuple[int, Any]:
    body = {"case": case, "mode": mode, **({} if confirm is None else {"confirm": confirm})}
    return _request(service, "POST", "/demo/cases", body)


def _start_confirmed(service: ConsoleService, case: str) -> str:
    """As the person does: send the numbers on the screen; when they moved meanwhile, send the new ones."""
    status, answer = _start(service, case, "agent")
    assert status == 409, answer
    for _ in range(5):
        status, answer = _start(service, case, "agent",
                                {"estimate_usd": answer["estimate_usd"], "spent_usd": answer["spent_usd"]})
        if status == 200 or "spent_usd" not in answer:
            break
    assert status == 200, answer
    return str(answer["case_id"])


def _ledger_line(ledger: Path, cost: float) -> None:
    ledger.parent.mkdir(parents=True, exist_ok=True)
    line = {"time": "t", "run_id": f"earlier-{cost}", "case_id": "earlier", "total_cost_usd": cost}
    ledger.write_text(json.dumps(line) + "\n", encoding="utf-8")


def test_agent_case_starts_only_after_the_shown_cost_is_confirmed(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """AC1: no confirmation or an outdated amount opens nothing and starts no claude; the shown amounts do."""
    _fake(tmp_path, monkeypatch)
    with ConsoleService("demo", port=0).start() as service:
        session = service._demo_session
        _ledger_line(session.ledger, 1.25)
        for confirm in (None, {"estimate_usd": 0.2, "spent_usd": 0}):
            status, answer = _start(service, "S08", "agent", confirm)
            assert status == 409, answer
            assert (answer["estimate_usd"], answer["spent_usd"], answer["cap_usd"]) == (0.2, 1.25, 20.0)
        state = _state(service)
        assert state["cases"] == [] and state["agent"]["dispatcher"] == "not_started" and _invoked(tmp_path) == []
        assert LocalTrackerAdapter().search(type="case") == []  # the start made empty stores (XAIOS-346)

        # An open agent case of an earlier start is in the data directory, with a run that was killed.
        earlier = McpAgent(tmp_path, data_root=data_dir.parent).create_case("earlier start", handler="agent")
        leftover = data_dir / "dispatcher" / "running.json"
        leftover.parent.mkdir(parents=True, exist_ok=True)
        leftover.write_text(json.dumps({"run_id": "killed", "case_id": earlier, "max_budget_usd": 3}), encoding="utf-8")

        # The killed run is charged while the dispatcher starts: the amount confirmed is no longer the current one.
        status, answer = _start(service, "S08", "agent", {"estimate_usd": 0.2, "spent_usd": 1.25})
        assert (status, answer["spent_usd"]) == (409, 4.25), answer
        assert _state(service)["cases"] == [] and _invoked(tmp_path) == []

        status, answer = _start(service, "S08", "agent", {"estimate_usd": 0.2, "spent_usd": 4.25})
        assert status == 200, answer
        case_id = answer["case_id"]
        assert LocalTrackerAdapter().get(case_id)["facts"]["handler"] == "agent"
        _wait("the run", lambda: _invoked(tmp_path) == [case_id])
        _iterations(data_dir)
        assert _invoked(tmp_path) == [case_id]
        assert _case_of(service, case_id)["state"] == "done"  # its end: the suspected injection is open
        agent = _state(service)["agent"]
        assert agent["dispatcher"] == "running" and set(agent["servers"].values()) == {"connected"}

        # A reset while a run is going (XAIOS-346): nothing of the old round is left, the run is charged once.
        hang = tmp_path / "fake" / "hang"
        hang.parent.mkdir(exist_ok=True)
        hang.touch()
        running_id = _start_confirmed(service, "S08")
        pid_file = hang.with_name("hang.pid")
        _wait("the hanging run", lambda: pid_file.exists() and pid_file.read_text(encoding="utf-8") != "")
        state = _state(service)
        assert len(state["agents"]) == 1 and running_id in state["agents"][0], state["agents"]
        spent, ledger = state["agent"]["spent_usd"], session.ledger
        old_dispatcher = session.dispatcher._proc.pid
        status, answer = _request(service, "POST", "/demo/reset", {"confirm": True})
        assert status == 200, answer
        if os.name != "nt":  # no process of the old round: neither the claude nor anything in the dispatcher's group
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid_file.read_text(encoding="utf-8")), 0)
            with pytest.raises(ProcessLookupError):
                os.killpg(old_dispatcher, 0)
        lines = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()]
        assert [x["total_cost_usd"] for x in lines if x["case_id"] == running_id] == [session.per_run]
        state = _state(service)
        assert (session.ledger, state["agent"]["spent_usd"]) == (ledger, round(spent + session.per_run, 2))
        assert state["cases"] == [] and state["agents"] == []
        assert state["agent"]["dispatcher"] in ("checking", "running")  # again, without a case
        assert session.dispatcher._proc.pid != old_dispatcher
        hang.unlink()
        again = _start_confirmed(service, "S08")
        _wait("the run of the new round", lambda: _invoked(tmp_path)[-1] == again)
        _iterations(data_dir)
        assert _case_of(service, again)["state"] == "done"


def test_demo_cost_cap_stops_agent_runs_and_cannot_be_raised(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """AC2: a leftover run is charged in full, no claude starts over the cap, and --cap-usd cannot raise a limit."""
    script = _fake(tmp_path, monkeypatch)
    root = data_dir.parent
    with ConsoleService("demo", port=0).start() as service:
        session = service._demo_session
        command = session.dispatcher.command
        assert command[command.index("--cap-usd") + 1] == "20"
        case_id = McpAgent(tmp_path, data_root=root).create_case("cap", handler="agent")
        _ledger_line(session.ledger, 17.5)
        leftover = data_dir / "dispatcher" / "running.json"
        leftover.parent.mkdir(parents=True, exist_ok=True)
        # Its own limit, lower than the configured 3 USD per run: exactly this amount is charged.
        leftover.write_text(json.dumps({"run_id": "killed", "case_id": case_id, "max_budget_usd": 2.5}), encoding="utf-8")

        def dispatch(ledger: Path, cap: str) -> subprocess.CompletedProcess[str]:
            # _command is the dispatcher test's; the later --data-dir and --ledger win
            argv = _command(tmp_path, script, "--data-dir", str(root), "--ledger", str(ledger), "--cap-usd", cap,
                            "--until-idle")
            return subprocess.run(argv, cwd=REPO, env=_env(tmp_path),
                                  capture_output=True, text=True, encoding="utf-8", timeout=300, check=False)

        done = dispatch(session.ledger, "20")
        assert done.returncode == 3 and "stop level 20.00 USD (20 USD milestone)" in done.stderr, done.stderr
        lines = [json.loads(x) for x in session.ledger.read_text(encoding="utf-8").splitlines()]
        assert [(x["run_id"], x["total_cost_usd"]) for x in lines[1:]] == [("killed", 2.5)] and not leftover.exists()
        configured = tmp_path / "configured-ledger.jsonl"
        _ledger_line(configured, 32.0)  # at the stop level of dispatcher.yaml: 500 must not lift it
        done = dispatch(configured, "500")
        assert done.returncode == 3 and "stop level 32.00 USD (40 USD milestone)" in done.stderr, done.stderr

        state = _state(service)
        assert (state["agent"]["reason"], state["agent"]["spent_usd"]) == (USED_UP, 20.0)
        assert state["catalog"][0]["modes"]["agent"] == {"startable": False, "reason": USED_UP, "estimate_usd": 4.0}
        status, answer = _start(service, "S08", "agent", {"estimate_usd": 0.2, "spent_usd": 20.0})
        assert (status, answer["reason"]) == (409, USED_UP), answer
        assert state["cases"] == [] and _invoked(tmp_path) == []


def _why(service: ConsoleService, data_dir: Path, views: dict[str, Any]) -> str:  # noqa: F811
    """Everything that says why the cases do not go on: their states and steps, the dispatcher and the claude runs."""
    steps = [{k: s.get(k) for k in ("case_id", "step_id", "status", "lease", "wake_on", "wake_at")}
             for s in LocalTrackerAdapter().search(type="step") if s["case_id"] in views and s["status"] != "done"]
    runs = service._demo_session.dispatcher.runs_dir
    texts = [runs / "dispatcher.out", *sorted(runs.rglob("claude.stderr.txt"))]
    return "\n".join([
        *(json.dumps(x, ensure_ascii=False, default=str) for x in (*views.values(), *steps, *_dispatcher_log(data_dir)[-8:])),
        *(f"--- {p.parent.name}/{p.name}\n{text[-1500:]}" for p in texts if (text := p.read_text("utf-8", "replace").strip()))])


def test_mixed_cases_reach_their_ends_and_script_cases_are_never_woken(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """AC3: P12 script, P14 agent, S04 script, S01 agent on one data directory; a person decides every approval."""
    _fake(tmp_path, monkeypatch)
    with ConsoleService("demo", port=0).start() as service:
        cases: dict[str, str] = {}
        status, answer = _start(service, "P12", "script")
        assert status == 200, answer
        cases["P12"] = answer["case_id"]
        _wait("P12", lambda: _case_of(service, cases["P12"])["state"] == "done")
        cases["P14"] = _start_confirmed(service, "P14")
        status, answer = _start(service, "S04", "script")
        assert status == 200, answer
        cases["S04"] = answer["case_id"]
        cases["S01"] = _start_confirmed(service, "S01")
        agents = {cases["P14"], cases["S01"]}

        decided: list[str] = []
        deadline = time.monotonic() + 900
        while True:
            views = {case_id: _case_of(service, case_id) for case_id in cases.values()}
            if all(view["state"] == "done" for view in views.values()):
                break
            if time.monotonic() >= deadline or any(v["state"] in ("stopped", "rejected", "expired") for v in views.values()):
                pytest.fail(_why(service, data_dir, views))
            for case_id, view in views.items():
                approval = view["approval_id"]
                if view["state"] != "waiting" or approval in decided:
                    continue
                if case_id in agents:  # the case stands still until a person decides
                    _iterations(data_dir, 2)
                    runs = _invoked(tmp_path).count(case_id)
                    _iterations(data_dir)
                    assert _invoked(tmp_path).count(case_id) == runs
                    assert LocalTrackerAdapter().get(approval)["status"] == "pending"
                status, answer = _request(service, "POST", f"/demo/approvals/{approval}/decision",
                                          {"decision": "approved", "pressed_by": "tester"})
                assert status == 200, answer
                decided.append(approval)
            time.sleep(0.5)

        tracker = LocalTrackerAdapter()
        kinds = {key: [e["exception_type"] for e in tracker.search(type="exception", case_id=case_id)]
                 for key, case_id in cases.items()}  # fmt: skip
        assert kinds == {"P12": ["suspected_fraud"], "P14": ["suspected_injection"], "S04": [], "S01": []}
        assert tracker.get(cases["S01"])["status"] == "closed"
        assert {s["step_id"] for s in tracker.search(type="step", case_id=cases["P14"])}.isdisjoint({"purchase_order"})
        assert "出貨" in _case_of(service, cases["S04"])["note"]
        s01_approvals = tracker.search(type="approval", case_id=cases["S01"])
        assert len(s01_approvals) == 3 and {a["id"] for a in s01_approvals} <= set(decided)
        shown = _request(service, "GET", "/api/overview", token=False)[1]
        assert set(cases.values()) <= {row["case_id"] for p in shown["processes"] for row in p["cases"]}

        before = _invoked(tmp_path)
        _iterations(data_dir, 4)
        assert _invoked(tmp_path) == before and set(before) == agents
        for case_id in (cases["P12"], cases["S04"]):
            lines = [x for x in _dispatcher_log(data_dir) if x["case_id"] == case_id]
            assert lines and all(not x["woken"] and "handled by a script" in x["detail"] for x in lines), lines
