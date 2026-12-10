"""Gateway-only tracker internals: create_approval, link_action, await_approval (XAIOS-115, T06-4a).

They are plain methods of the rules layer, not tools: no agent can call them, and the tool
contract and the MCP servers do not list them. Configuration is the repository's real one;
data lives in ``tmp_path``.
"""

from __future__ import annotations

import pytest
import yaml
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.servers import evidence as evidence_server
from aios.tracker.rules import TrackerRules
from test_tracker_rules import (
    BOSS,
    REPO,
    SALES,
    _failing_append,
    env,  # noqa: F401 - fixture
)

INTERNALS = ("create_approval", "link_action", "await_approval")
CONTRACT = yaml.safe_load((REPO / "contracts" / "tracker.tools.yaml").read_text(encoding="utf-8"))
LEASE = {"holder": SALES, "run_id": "r", "expires_at": "2099-01-01T00:00:00+00:00"}


def approve(env, step_id, action_id="A1", **overrides):  # noqa: F811
    args = {
        "action_id": action_id,
        "case_id": env.case_id,
        "step_item_id": step_id,
        "approver_role": "sales_manager",
        "payload_hash": "h1",
        "title": "Approve A1",
        "summary_md": "details",
        "run_id": "run-gw",
        **overrides,
    }
    return env.rules.create_approval(**args)


def changes(env, operation=None):  # noqa: F811
    records = env.records(kind="work_item_change")
    return [r for r in records if operation is None or r["data"]["operation"] == operation]


def step_in_progress(env, **fields):  # noqa: F811
    return env.step(status="in_progress", lease=LEASE, **fields)


def ready_for_await(env, action_id="A1"):  # noqa: F811
    step_id = step_in_progress(env)
    approval = approve(env, step_id, action_id)["item"]
    env.rules.link_action(step_id, action_id, "run-gw")
    return step_id, approval


def approvals(env):  # noqa: F811
    return env.adapter.search(type="approval")


# --- not reachable as tools --------------------------------------------------------------------
def test_internals_are_not_in_the_tool_contract():
    assert not set(INTERNALS) & set(CONTRACT["tools"])
    assert set(CONTRACT["tools"]) == {
        "get_case", "get_item", "search_items", "create_item", "claim_item", "transition_item",
        "patch_case_facts", "add_comment", "set_case_status",
    }


def test_no_registered_mcp_tool_exposes_them(env):  # noqa: F811
    server = evidence_server.create_server(tracker=env.rules)
    names = {tool.name for tool in server._tool_manager.list_tools()}
    assert names
    assert not names & set(INTERNALS)


def test_every_contract_write_tool_is_a_different_method():
    writes = {name for name, tool in CONTRACT["tools"].items() if tool["access"] == "write"}
    assert writes == {"create_item", "claim_item", "transition_item", "patch_case_facts", "add_comment", "set_case_status"}
    assert all(callable(getattr(TrackerRules, name)) for name in writes | set(INTERNALS))


def test_agent_still_cannot_create_an_approval(env):  # noqa: F811
    for actor in (SALES, BOSS):
        env.refused(
            lambda actor=actor: env.create(actor=actor, type="approval", fields={"action_id": "A1"}),
            "FORBIDDEN_TYPE",
            "type_restriction",
        )


@pytest.mark.parametrize("actor", [SALES, BOSS])
@pytest.mark.parametrize("to_status", ["approved", "rejected", "expired", "pending"])
def test_agent_still_cannot_transition_an_approval(env, actor, to_status):  # noqa: F811
    approval = approve(env, step_in_progress(env))["item"]
    env.refused(
        lambda: env.rules.transition_item(actor, "run-arg", approval["id"], to_status, approval["version"], note="x"),
        "FORBIDDEN_TYPE",
        "type_restriction",
    )


# --- create_approval ---------------------------------------------------------------------------
def test_create_approval(env):  # noqa: F811
    step_id = step_in_progress(env)
    before = len(changes(env))
    result = approve(env, step_id)
    approval = result["item"]
    assert result["created"] is True
    assert (approval["type"], approval["status"], approval["case_id"]) == ("approval", "pending", env.case_id)
    assert (approval["action_id"], approval["approver_role"], approval["payload_hash"]) == ("A1", "sales_manager", "h1")
    assert (approval["title"], approval["summary_md"], approval["process_id"]) == ("Approve A1", "details", "o2c")
    new = changes(env)[before:]
    assert len(new) == 1
    assert new[0]["data"]["operation"] == "create_approval"
    assert new[0]["data"]["action_id"] == "A1"
    assert new[0]["data"]["item_id"] == approval["id"]
    assert (new[0]["actor"]["type"], new[0]["actor"]["id"]) == ("service", "gateway")
    assert new[0]["step_id"] == "inquiry"
    assert chain.verify(env.case_id).ok


