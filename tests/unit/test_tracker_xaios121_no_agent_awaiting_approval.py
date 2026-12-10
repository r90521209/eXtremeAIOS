"""Only the gateway may put a step into awaiting_approval (XAIOS-121, D42; tracker-service.md section 3).

transition_item refuses that target for every caller with FORBIDDEN_TYPE before it looks at the item;
the gateway's internal await_approval and the recovery and waiting/blocked paths are unchanged.
"""

from __future__ import annotations

import pytest
from test_tracker_approval_internals import ready_for_await, step_in_progress
from test_tracker_rules import BOSS, SALES, env  # noqa: F401 - fixture


def attempt(env, actor, step_id, version=None):  # noqa: F811
    version = env.adapter.get(step_id)["version"] if version is None else version
    return lambda: env.rules.transition_item(actor, "run-ctx", step_id, "awaiting_approval", version, note="n")


def test_agent_cannot_park_its_own_step_without_an_action(env):  # noqa: F811
    step_id = step_in_progress(env)
    before = env.adapter.get(step_id)
    env.refused(attempt(env, SALES, step_id), "FORBIDDEN_TYPE", "actor")
    assert env.adapter.get(step_id) == before
    assert before["status"] == "in_progress" and before["lease"]


def test_agent_cannot_park_even_with_a_linked_action_and_a_pending_approval(env):  # noqa: F811
    step_id, approval = ready_for_await(env)
    before = env.adapter.get(step_id)
    env.refused(attempt(env, SALES, step_id), "FORBIDDEN_TYPE", "actor")
    assert env.adapter.get(step_id) == before
    assert env.adapter.get(approval["id"])["status"] == "pending"


@pytest.mark.parametrize("actor", [BOSS, "assurance-verifier", "o2c-credit"])
def test_orchestrator_and_other_agents_cannot_either(env, actor):  # noqa: F811
    step_id, _ = ready_for_await(env)
    env.refused(attempt(env, actor, step_id), "FORBIDDEN_TYPE", "actor")
    assert env.adapter.get(step_id)["status"] == "in_progress"


@pytest.mark.parametrize("status", ["ready", "waiting", "blocked", "done", "awaiting_approval"])
def test_the_refusal_does_not_depend_on_the_step_status(env, status):  # noqa: F811
    step_id = env.step(status=status)
    env.refused(attempt(env, SALES, step_id), "FORBIDDEN_TYPE", "actor")
    assert env.adapter.get(step_id)["status"] == status


def test_the_refusal_does_not_depend_on_the_version(env):  # noqa: F811
    step_id = step_in_progress(env)
    env.refused(attempt(env, SALES, step_id, version=999), "FORBIDDEN_TYPE", "actor")


def test_the_gateway_internal_function_still_moves_the_step(env):  # noqa: F811
    step_id, _ = ready_for_await(env)
    item = env.rules.await_approval(step_id, "A1", "run-gw")["item"]
    assert (item["status"], item["lease"]) == ("awaiting_approval", None)
    records = [r for r in env.records(kind="work_item_change") if r["data"]["operation"] == "await_approval"]
    assert len(records) == 1


def test_recovery_to_in_progress_needs_no_lease(env):  # noqa: F811
    step_id, _ = ready_for_await(env)
    item = env.rules.await_approval(step_id, "A1", "run-gw")["item"]
    resumed = env.rules.transition_item(SALES, "run-arg", step_id, "in_progress", item["version"], note="go")["item"]
    assert resumed["status"] == "in_progress"


def test_agent_can_still_go_to_waiting(env):  # noqa: F811
    step_id = step_in_progress(env)
    version = env.adapter.get(step_id)["version"]
    moved = env.rules.transition_item(
        SALES, "run-arg", step_id, "waiting", version, wake_at="2099-01-01T00:00:00+00:00", note="n"
    )["item"]
    assert moved["status"] == "waiting"


def test_agent_can_still_open_an_exception_and_block(env):  # noqa: F811
    step_id = step_in_progress(env, step_id="inquiry")
    env.create(actor=SALES, type="exception", fields={"exception_type": "other", "step_id": "inquiry"})
    version = env.adapter.get(step_id)["version"]
    moved = env.rules.transition_item(SALES, "run-arg", step_id, "blocked", version, note="n")["item"]
    assert moved["status"] == "blocked"
