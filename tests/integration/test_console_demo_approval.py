"""XAIOS-325: approve and reject on the demo screen, through the code of ``python -m aios.tools.approve``.

Spec: docs/specs/ops-console.md sections 5.6 and 5.12. Real HTTP with the demo token, port 0, temporary data
directories. One test per acceptance criterion.
"""

from __future__ import annotations

import http.client
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import context
from aios.common.context import REPO_ROOT
from aios.console import ConsoleService, ConsoleStartError
from aios.console.demo_actions import approval_decision_handler
from aios.console.mcp_agent import TENANT, McpAgent, tool
from aios.console.script_mode import CaseStatus, ScriptRunner
from aios.console.scripts import SCRIPTS
from fake_agent import FakeAgent

STAGE_TIMEOUT = 420  # seconds a case may need to reach its next approval point or its end
HOLDER = "human:credit.mgr"  # the user of ``human_users`` with the role credit_manager
REASON = "客戶逾期未清"


@pytest.fixture
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """The process runs on its own data directory, as the demo console does."""
    root = tmp_path / "data"
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(root))
    monkeypatch.setenv("AIOS_MODE", "build")
    context._reset_for_tests()
    yield root
    context._reset_for_tests()


def _request(service: ConsoleService, method: str, path: str, body: Any = None) -> tuple[int, dict[str, Any]]:
    headers = {"X-Demo-Token": service.demo_token} if service.demo_token else {}
    connection = http.client.HTTPConnection("127.0.0.1", service.port, timeout=30)
    try:
        connection.request(method, path, body=None if body is None else json.dumps(body).encode("utf-8"), headers=headers)
        response = connection.getresponse()
        return response.status, json.loads(response.read())
    finally:
        connection.close()


def _decide(service: ConsoleService, approval_id: str, **body: Any) -> tuple[int, dict[str, Any]]:
    return _request(service, "POST", f"/demo/approvals/{approval_id}/decision", body)


def _until(runner: ScriptRunner, case_id: str, states: tuple[str, ...], service: ConsoleService | None = None) -> CaseStatus:
    """Wait until the case is in one of ``states``; with ``service``, the overview answers all the while."""
    deadline = time.monotonic() + STAGE_TIMEOUT
    while time.monotonic() < deadline:
        if service is not None:
            assert _request(service, "GET", "/api/overview")[0] == 200
        status = runner.status(case_id)
        assert status.state != "failed", status.error
        if status.state in states:
            return status
        time.sleep(0.2)
    raise AssertionError(f"{case_id} did not reach {states}: {runner.status(case_id)}")


def _s04_waiting(tmp_path: Path, data_root: Path, request: pytest.FixtureRequest) -> tuple[ScriptRunner, str, str]:
    """A scripted S04 case stopped at the credit manager's approval: the runner, the case and the approval id."""
    runner = ScriptRunner(data_root, tmp_path / "logs", SCRIPTS)
    request.addfinalizer(runner.close)
    case_id = runner.start("S04")
    status = _until(runner, case_id, ("waiting",))
    assert status.approval_id is not None
    return runner, case_id, status.approval_id


def _two_pending_approvals(tmp_path: Path) -> tuple[FakeAgent, list[str]]:
    """Two quotes that each wait for the sales manager, in one data directory."""
    agent = FakeAgent(tmp_path)
    agent.reset_erp()
    cases = [agent.create_case(f"screen approval {n}") for n in (1, 2)]

    async def script(a: FakeAgent) -> list[str]:
        return [(await a.pending_quote(case_id, 10.2))["approval"]["id"] for case_id in cases]

    return agent, agent.run(script)


def _pressed(data_root: Path) -> Path:
    return data_root / TENANT / "demo" / "pressed.jsonl"


def test_screen_approve_continues_the_case_and_records_holder_and_presser(
    tmp_path: Path, data_root: Path, request: pytest.FixtureRequest
) -> None:
    ScriptRunner(data_root, tmp_path / "logs", SCRIPTS).prepare()
    before = context.get_context()
    with ConsoleService("demo", port=0).start() as service:
        runner, case_id, approval_id = _s04_waiting(tmp_path, data_root, request)
        status, answer = _decide(service, approval_id, decision="approved", pressed_by="demo-person-a")
        assert status == 200 and answer == {"item_id": approval_id, "status": "approved", "decided_by": HOLDER}
        _until(runner, case_id, ("done",), service)
    assert context.get_context() is before  # the script in this process never changed the context
    assert LocalTrackerAdapter().get(approval_id)["decided_by"] == HOLDER
    [line] = _pressed(data_root).read_text(encoding="utf-8").splitlines()
    record = json.loads(line)
    assert record.pop("at")
    assert record == {"item_id": approval_id, "decision": "approved", "decided_by": HOLDER, "pressed_by": "demo-person-a"}
    [shipment] = [s for s in LocalTrackerAdapter().search(type="step", case_id=case_id) if s["step_id"] == "shipment"]
    assert shipment["action_ids"]  # the case went on to the shipment


