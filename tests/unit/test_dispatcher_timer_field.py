"""XAIOS-200: the timer a ``timer_due`` wake is for reaches ``_after_run`` as a field, not from the detail text.

One test (D45), no tracker or ERP server: the dispatcher is built without ``__init__`` and gets a fake tracker adapter,
a fake rules layer and a fixed wake clock. Nothing is written outside ``tmp_path``.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aios.dispatcher import run

PAST = datetime(2026, 1, 1, tzinfo=UTC)
NOW = datetime(2026, 2, 1, tzinfo=UTC)


class _Adapter:
    def __init__(self) -> None:
        self.items = [{"id": "I-1", "type": "step", "step_id": "payment", "status": "waiting", "version": 1,
                       "wake_at": PAST.isoformat()}]  # fmt: skip
        self.created: list[dict[str, Any]] = []

    def search(self, **filters: Any) -> list[dict[str, Any]]:
        return [i for i in self.items if i["type"] == filters.get("type", i["type"])]

    def get(self, item_id: str) -> dict[str, Any]:
        return {"id": item_id, "status": "open"}


class _Rules:
    def __init__(self, adapter: _Adapter) -> None:
        self.adapter = adapter

    def create_item(self, actor: str, session: str, kind: str, case_id: str, fields: dict[str, Any], key: str) -> Any:
        self.adapter.created.append({"kind": kind, "title": fields["title"], "key": key})
        return {"item": {"id": "EX-1"}}


def test_timer_still_waiting_after_wake_opens_exception_and_blocks(tmp_path: Path, monkeypatch: Any) -> None:
    """A timer_due run that ends cleanly with the same step still waiting for a past wake_at opens "Timer not handled"."""
    monkeypatch.setattr(run, "_wake_time", lambda: NOW)
    adapter = _Adapter()
    dispatcher = run.Dispatcher.__new__(run.Dispatcher)
    dispatcher.adapter, dispatcher.rules = adapter, _Rules(adapter)
    dispatcher.wake_rules, dispatcher.iteration = ["timer_due"], 1
    dispatcher.state = {"consumed_events": [], "blocked_cases": {}, "error_counts": {}, "fingerprints": {}}
    dispatcher.state_path = tmp_path / "state.json"
    case = {"id": "CASE-1", "status": "open"}

    reason, _detail, seqs, timer, _approvals = dispatcher.evaluate(case)
    assert (reason, seqs, timer) == ("timer_due", [], ("payment", PAST))
    dispatcher._after_run(case, {"run_id": "r1", "is_error": False, "subtype": "success"}, seqs, timer)

    assert [(c["title"], c["key"]) for c in adapter.created] == [("Timer not handled", "dispatcher:CASE-1:r1:timer-not-handled")]
    assert dispatcher._is_blocked("CASE-1")  # blocked: the next iteration does not wake the case again
