"""XAIOS-115 review fixes: a failing chain read is a ToolError; non-list action_ids fail closed."""

from __future__ import annotations

import pytest
from aios.common.errors import ToolError
from aios.evidence import chain
from test_tracker_approval_internals import (
    approve,
    changes,
    env,  # noqa: F401 - fixture
    ready_for_await,
)


def test_failing_chain_read_after_the_move_is_a_tool_error_and_retry_backfills_once(env, monkeypatch):  # noqa: F811
    step_id, _ = ready_for_await(env)

    def broken(*args, **kwargs):
        raise OSError("lock timeout")

    with monkeypatch.context() as patched:
        patched.setattr(chain, "read", broken)
        with pytest.raises(ToolError) as caught:
            env.rules.await_approval(step_id, "A1", "run-gw")
    assert caught.value.code == "INTERNAL_ERROR"
    assert env.adapter.get(step_id)["status"] == "awaiting_approval"
    assert changes(env, "await_approval") == []
    env.rules.await_approval(step_id, "A1", "run-gw")
    env.rules.await_approval(step_id, "A1", "run-gw")
    assert len(changes(env, "await_approval")) == 1


@pytest.mark.parametrize("corrupt", ["A10", "A1", {"A1": 1}, 7])
def test_await_approval_refuses_non_list_action_ids(env, corrupt):  # noqa: F811
    step_id = env.step(status="in_progress", action_ids=corrupt)
    approve(env, step_id, "A1")
    before = env.snapshot()
    with pytest.raises(ToolError) as caught:
        env.rules.await_approval(step_id, "A1", "run-gw")
    assert caught.value.code == "SCHEMA_VIOLATION"
    assert env.snapshot() == before
    assert changes(env, "await_approval") == []
