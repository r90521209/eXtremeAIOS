"""XAIOS-137 AC3: cancelling a pending_approval action expires its approval item (gateway.md section 7).

Records come from the real ``simulate_action`` and ``submit_action`` (see the human-approval tests);
the tracker is the local adapter with the real ``TrackerRules``.
"""

# ruff: noqa: F811  (the fixtures `sub` and `env` are imported and used as arguments)
from __future__ import annotations

from test_gateway_simulate import SALES
from test_gateway_submit_action import AGENT_RUN, S, env, sub  # noqa: F401 - fixtures
from test_gateway_submit_action_human import approvals, needs_person, step


def test_cancel_expires_item(sub: S) -> None:
    action_id = needs_person(sub)
    sub.submit(action_id)
    (item,) = approvals(sub)
    assert item["status"] == "pending"

    answer = sub.gateway.cancel_action(SALES, AGENT_RUN, action_id, "customer withdrew")

    assert answer == {"action_id": action_id, "state": "expired"}
    assert sub.record(action_id)["state"] == "expired"
    (item,) = approvals(sub)
    assert item["status"] == "expired"
    assert step(sub)["status"] == "awaiting_approval"
