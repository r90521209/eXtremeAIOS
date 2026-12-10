"""Independent tests for XAIOS-121 / D42: no agent moves a step to awaiting_approval via transition_item.

Only ``TrackerRules.await_approval`` (the gateway internal path) may. Data lives in ``tmp_path``.
Note: the gateway-side caller ``hold_step`` does not exist in this tree, so the gateway path is
tested through ``await_approval`` itself.
"""

from __future__ import annotations

import pytest
import yaml
from aios.common.errors import ToolError
from test_tracker_rules import (
    BOSS,
    REPO,
    SALES,
    env,  # noqa: F401 - fixture
)

CONTRACT = yaml.safe_load((REPO / "contracts" / "tracker.tools.yaml").read_text(encoding="utf-8"))
STEP_STATUSES = CONTRACT["model"]["statuses"]["step"]
LEASE = {"holder": SALES, "run_id": "r", "expires_at": "2099-01-01T00:00:00+00:00"}
ROLE_AGENTS = [
    "o2c-sales", "o2c-credit", "o2c-fulfillment", "o2c-billing", "o2c-cash", "o2c-accounting",
    "p2p-requisition", "p2p-sourcing", "p2p-receiving", "p2p-payables", "p2p-treasury",
]
MOVERS = [*ROLE_AGENTS, "o2c-orchestrator", "p2p-orchestrator", "r2r-orchestrator", "assurance-verifier"]
VARIANTS = ["Awaiting_Approval", " awaiting_approval", "awaiting_approval ", "AWAITING_APPROVAL", "awaiting-approval"]


@pytest.fixture
def t(env):  # noqa: F811
    return env


def approve(t, step_id, action_id="A1"):
    t.rules.create_approval(
        action_id=action_id, case_id=t.case_id, step_item_id=step_id, approver_role="sales_manager",
        payload_hash="h1", title="Approve", summary_md="x", run_id="run-gw",
    )
    t.rules.link_action(step_id, action_id, "run-gw")


def held_step(t, *, linked=True):
    step_id = t.step(status="in_progress", lease=LEASE)
    if linked:
        approve(t, step_id)
    return step_id


def state(t):
    return t.adapter.search(), len(t.records(kind="work_item_change"))


def attempt(t, actor, item_id, to="awaiting_approval", version=None, **extra):
    version = t.adapter.get(item_id)["version"] if version is None else version
    return t.rules.transition_item(actor, "run-arg", item_id, to, version, note="n", **extra)


def awaiting(t):
    return [i for i in t.adapter.search() if i["status"] == "awaiting_approval"]


def assert_refused(t, actor, item_id, to="awaiting_approval", version=None):
    before = state(t)
    already = len(awaiting(t))
    with pytest.raises(ToolError):
        attempt(t, actor, item_id, to, version)
    assert state(t) == before
    assert len(awaiting(t)) == already


# --- every mover is refused, with or without action / approval ---------------------------------
@pytest.mark.parametrize("actor", MOVERS)
@pytest.mark.parametrize("linked", [True, False])
def test_every_mover_is_refused(t, actor, linked):
    step_id = held_step(t, linked=linked)
    assert_refused(t, actor, step_id)
    assert t.adapter.get(step_id)["status"] == "in_progress"


def test_refusal_is_forbidden_type_on_the_actor_rule(t):
    step_id = held_step(t)
    with pytest.raises(ToolError) as caught:
        attempt(t, SALES, step_id)
    assert caught.value.code == "FORBIDDEN_TYPE"
    guard = [r for r in t.records() if r["kind"] == "guard_denial"]
    assert guard[-1]["data"]["rule"] == "actor"
    assert guard[-1]["data"]["tool"] == "transition_item"


@pytest.mark.parametrize("source", STEP_STATUSES)
def test_every_source_status_is_refused(t, source):
    step_id = t.step(status=source, lease=LEASE if source == "in_progress" else None)
    assert_refused(t, SALES, step_id)
    assert_refused(t, BOSS, step_id)
    assert t.adapter.get(step_id)["status"] == source


def test_wrong_version_is_refused_without_change(t):
    assert_refused(t, SALES, held_step(t), version=999)


def test_missing_lease_is_refused(t):
    assert_refused(t, SALES, t.step(status="in_progress"))


def test_unknown_item_is_refused(t):
    with pytest.raises(ToolError):
        attempt(t, SALES, "no-such-item", version=1)
    assert not awaiting(t)


def test_non_step_items_are_refused(t):
    step_id = held_step(t)
    approval = t.adapter.search(type="approval")[0]
    assert_refused(t, SALES, approval["id"])
    assert_refused(t, BOSS, t.case_id)
    assert t.adapter.get(step_id)["status"] == "in_progress"


def test_stranger_is_refused(t):
    assert_refused(t, "stranger", held_step(t))


