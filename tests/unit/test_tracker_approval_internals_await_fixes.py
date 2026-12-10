"""XAIOS-115 audit fixes: one evidence record per wait (A) and back-fill after the decision (B)."""

from __future__ import annotations

import pytest
from aios.common.errors import ToolError
from test_tracker_approval_internals import (
    SALES,
    _failing_append,
    changes,
    env,  # noqa: F401 - fixture
    ready_for_await,
)


def resume(env, step_id):  # noqa: F811
    version = env.adapter.get(step_id)["version"]
    env.rules.transition_item(SALES, "run-arg", step_id, "in_progress", version, note="go")


def test_second_wait_for_the_same_action_is_recorded(env):  # noqa: F811
    step_id, _ = ready_for_await(env)
    env.rules.await_approval(step_id, "A1", "run-gw")
    resume(env, step_id)
    env.rules.await_approval(step_id, "A1", "run-gw")
    assert len(changes(env, "await_approval")) == 2
    env.rules.await_approval(step_id, "A1", "run-gw")  # a repeat adds nothing
    assert len(changes(env, "await_approval")) == 2


def test_retry_of_one_wait_never_duplicates_even_after_comments(env, monkeypatch):  # noqa: F811
    step_id, _ = ready_for_await(env)
    with monkeypatch.context() as patched:
        _failing_append(patched, OSError("disk full"))
        with pytest.raises(ToolError):
            env.rules.await_approval(step_id, "A1", "run-gw")
    env.adapter.comment(step_id, "bumps the version", author=SALES)
    env.rules.await_approval(step_id, "A1", "run-gw")
    env.adapter.comment(step_id, "again", author=SALES)
    env.rules.await_approval(step_id, "A1", "run-gw")
    assert len(changes(env, "await_approval")) == 1


def test_second_wait_retry_after_failed_evidence_writes_once(env, monkeypatch):  # noqa: F811
    step_id, _ = ready_for_await(env)
    env.rules.await_approval(step_id, "A1", "run-gw")
    resume(env, step_id)
    with monkeypatch.context() as patched:
        _failing_append(patched, OSError("disk full"))
        with pytest.raises(ToolError):
            env.rules.await_approval(step_id, "A1", "run-gw")
    env.rules.await_approval(step_id, "A1", "run-gw")
    env.rules.await_approval(step_id, "A1", "run-gw")
    assert len(changes(env, "await_approval")) == 2


@pytest.mark.parametrize("decided", ["approved", "rejected", "expired"])
def test_backfill_after_the_decision_writes_the_missing_record_once(env, monkeypatch, decided):  # noqa: F811
    step_id, approval = ready_for_await(env)
    with monkeypatch.context() as patched:
        _failing_append(patched, OSError("crash"))
        with pytest.raises(ToolError):
            env.rules.await_approval(step_id, "A1", "run-gw")
    env.adapter.transition(approval["id"], decided, approval["version"])
    before = env.adapter.get(step_id)
    assert env.rules.await_approval(step_id, "A1", "run-gw")["item"] == before
    env.rules.await_approval(step_id, "A1", "run-gw")
    assert env.adapter.get(step_id) == before
    assert len(changes(env, "await_approval")) == 1


def test_backfill_still_needs_the_action_linked_and_an_approval(env):  # noqa: F811
    step_id, _ = ready_for_await(env)
    env.rules.await_approval(step_id, "A1", "run-gw")
    with pytest.raises(ToolError) as caught:
        env.rules.await_approval(step_id, "A2", "run-gw")
    assert caught.value.code == "INVALID_STATUS"
    env.adapter.update(step_id, {"action_ids": ["A2"]}, env.adapter.get(step_id)["version"])
    with pytest.raises(ToolError) as caught:
        env.rules.await_approval(step_id, "A2", "run-gw")  # linked, but no approval of any status
    assert caught.value.code == "INVALID_STATUS"
    assert len(changes(env, "await_approval")) == 1