def test_create_approval_is_idempotent_on_the_action_id(env):  # noqa: F811
    step_id = step_in_progress(env)
    first = approve(env, step_id)
    count, records = len(approvals(env)), len(env.records())
    again = approve(env, step_id)
    assert again["created"] is False
    assert again["item"]["id"] == first["item"]["id"]
    assert len(approvals(env)) == count == 1
    assert len(env.records()) == records


def test_other_action_ids_get_other_approvals(env):  # noqa: F811
    step_id = step_in_progress(env)
    assert approve(env, step_id, "A1")["item"]["id"] != approve(env, step_id, "A2")["item"]["id"]
    assert len(approvals(env)) == 2


@pytest.mark.parametrize("field", ["action_id", "approver_role", "payload_hash"])
@pytest.mark.parametrize("bad", ["", "   ", None, 5])
def test_create_approval_needs_non_blank_text(env, field, bad):  # noqa: F811
    step_id = step_in_progress(env)
    records = len(env.records())
    with pytest.raises(ToolError) as caught:
        approve(env, step_id, **{field: bad})
    assert caught.value.code == "SCHEMA_VIOLATION"
    assert approvals(env) == []
    assert len(env.records()) == records


def test_create_approval_step_must_exist(env):  # noqa: F811
    with pytest.raises(ToolError) as caught:
        approve(env, "no-such-step")
    assert caught.value.code == "SCHEMA_VIOLATION"
    assert approvals(env) == []


@pytest.mark.parametrize("bad", ["", " ", None])
def test_create_approval_step_must_be_given(env, bad):  # noqa: F811
    with pytest.raises(ToolError) as caught:
        approve(env, bad)
    assert caught.value.code == "SCHEMA_VIOLATION"
    assert approvals(env) == []


def test_create_approval_step_must_belong_to_the_case(env):  # noqa: F811
    step_id = step_in_progress(env)
    other = env.case("case-2")
    with pytest.raises(ToolError) as caught:
        approve(env, step_id, case_id=other)
    assert caught.value.code == "SCHEMA_VIOLATION"
    assert approvals(env) == []


@pytest.mark.parametrize("kind", ["case", "exception", "approval"])
def test_create_approval_step_must_be_a_step(env, kind):  # noqa: F811
    if kind == "case":
        item_id = env.case_id
    else:
        item_id = env.adapter.create(kind, {"case_id": env.case_id, "process_id": "o2c"}, kind).item["id"]
    count = len(approvals(env))
    with pytest.raises(ToolError) as caught:
        approve(env, item_id)
    assert caught.value.code == "SCHEMA_VIOLATION"
    assert len(approvals(env)) == count


@pytest.mark.parametrize("field,value", [("approver_role", "finance"), ("payload_hash", "h2")])
def test_repeat_with_other_content_is_a_conflict(env, field, value):  # noqa: F811
    step_id = step_in_progress(env)
    approve(env, step_id)
    with pytest.raises(ToolError) as caught:
        approve(env, step_id, **{field: value})
    assert caught.value.code == "CONFLICT"
    assert len(approvals(env)) == 1


def test_repeat_for_another_case_is_a_conflict(env):  # noqa: F811
    approve(env, step_in_progress(env))
    other = env.case("case-2")
    other_step = env.adapter.create(
        "step", {"case_id": other, "process_id": "o2c", "step_id": "inquiry", "role": "sales", "status": "in_progress"}, "s2"
    ).item["id"]
    with pytest.raises(ToolError) as caught:
        approve(env, other_step, case_id=other)
    assert caught.value.code == "CONFLICT"
    assert len(approvals(env)) == 1


def test_create_approval_evidence_failure_keeps_the_approval_and_retry_completes(env, monkeypatch):  # noqa: F811
    step_id = step_in_progress(env)
    with monkeypatch.context() as patched:
        _failing_append(patched, OSError("disk full"))
        with pytest.raises(ToolError):
            approve(env, step_id)
    assert len(approvals(env)) == 1
    assert changes(env, "create_approval") == []
    again = approve(env, step_id)
    assert again["created"] is False
    assert len(changes(env, "create_approval")) == 1
    approve(env, step_id)
    assert len(changes(env, "create_approval")) == 1
    assert chain.verify(env.case_id).ok


