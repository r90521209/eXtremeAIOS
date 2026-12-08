"""Behaviour every work-tracker adapter must have (docs/specs/tracker-service.md section 7).

The tests use only :class:`~aios.adapters.tracker.base.TrackerAdapter`. To add an adapter, add
one factory to ``ADAPTERS``: it gets ``(tmp_path, monkeypatch)`` and returns a
:class:`Harness` whose adapter starts with an empty store. ``advance_time`` must make later
writes carry a later ``updated_at`` (the local adapter moves the injected clock; an adapter
whose times come from a server would wait).

Not asserted on purpose (XAIOS-54): rejecting illegal transitions, whether comments change the
version or appear in the change stream, and the behaviour for unknown item ids.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aios.adapters.tracker.base import (
    COMMON_FIELDS,
    TYPE_FIELDS,
    Change,
    TrackerAdapter,
)
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.errors import ToolError

TENANT = "demo-tw-mfg"


@dataclass
class Harness:
    adapter: TrackerAdapter
    advance_time: Callable[[], None]


def _local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    ticking = clock.FixedClock(datetime(2026, 1, 1, tzinfo=UTC))
    with clock.use_clock(ticking):
        yield Harness(LocalTrackerAdapter(), lambda: ticking.advance(timedelta(hours=1)))


ADAPTERS = {"local": _local}


@pytest.fixture(params=sorted(ADAPTERS))
def harness(request, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Harness]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield from ADAPTERS[request.param](tmp_path, monkeypatch)
    context._reset_for_tests()


@pytest.fixture
def adapter(harness: Harness) -> TrackerAdapter:
    return harness.adapter


def _case(adapter: TrackerAdapter, key: str = "case-1") -> dict:
    return adapter.create("case", {"process_id": "o2c", "title": "詢價"}, key).item


def _step(adapter: TrackerAdapter, case_id: str, key: str, **fields) -> dict:
    return adapter.create("step", {"case_id": case_id, "process_id": "o2c", **fields}, key).item


SAMPLES = {
    "case": {"facts": {"inquiry": {"channel": "email"}}},
    "step": {"step_id": "quote", "role": "sales", "action_ids": ["a-1"], "wake_on": ["customer.accepted_quote"]},
    "approval": {"action_id": "a-1", "approver_role": "sales_manager", "payload_hash": "abc"},
    "exception": {"exception_type": "missing_data", "owner_role": "ops_duty", "step_id": "quote"},
}


@pytest.mark.parametrize("item_type", list(TYPE_FIELDS))
def test_create_and_get(adapter, item_type):
    fields = {"process_id": "o2c", "title": "標題", "summary_md": "# 摘要\n第二行", **SAMPLES[item_type]}
    if item_type != "case":
        fields["case_id"] = _case(adapter)["id"]
    result = adapter.create(item_type, fields, "K")
    assert result.created is True
    item = adapter.get(result.item["id"])
    assert item == result.item
    assert set(item) >= set(COMMON_FIELDS) | set(TYPE_FIELDS[item_type])
    assert {name: item[name] for name in fields} == fields
    assert item["type"] == item_type
    assert item["tenant_id"] == TENANT
    assert type(item["version"]) is int
    assert re.fullmatch(r"[A-Za-z0-9_-]+", item["id"])
    if item_type == "case":
        assert item["case_id"] == item["id"]


def test_create_is_idempotent(adapter):
    first = adapter.create("case", {"title": "X"}, "K")
    cursor = adapter.changes_since(None).cursor
    again = adapter.create("case", {"title": "different"}, "K")
    assert again.created is False
    assert again.item == first.item
    assert adapter.search(type="case") == [first.item]
    assert set(adapter.changes_since(cursor).changes) <= {Change(first.item["id"], first.item["case_id"])}
    assert adapter.get(first.item["id"])["version"] == first.item["version"]


def test_search_filters_alone_and_combined(harness):
    adapter = harness.adapter
    one, two = _case(adapter, "c1")["id"], _case(adapter, "c2")["id"]
    a = _step(adapter, one, "a", role="sales")["id"]
    b = _step(adapter, one, "b", role="credit")["id"]
    c = _step(adapter, two, "c", role="sales")["id"]
    d = adapter.create("exception", {"case_id": two}, "d").item["id"]
    harness.advance_time()
    since = adapter.transition(b, "in_progress", adapter.get(b)["version"])["updated_at"]
    harness.advance_time()
    adapter.transition(c, "done", adapter.get(c)["version"])

    def found(**filters) -> set[str]:
        return {item["id"] for item in adapter.search(**filters)}

    assert found() == {one, two, a, b, c, d}
    assert found(type="step") == {a, b, c}
    assert found(status=["done"]) == {c}
    assert found(status=["ready", "in_progress"]) == {a, b}
    assert found(case_id=one) == {one, a, b}
    assert found(role="sales") == {a, c}
    assert found(updated_since=since) == {b, c}
    assert found(type="step", case_id=one, role="sales") == {a}
    assert found(type="step", status=["ready", "done"], role="sales", updated_since=since) == {c}
    assert found(type="step", status=["in_progress"], case_id=one, role="credit", updated_since=since) == {b}
    assert adapter.search(type="approval") == []
    assert adapter.search(case_id=one, role="sales", status=["done"]) == []


def test_transition_then_update(adapter):
    step = _step(adapter, _case(adapter)["id"], "s", step_id="quote", role="sales")
    version = step["version"]
    moved = adapter.transition(step["id"], "in_progress", version)
    assert (moved["status"], moved["version"]) == ("in_progress", version + 1)
    fields = {
        "lease": {"holder": "o2c-sales", "expires_at": "2026-01-01T01:00:00+00:00"},
        "action_ids": ["a-1", "a-2"],
        "wake_on": ["customer.accepted_quote"],
    }
    adapter.update(step["id"], fields, version + 1)
    item = adapter.get(step["id"])
    assert {name: item[name] for name in fields} == fields
    assert item["version"] == version + 2
    assert (item["status"], item["step_id"], item["role"]) == ("in_progress", "quote", "sales")


def test_transition_writes_status_and_fields_together(adapter):
    step = _step(adapter, _case(adapter)["id"], "s", step_id="quote", role="sales")
    fields = {
        "lease": {"holder": "o2c-sales", "run_id": "r-1", "expires_at": "2026-01-01T01:00:00+00:00"},
        "outcome": "x",
        "wake_on": ["customer.accepted_quote"],
        "wake_at": "2026-01-02T00:00:00+00:00",
    }
    moved = adapter.transition(step["id"], "waiting", step["version"], fields)
    assert (moved["status"], moved["version"]) == ("waiting", step["version"] + 1)
    assert {name: moved[name] for name in fields} == fields
    assert adapter.get(step["id"]) == moved
    with pytest.raises(ToolError) as caught:
        adapter.transition(step["id"], "done", step["version"], {"lease": None, "outcome": "lost"})
    assert caught.value.code == "CONFLICT"
    assert adapter.get(step["id"]) == moved


@pytest.mark.parametrize("write", ["update", "transition", "set_facts"])
def test_stale_version_is_a_conflict(adapter, write):
    case_id = _case(adapter)["id"]
    stale = adapter.get(case_id)["version"]
    current = adapter.update(case_id, {"title": "new"}, stale)
    cursor = adapter.changes_since(None).cursor
    calls = {
        "update": lambda: adapter.update(case_id, {"title": "lost"}, stale),
        "transition": lambda: adapter.transition(case_id, "on_hold", stale),
        "set_facts": lambda: adapter.set_facts(case_id, {"lost": True}, stale),
    }
    with pytest.raises(ToolError) as caught:
        calls[write]()
    assert caught.value.code == "CONFLICT"
    assert adapter.get(case_id) == current
    assert set(adapter.changes_since(cursor).changes) <= {Change(case_id, case_id)}


def test_facts_round_trip(adapter):
    case = _case(adapter)
    assert adapter.get_facts(case["id"]) == {}
    facts = {"客戶": {"名稱": "曜昇", "聯絡人": ["王小明", {"電話": None}]}, "amount": 1234.5, "ok": False}
    result = adapter.set_facts(case["id"], facts, case["version"])
    assert adapter.get_facts(case["id"]) == facts
    assert result["version"] == adapter.get(case["id"])["version"] == case["version"] + 1


def test_comments_keep_author_body_and_order(adapter):
    case_id = _case(adapter)["id"]
    comments = [("human:sales.mgr", "第一則\n第二行"), ("o2c-sales", "第二則:\n- 項目\n- 項目\n")]
    ids = [adapter.comment(case_id, body, author=author) for author, body in comments]
    stored = adapter.get_comments(case_id)
    assert [(c["author"], c["body"]) for c in stored] == comments
    assert [c["id"] for c in stored] == ids


def _written_in_order(changes: list[Change], writes: list[Change]) -> bool:
    """Every write shows up, in order. Extra repeats are allowed (delivery is at least once)."""
    remaining = iter(changes)
    return all(any(change == write for change in remaining) for write in writes)


def test_change_stream_is_ordered_and_complete(harness):
    adapter = harness.adapter
    cursor = adapter.changes_since(None).cursor
    case = _case(adapter)
    harness.advance_time()
    step = _step(adapter, case["id"], "s")
    harness.advance_time()
    other = _case(adapter, "case-2")
    harness.advance_time()
    adapter.update(case["id"], {"title": "u"}, case["version"])
    harness.advance_time()
    adapter.transition(step["id"], "in_progress", step["version"])
    in_case = Change(case["id"], case["id"])
    in_step = Change(step["id"], case["id"])
    in_other = Change(other["id"], other["id"])

    result = adapter.changes_since(cursor)
    # With a timestamp cursor only the latest change of an item may be visible, so the order
    # asserted for all adapters is that of each item's last write.
    assert set(result.changes) == {in_case, in_step, in_other}
    assert _written_in_order(result.changes, [in_other, in_case, in_step])

    harness.advance_time()
    adapter.transition(other["id"], "on_hold", other["version"])
    assert in_other in adapter.changes_since(result.cursor).changes