@pytest.mark.parametrize("to", VARIANTS)
@pytest.mark.parametrize("actor", [SALES, BOSS, "assurance-verifier"])
def test_spelling_variants_never_succeed(t, to, actor):
    step_id = held_step(t)
    assert_refused(t, actor, step_id, to)
    assert t.adapter.get(step_id)["status"] == "in_progress"


@pytest.mark.parametrize("to", [None, 5, "", "  ", ["awaiting_approval"], {"a": 1}])
def test_malformed_targets_are_refused(t, to):
    assert_refused(t, SALES, held_step(t), to)


def test_repeat_on_a_step_already_awaiting_is_refused(t):
    step_id = held_step(t)
    t.rules.await_approval(step_id, "A1", "run-gw")
    assert_refused(t, SALES, step_id)
    assert_refused(t, BOSS, step_id)
    assert t.adapter.get(step_id)["status"] == "awaiting_approval"


# --- the gateway path still works ----------------------------------------------------------------
def test_gateway_path_moves_the_step_and_clears_the_lease(t):
    step_id = held_step(t)
    result = t.rules.await_approval(step_id, "A1", "run-gw")["item"]
    assert result["status"] == "awaiting_approval"
    assert result["lease"] is None
    assert t.adapter.get(step_id)["status"] == "awaiting_approval"
    assert "await_approval" in [r["data"]["operation"] for r in t.records(kind="work_item_change")]


def test_gateway_path_is_idempotent(t):
    step_id = held_step(t)
    t.rules.await_approval(step_id, "A1", "run-gw")
    t.rules.await_approval(step_id, "A1", "run-gw")
    assert t.adapter.get(step_id)["status"] == "awaiting_approval"


def test_gateway_path_still_needs_a_pending_approval_and_link(t):
    step_id = held_step(t, linked=False)
    with pytest.raises(ToolError):
        t.rules.await_approval(step_id, "A1", "run-gw")
    assert t.adapter.get(step_id)["status"] == "in_progress"


def test_agent_resumes_an_awaiting_step_after_the_gateway_held_it(t):
    step_id = held_step(t)
    t.rules.await_approval(step_id, "A1", "run-gw")
    assert attempt(t, SALES, step_id, "in_progress")["item"]["status"] == "in_progress"


# --- other moves keep working ----------------------------------------------------------------
def test_waiting_resume_and_blocked_still_work(t):
    item_id = t.step(status="in_progress", lease=LEASE)
    waiting = attempt(t, SALES, item_id, "waiting", wake_at="2099-01-01T00:00:00+00:00")["item"]
    assert waiting["status"] == "waiting"
    assert attempt(t, SALES, item_id, "in_progress")["item"]["status"] == "in_progress"
    t.claim(item_id)
    assert attempt(t, SALES, item_id, "blocked")["item"]["status"] == "blocked"


# --- bypass hunt -----------------------------------------------------------------------------
def test_create_item_cannot_start_a_step_awaiting_approval(t):
    before = state(t)
    for fields in ({"step_id": "inquiry", "status": "awaiting_approval"}, {"status": "awaiting_approval"}):
        with pytest.raises(ToolError):
            t.rules.create_item(BOSS, "r", "step", t.case_id, fields, "kk")
    assert state(t) == before


def test_patch_case_facts_cannot_reach_a_step_status(t):
    step_id = held_step(t)
    for patch in ({"status": "awaiting_approval"}, {"inquiry": {"status": "awaiting_approval"}}):
        try:
            t.rules.patch_case_facts(BOSS, "r", t.case_id, patch, t.adapter.get(t.case_id)["version"])
        except ToolError:
            pass
    assert t.adapter.get(step_id)["status"] == "in_progress"
    assert not awaiting(t)


def test_set_case_status_cannot_put_anything_in_awaiting_approval(t):
    step_id = held_step(t)
    version = t.adapter.get(t.case_id)["version"]
    with pytest.raises(ToolError):
        t.rules.set_case_status(BOSS, "r", t.case_id, "awaiting_approval", version, "n")
    assert t.adapter.get(step_id)["status"] == "in_progress"
    assert not awaiting(t)


def test_claim_and_comment_do_not_move_a_step_to_awaiting_approval(t):
    step_id = t.step(status="ready")
    t.claim(step_id)
    t.rules.add_comment(SALES, "r", step_id, "awaiting_approval")
    assert t.adapter.get(step_id)["status"] == "in_progress"
    assert not awaiting(t)


def test_claim_cannot_take_an_awaiting_step(t):
    step_id = held_step(t)
    t.rules.await_approval(step_id, "A1", "run-gw")
    with pytest.raises(ToolError):
        t.rules.claim_item(SALES, "r", step_id, 20)
    assert t.adapter.get(step_id)["status"] == "awaiting_approval"


def test_tool_contract_still_does_not_list_the_internal_path():
    assert "await_approval" not in CONTRACT["tools"]