# --- link_action -------------------------------------------------------------------------------
def test_link_action_appends_once(env):  # noqa: F811
    step_id = step_in_progress(env)
    assert env.adapter.get(step_id)["action_ids"] in (None, [])
    item = env.rules.link_action(step_id, "A1", "run-gw")["item"]
    assert item["action_ids"] == ["A1"]
    assert len(changes(env, "link_action")) == 1
    again = env.rules.link_action(step_id, "A1", "run-gw")["item"]
    assert again["action_ids"] == ["A1"]
    assert again["version"] == item["version"]
    assert len(changes(env, "link_action")) == 1
    assert env.rules.link_action(step_id, "A2", "run-gw")["item"]["action_ids"] == ["A1", "A2"]
    assert len(changes(env, "link_action")) == 2
    record = changes(env, "link_action")[0]
    assert record["data"]["action_id"] == "A1"
    assert record["actor"]["id"] == "gateway"
    assert chain.verify(env.case_id).ok


def test_link_action_keeps_a_concurrent_write(env, monkeypatch):  # noqa: F811
    step_id = step_in_progress(env, action_ids=["A0"])
    real = env.adapter.update
    raced = []

    def racing(item_id, fields, expected_version):
        if not raced:  # another writer links A9 after our read, before our write
            raced.append(True)
            real(item_id, {"action_ids": ["A0", "A9"]}, expected_version)
        return real(item_id, fields, expected_version)

    monkeypatch.setattr(env.adapter, "update", racing)
    item = env.rules.link_action(step_id, "A1", "run-gw")["item"]
    assert raced
    assert item["action_ids"] == ["A0", "A9", "A1"]


def test_link_action_gives_up_when_the_step_never_settles(env, monkeypatch):  # noqa: F811
    step_id = step_in_progress(env)

    def always_stale(item_id, fields, expected_version):
        raise ToolError("CONFLICT", "stale")

    monkeypatch.setattr(env.adapter, "update", always_stale)
    with pytest.raises(ToolError) as caught:
        env.rules.link_action(step_id, "A1", "run-gw")
    assert caught.value.code == "CONFLICT"
    assert changes(env, "link_action") == []


@pytest.mark.parametrize("bad", ["", "  ", None])
def test_link_action_needs_an_action_id(env, bad):  # noqa: F811
    step_id = step_in_progress(env)
    with pytest.raises(ToolError) as caught:
        env.rules.link_action(step_id, bad, "run-gw")
    assert caught.value.code == "SCHEMA_VIOLATION"
    assert changes(env, "link_action") == []


@pytest.mark.parametrize("kind", ["missing", "case", "approval"])
def test_link_action_needs_a_step(env, kind):  # noqa: F811
    item_id = {"missing": "nope", "case": env.case_id}.get(kind) or env.adapter.create(
        "approval", {"case_id": env.case_id, "process_id": "o2c"}, "ap"
    ).item["id"]
    with pytest.raises(ToolError) as caught:
        env.rules.link_action(item_id, "A1", "run-gw")
    assert caught.value.code == "SCHEMA_VIOLATION"


def test_link_action_evidence_failure_keeps_the_link_and_retry_completes(env, monkeypatch):  # noqa: F811
    step_id = step_in_progress(env)
    with monkeypatch.context() as patched:
        _failing_append(patched, OSError("disk full"))
        with pytest.raises(ToolError):
            env.rules.link_action(step_id, "A1", "run-gw")
    assert env.adapter.get(step_id)["action_ids"] == ["A1"]
    assert changes(env, "link_action") == []
    env.rules.link_action(step_id, "A1", "run-gw")
    env.rules.link_action(step_id, "A1", "run-gw")
    assert len(changes(env, "link_action")) == 1


# --- await_approval ----------------------------------------------------------------------------
def test_await_approval_moves_the_step_and_clears_the_lease(env):  # noqa: F811
    step_id, _ = ready_for_await(env)
    assert env.adapter.get(step_id)["lease"] is not None
    item = env.rules.await_approval(step_id, "A1", "run-gw")["item"]
    assert (item["status"], item["lease"]) == ("awaiting_approval", None)
    records = changes(env, "await_approval")
    assert len(records) == 1
    assert (records[0]["data"]["to_status"], records[0]["data"]["action_id"]) == ("awaiting_approval", "A1")
    again = env.rules.await_approval(step_id, "A1", "run-gw")["item"]
    assert again["version"] == item["version"]
    assert len(changes(env, "await_approval")) == 1
    assert chain.verify(env.case_id).ok


def test_the_awaiting_step_can_be_resumed_by_its_role_agent(env):  # noqa: F811
    step_id, _ = ready_for_await(env)
    item = env.rules.await_approval(step_id, "A1", "run-gw")["item"]
    resumed = env.rules.transition_item(SALES, "run-arg", step_id, "in_progress", item["version"], note="go")["item"]
    assert resumed["status"] == "in_progress"


