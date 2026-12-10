"""XAIOS-116: the approval evidence of an auto-approved action is written exactly once, whatever races.

"Is there an approval record" and "append it" are one step under a per-action lock. Many threads
resubmit an approved record that has no evidence yet; each round must leave exactly one record.
The check is widened by a short sleep after the read so that a missing lock shows up every time.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from typing import Any

import pytest
import test_gateway_submit_action as _base
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.gateway import submit
from test_gateway_simulate import PAYLOAD

env = _base.env  # fixtures of the submit tests, re-exported
sub = _base.sub

THREADS = 6
ROUNDS = 12


@pytest.fixture(autouse=True)
def widen_the_check_window(monkeypatch: pytest.MonkeyPatch) -> None:
    real = submit._has_evidence

    def slow(record: Any) -> bool:
        found = real(record)
        time.sleep(0.01)  # the time between "none there" and the append
        return found

    monkeypatch.setattr(submit, "_has_evidence", slow)


def _round(sub: _base.S, round_no: int, how: str, monkeypatch: pytest.MonkeyPatch) -> str:
    """One approved record without approval evidence, made the given way."""
    action_id = sub.simulate(payload={**PAYLOAD, "valid_until": f"2026-12-{round_no + 1:02d}"})
    if how == "failed_evidence":
        real = chain.append

        def failing(case_id: str, kind: str, *args: Any, **kwargs: Any) -> str:
            if kind == "approval":
                raise ToolError("INTERNAL_ERROR", "evidence store is full")
            return real(case_id, kind, *args, **kwargs)

        monkeypatch.setattr(chain, "append", failing)
        sub.fails(action_id, "INTERNAL_ERROR")
        monkeypatch.setattr(chain, "append", real)
    else:  # the transition happened, the call died before anything else
        sub.gateway.store.transition(
            action_id, "simulated", "approved",
            {"approval": {"decision": "auto_by_policy", "decided_by": "policy:v", "decided_at": sub.base.clock.now().isoformat(),
                          "item_id": None}},
        )
    assert sub.record(action_id)["state"] == "approved" and not [r for r in sub.evidence("approval") if r["action_id"] == action_id]
    return action_id


def _resubmit_together(sub: _base.S, action_id: str) -> list[Any]:
    barrier = threading.Barrier(THREADS, timeout=30)
    results: list[Any] = []

    def run() -> None:
        barrier.wait()
        try:
            results.append(sub.submit(action_id))
        except BaseException as exc:  # noqa: BLE001
            results.append(exc)

    threads = [threading.Thread(target=run) for _ in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(120)
    return results


@pytest.mark.parametrize("how", ["failed_evidence", "transition_only"])
def test_concurrent_resubmits_leave_exactly_one_approval_evidence_every_round(sub, monkeypatch, how):
    counts = []
    for round_no in range(ROUNDS):
        action_id = _round(sub, round_no, how, monkeypatch)
        results = _resubmit_together(sub, action_id)
        assert results == [{"action_id": action_id, "state": "approved"}] * THREADS, results
        counts.append(len([r for r in sub.evidence("approval") if r["action_id"] == action_id]))
        assert sub.linked().count(action_id) == 1
        assert [(h["from_state"], h["to_state"]) for h in sub.gateway.store.history(action_id)] == [
            (None, "simulated"), ("simulated", "approved")]
    assert counts == [1] * ROUNDS
    assert chain.verify(sub.case_id).ok


def test_the_lock_is_per_action_so_other_actions_do_not_wait(sub):
    first = sub.simulate()
    second = sub.simulate(payload={**PAYLOAD, "valid_until": "2026-12-30"})
    assert sub.submit(first)["state"] == "approved" and sub.submit(second)["state"] == "approved"
    assert len(sub.evidence("approval")) == 2


def test_a_second_connection_to_the_store_is_not_needed_for_the_lock(sub):
    # the lock is a file next to the gateway state, not a store row: the store file stays untouched by it
    action_id = sub.simulate()
    sub.submit(action_id)
    locks = sub.data_dir / "gateway" / "locks"
    assert any(p.name.startswith(f"approval-{action_id}") for p in locks.iterdir())
    db = sqlite3.connect(sub.data_dir / "gateway" / "actions.sqlite")
    try:
        assert db.execute("SELECT count(*) FROM action_requests").fetchone() == (1,)
    finally:
        db.close()