def test_screen_reject_reason_is_readable_by_the_agent(
    tmp_path: Path, data_root: Path, request: pytest.FixtureRequest
) -> None:
    ScriptRunner(data_root, tmp_path / "logs", SCRIPTS).prepare()
    with ConsoleService("demo", port=0).start() as service:
        runner, case_id, approval_id = _s04_waiting(tmp_path, data_root, request)
        status, _ = _decide(service, approval_id, decision="rejected", note=REASON, pressed_by="demo-person-a")
        assert status == 200
        _until(runner, case_id, ("rejected",))
    approval = LocalTrackerAdapter().get(approval_id)
    assert (approval["status"], approval["decision_note"]) == ("rejected", REASON)

    (tmp_path / "reader").mkdir()
    reader = McpAgent(tmp_path / "reader", data_root=data_root)

    async def read(a: McpAgent) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        [step] = [s for s in case["steps"] if s["step_id"] == "credit_check"]
        assert step["status"] == "blocked"
        return case, (await a.ok("tracker", "get_item", {"item_id": step["id"]}))["comments"]

    case, step_notes = reader.run(read)
    assert (approval_id, HOLDER, REASON) in [(c["item_id"], c["author"], c["body"]) for c in case["recent_human_comments"]]
    assert REASON in step_notes[-1]["body"]
    assert [e["exception_type"] for e in case["open_exceptions"]] == ["credit_rejected"]
    assert case["case"]["status"] == "on_hold"


def test_screen_refusals_equal_the_cli_and_leave_data_unchanged(tmp_path: Path, data_root: Path) -> None:
    agent, (decided, pending) = _two_pending_approvals(tmp_path)
    agent.approve(decided)
    before = agent.snapshot()

    def cli_reason(approval_id: str, decider: str) -> str:
        done = tool(agent.env, "approve", approval_id, "--as", decider, "--decision", "rejected", "--note", REASON)
        assert done.returncode == 1, done.stderr
        return done.stderr.strip().splitlines()[-1].removeprefix("error: ")  # after the config warnings

    # A decider named by the request must not be read.
    named = {"decided_by": "human:sales.mgr", "decider": "human:sales.mgr", "as": "human:sales.mgr"}
    body = {"decision": "rejected", "note": REASON, "pressed_by": "demo-person-a", **named}
    with ConsoleService("demo", port=0).start() as service:
        status, answer = _decide(service, decided, **body)
        assert (status, answer["reason"]) == (409, cli_reason(decided, "human:sales.mgr"))
        service.register_demo_handler(
            "approval_decision", approval_decision_handler(service, holder_of=lambda role: "o2c-sales")
        )
        status, answer = _decide(service, pending, **body)
        assert (status, answer["reason"]) == (409, cli_reason(pending, "o2c-sales"))
    assert agent.snapshot() == before
    assert not _pressed(data_root).exists()


def test_outside_local_demo_the_screen_approval_does_nothing(
    tmp_path: Path, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent, (pending, _) = _two_pending_approvals(tmp_path)
    before = agent.snapshot()
    body = {"decision": "approved", "pressed_by": "demo-person-a"}
    with ConsoleService("normal", port=0, readonly_selfcheck=False).start() as normal:
        assert _decide(normal, pending, **body)[0] == 404
    with ConsoleService("demo", port=0, peer_of=lambda handler: "192.0.2.1").start() as stranger:
        assert _decide(stranger, pending, **body)[0] == 403
    assert LocalTrackerAdapter().get(pending)["status"] == "pending"
    assert agent.snapshot() == before
    assert not _pressed(data_root).exists()

    # Demo mode does not start on the repository's runtime data, and creates nothing there.
    inside_var = REPO_ROOT / "var" / f"refused-{tmp_path.name}"
    monkeypatch.setenv("AIOS_DATA_DIR", str(inside_var))
    context._reset_for_tests()
    with pytest.raises(ConsoleStartError):
        ConsoleService("demo", port=0)
    assert not inside_var.exists()