def test_get_case_shows_the_open_approval(env):  # noqa: F811
    step_id, approval = ready_for_await(env)
    env.rules.await_approval(step_id, "A1", "run-gw")
    pending = env.adapter.search(type="approval", status=["pending"], case_id=env.case_id)
    assert [a["id"] for a in pending] == [approval["id"]]


@pytest.mark.parametrize("status", ["ready", "waiting", "blocked", "done", "cancelled"])
def test_await_approval_needs_an_in_progress_step(env, status):  # noqa: F811
    step_id = env.step(status=status, action_ids=["A1"])
    approve(env, step_id)
    before = env.snapshot()
    with pytest.raises(ToolError) as caught:
        env.rules.await_approval(step_id, "A1", "run-gw")
    assert caught.value.code == "INVALID_STATUS"
    assert env.snapshot() == before
    assert changes(env, "await_approval") == []


def test_await_approval_needs_the_action_linked(env):  # noqa: F811
    step_id = step_in_progress(env, action_ids=["A0"])
    approve(env, step_id, "A1")
    before = env.snapshot()
    with pytest.raises(ToolError) as caught:
        env.rules.await_approval(step_id, "A1", "run-gw")
    assert caught.value.code == "INVALID_STATUS"
    assert env.snapshot() == before


def test_await_approval_needs_a_pending_approval(env):  # noqa: F811
    step_id = step_in_progress(env, action_ids=["A1"])
    before = env.snapshot()
    with pytest.raises(ToolError) as caught:
        env.rules.await_approval(step_id, "A1", "run-gw")
    assert caught.value.code == "INVALID_STATUS"
    assert env.snapshot() == before


@pytest.mark.parametrize("decided", ["approved", "rejected", "expired"])
def test_await_approval_refuses_a_decided_approval(env, decided):  # noqa: F811
    step_id, approval = ready_for_await(env)
    env.adapter.transition(approval["id"], decided, approval["version"])
    with pytest.raises(ToolError) as caught:
        env.rules.await_approval(step_id, "A1", "run-gw")
    assert caught.value.code == "INVALID_STATUS"
    assert env.adapter.get(step_id)["status"] == "in_progress"


def test_await_approval_needs_this_actions_approval_in_this_case(env):  # noqa: F811
    step_id = step_in_progress(env, action_ids=["A1"])
    approve(env, step_in_progress_other(env), "A2")
    with pytest.raises(ToolError) as caught:
        env.rules.await_approval(step_id, "A1", "run-gw")
    assert caught.value.code == "INVALID_STATUS"


def step_in_progress_other(env):  # noqa: F811
    return env.adapter.create(
        "step",
        {"case_id": env.case_id, "process_id": "o2c", "step_id": "quotation", "role": "sales", "status": "in_progress"},
        "other-step",
    ).item["id"]


@pytest.mark.parametrize("bad", ["", None])
def test_await_approval_validates_input(env, bad):  # noqa: F811
    step_id, _ = ready_for_await(env)
    for args in ((step_id, bad), (bad, "A1")):
        with pytest.raises(ToolError) as caught:
            env.rules.await_approval(*args, "run-gw")
        assert caught.value.code == "SCHEMA_VIOLATION"
    assert env.adapter.get(step_id)["status"] == "in_progress"


def test_await_approval_rereads_after_a_concurrent_write(env, monkeypatch):  # noqa: F811
    step_id, _ = ready_for_await(env)
    real = env.adapter.transition
    raced = []

    def racing(item_id, to_status, expected_version, fields=None):
        if not raced:
            raced.append(True)
            env.adapter.update(item_id, {"summary_md": "touched"}, expected_version)
        return real(item_id, to_status, expected_version, fields)

    monkeypatch.setattr(env.adapter, "transition", racing)
    item = env.rules.await_approval(step_id, "A1", "run-gw")["item"]
    assert (item["status"], item["summary_md"]) == ("awaiting_approval", "touched")


def test_await_approval_evidence_failure_keeps_the_move_and_retry_completes(env, monkeypatch):  # noqa: F811
    step_id, _ = ready_for_await(env)
    with monkeypatch.context() as patched:
        _failing_append(patched, OSError("disk full"))
        with pytest.raises(ToolError):
            env.rules.await_approval(step_id, "A1", "run-gw")
    assert env.adapter.get(step_id)["status"] == "awaiting_approval"
    assert changes(env, "await_approval") == []
    env.rules.await_approval(step_id, "A1", "run-gw")
    env.rules.await_approval(step_id, "A1", "run-gw")
    assert len(changes(env, "await_approval")) == 1
