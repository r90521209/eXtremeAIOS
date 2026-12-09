"""Tracker rules 1, 7, 12, 13, 14 and W for patch_case_facts, add_comment, set_case_status (XAIOS-89).

Every refusal test breaks exactly one rule and checks the code, that nothing changed, and that one
``guard_denial`` naming the rule was appended to a valid chain. The roster and processes are the
repository's real configuration; data lives in ``tmp_path``.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.config import load_for_service
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.tracker.rules import TrackerRules

TENANT = "demo-tw-mfg"
BOSS, SALES = "o2c-orchestrator", "o2c-sales"
NOW = datetime(2026, 1, 1, tzinfo=UTC)


@dataclass
class Env:
    adapter: LocalTrackerAdapter
    rules: TrackerRules
    steps: list[str]
    case_id: str = ""

    def patch(self, patch, actor=BOSS, version=None, case_id=None):
        case = self.adapter.get(self.case_id if case_id is None else case_id)
        return self.rules.patch_case_facts(
            actor, "run-arg", case["id"], patch, case["version"] if version is None else version
        )

    def status(self, to, actor=BOSS, version=None, note="note"):
        case = self.adapter.get(self.case_id)
        return self.rules.set_case_status(
            actor, "run-arg", self.case_id, to, case["version"] if version is None else version, note
        )

    def add_step(self, step_id, status="done", **fields):
        return self.adapter.create(
            "step",
            {"case_id": self.case_id, "process_id": "o2c", "step_id": step_id, "role": "sales", "status": status,
             **fields},
            f"direct-{step_id}",
        ).item

    def all_steps(self, status="done"):
        for step_id in self.steps:
            self.add_step(step_id, status)

    def snapshot(self):
        items = self.adapter.search()
        return items, {item["id"]: self.adapter.get_comments(item["id"]) for item in items}

    def records(self, kind=None):
        return [r for r in chain.read(self.case_id) if kind is None or r["kind"] == kind]

    def refused(self, call, code, rule):
        before, count = self.snapshot(), len(self.records())
        with pytest.raises(ToolError) as caught:
            call()
        assert caught.value.code == code, caught.value
        assert self.snapshot() == before
        new = self.records()[count:]
        assert [r["kind"] for r in new] == ["guard_denial"]
        assert (new[0]["data"]["rule"], new[0]["data"]["code"]) == (rule, code)
        assert chain.verify(self.case_id).ok


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    config = load_for_service()
    with clock.use_clock(clock.FixedClock(NOW)):
        adapter = LocalTrackerAdapter()
        rules = TrackerRules(adapter, roster=config.roster, processes=config.processes)
        state = Env(adapter, rules, list(config.processes["o2c"]["steps"]))
        state.case_id = adapter.create("case", {"process_id": "o2c", "title": "c"}, "case-1").item["id"]
        yield state
    context._reset_for_tests()


# --- rule 1: identity ------------------------------------------------------------------------
@pytest.mark.parametrize("actor", ["stranger", "developer"])
def test_actor_outside_the_roster(env, actor):
    env.refused(lambda: env.patch({"quote": {"id": "q"}}, actor=actor), "NOT_IN_ROSTER", "identity")
    env.refused(
        lambda: env.rules.add_comment(actor, "r", env.case_id, "hi"), "NOT_IN_ROSTER", "identity"
    )
    env.refused(lambda: env.status("on_hold", actor=actor), "NOT_IN_ROSTER", "identity")


# --- rule W: writer --------------------------------------------------------------------------
@pytest.mark.parametrize("actor", ["p2p-orchestrator", "p2p-sourcing", "assurance-verifier"])
def test_other_process_or_verifier_cannot_patch_or_comment(env, actor):
    env.refused(lambda: env.patch({"quote": {"id": "q"}}, actor=actor), "FORBIDDEN_TYPE", "writer")
    env.refused(lambda: env.rules.add_comment(actor, "r", env.case_id, "hi"), "FORBIDDEN_TYPE", "writer")


@pytest.mark.parametrize("actor", [SALES, "p2p-orchestrator", "assurance-verifier"])
def test_only_the_process_orchestrator_sets_the_case_status(env, actor):
    env.refused(lambda: env.status("on_hold", actor=actor), "FORBIDDEN_TYPE", "writer")


@pytest.mark.parametrize("actor", [BOSS, SALES])
def test_same_process_agents_patch_and_comment(env, actor):
    env.patch({"quote": {"id": "q"}}, actor=actor)
    comment_id = env.rules.add_comment(actor, "r", env.case_id, "hi")["comment_id"]
    [comment] = env.adapter.get_comments(env.case_id)
    assert (comment["id"], comment["author"], comment["body"]) == (comment_id, actor, "hi")


# --- rule 7: transition ----------------------------------------------------------------------
@pytest.mark.parametrize("to", ["open", "no_such_status", "closed_"])
def test_transition_outside_the_table(env, to):
    env.refused(lambda: env.status(to), "INVALID_TRANSITION", "transition")


@pytest.mark.parametrize(("start", "to"), [("on_hold", "closed"), ("closed", "open"), ("cancelled", "open")])
def test_disallowed_case_transitions(env, start, to):
    env.adapter.transition(env.case_id, start, 1)
    env.refused(lambda: env.status(to), "INVALID_TRANSITION", "transition")


@pytest.mark.parametrize(
    ("start", "to"), [("open", "on_hold"), ("on_hold", "open"), ("open", "cancelled"), ("on_hold", "cancelled")]
)
def test_other_transitions_succeed_with_open_items(env, start, to):
    env.add_step("inquiry", "in_progress")
    if start != "open":
        env.adapter.transition(env.case_id, start, env.adapter.get(env.case_id)["version"])
    assert env.status(to)["case"]["status"] == to


# --- rule 12: optimistic lock ----------------------------------------------------------------
def test_stale_version_patch(env):
    env.refused(lambda: env.patch({"quote": {"id": "q"}}, version=99), "CONFLICT", "optimistic_lock")


def test_stale_version_status(env):
    env.refused(lambda: env.status("on_hold", version=99), "CONFLICT", "optimistic_lock")


def test_comment_makes_the_old_version_stale(env):
    version = env.adapter.get(env.case_id)["version"]
    env.rules.add_comment(BOSS, "r", env.case_id, "hi")
    env.refused(lambda: env.patch({"quote": {"id": "q"}}, version=version), "CONFLICT", "optimistic_lock")


# --- rule 13: facts schema -------------------------------------------------------------------
@pytest.mark.parametrize(
    "patch",
    [{"inquiry": {"requested_date": "not-a-date"}}, {"unknown_group": {}}, {"quote": {"amount_twd": "x"}}, []],
)
def test_facts_that_do_not_match_the_schema(env, patch):
    env.refused(lambda: env.patch(patch), "SCHEMA_VIOLATION", "facts_schema" if patch != [] else "input")


def test_merge_keeps_unmentioned_fields_and_replaces_arrays(env):
    env.patch({"inquiry": {"channel": "mail", "items": [{"product_id": "a", "qty": 1}, {"product_id": "b", "qty": 2}]}})
    case = env.patch({"inquiry": {"items": [{"product_id": "c", "qty": 3}]}, "quote": {"id": "q1"}})["case"]
    assert case["facts"] == {
        "inquiry": {"channel": "mail", "items": [{"product_id": "c", "qty": 3}]},
        "quote": {"id": "q1"},
    }
    assert env.adapter.get(env.case_id)["version"] == case["version"]
    env.patch({"quote": {"amount_twd": 5}})  # the returned version is directly usable


def test_null_stores_null_where_allowed_and_deletes_elsewhere(env):
    env.patch({"inquiry": {"requested_date": "2026-03-01", "channel": "mail"}})
    facts = env.patch({"inquiry": {"requested_date": None, "channel": None}})["case"]["facts"]
    assert facts == {"inquiry": {"requested_date": None}}


def test_valid_date_is_accepted(env):
    assert env.patch({"inquiry": {"requested_date": "2026-03-01"}})["case"]["facts"]["inquiry"]["requested_date"]


# --- rule 14: closing ------------------------------------------------------------------------
def test_close_succeeds_when_everything_is_done_or_skipped(env):
    env.all_steps()
    assert env.status("closed")["case"]["status"] == "closed"


def test_close_accepts_skipped_steps(env):
    env.all_steps()
    first, *_ = env.adapter.search(type="step")
    env.adapter.transition(first["id"], "cancelled", env.adapter.get(first["id"])["version"], {"outcome": "skipped"})
    assert env.status("closed")["case"]["status"] == "closed"


def _closable_but(env, what):
    env.all_steps()
    first, *_ = env.adapter.search(type="step")
    version = env.adapter.get(first["id"])["version"]
    if what == "missing_step":
        env.adapter.update(first["id"], {"step_id": "ghost"}, version)
    elif what == "not_done":
        env.adapter.transition(first["id"], "in_progress", version)
    elif what == "cancelled_not_skipped":
        env.adapter.transition(first["id"], "cancelled", version, {"outcome": "rejected"})
    elif what == "pending_approval":
        env.adapter.create("approval", {"case_id": env.case_id, "process_id": "o2c"}, "ap")
    elif what == "open_exception":
        env.adapter.create("exception", {"case_id": env.case_id, "process_id": "o2c"}, "ex")


@pytest.mark.parametrize(
    "what", ["missing_step", "not_done", "cancelled_not_skipped", "pending_approval", "open_exception"]
)
def test_open_items_block_closing(env, what):
    _closable_but(env, what)
    env.refused(lambda: env.status("closed"), "OPEN_ITEMS_REMAIN", "close")
    assert env.adapter.get(env.case_id)["status"] == "open"


def test_decided_approval_and_resolved_exception_do_not_block(env):
    env.all_steps()
    env.adapter.create("approval", {"case_id": env.case_id, "process_id": "o2c", "status": "approved"}, "ap")
    env.adapter.create("exception", {"case_id": env.case_id, "process_id": "o2c", "status": "resolved"}, "ex")
    assert env.status("closed")["case"]["status"] == "closed"


# --- required text ---------------------------------------------------------------------------
@pytest.mark.parametrize("note", [None, "", "  "])
def test_note_is_required(env, note):
    env.refused(lambda: env.status("on_hold", note=note), "SCHEMA_VIOLATION", "input")


@pytest.mark.parametrize("body", [None, "", "  "])
def test_comment_body_is_required(env, body):
    env.refused(lambda: env.rules.add_comment(BOSS, "r", env.case_id, body), "SCHEMA_VIOLATION", "input")


def test_unknown_item_and_non_case(env):
    step = env.add_step("inquiry")
    with pytest.raises(ToolError) as caught:
        env.rules.patch_case_facts(BOSS, "r", step["id"], {}, 1)
    assert caught.value.code == "SCHEMA_VIOLATION"
    with pytest.raises(ToolError) as caught:
        env.rules.set_case_status(BOSS, "r", "nope", "on_hold", 1, "n")
    assert caught.value.code == "SCHEMA_VIOLATION"


# --- evidence --------------------------------------------------------------------------------
def test_every_write_has_its_own_evidence_record(env):
    step = env.add_step("inquiry", "in_progress")
    env.patch({"quote": {"id": "a"}})
    env.patch({"quote": {"id": "b"}})
    env.status("on_hold")
    env.status("open")
    first = env.rules.add_comment(BOSS, "r", env.case_id, "one")["comment_id"]
    second = env.rules.add_comment(BOSS, "r", step["id"], "two")["comment_id"]
    changes = env.records("work_item_change")
    assert [r["data"]["operation"] for r in changes] == (
        ["patch_case_facts"] * 2 + ["set_case_status"] * 2 + ["add_comment"] * 2
    )
    assert [r["data"]["to_status"] for r in changes[2:4]] == ["on_hold", "open"]
    assert [r["data"].get("comment_id") for r in changes[4:]] == [first, second]
    assert changes[5]["step_id"] == "inquiry"
    assert all("outcome" in r["data"] for r in changes)
    assert chain.verify(env.case_id).ok


def test_status_note_comes_last_and_the_return_is_read_after_it(env, monkeypatch):
    order: list[str] = []
    real_append, real_comment = chain._append_missing, env.adapter.comment
    monkeypatch.setattr(chain, "_append_missing", lambda *a, **k: (order.append("evidence"), real_append(*a, **k))[1])
    monkeypatch.setattr(env.adapter, "comment", lambda *a, **k: (order.append("comment"), real_comment(*a, **k))[1])
    case = env.status("on_hold", note="why")["case"]
    assert order == ["evidence", "comment"]
    assert case["version"] == env.adapter.get(env.case_id)["version"] == 3
    assert [c["body"] for c in env.adapter.get_comments(env.case_id)] == ["why"]


@pytest.mark.parametrize("tool", ["patch", "comment", "status"])
def test_evidence_failure_is_an_error_without_rollback_or_note(env, monkeypatch, tool):
    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(chain, "_append_missing", fail)
    calls = {
        "patch": lambda: env.patch({"quote": {"id": "q"}}),
        "comment": lambda: env.rules.add_comment(BOSS, "r", env.case_id, "hi"),
        "status": lambda: env.status("on_hold", note="nope"),
    }
    with pytest.raises(ToolError) as caught:
        calls[tool]()
    assert caught.value.code == "INTERNAL_ERROR"
    case = env.adapter.get(env.case_id)
    assert case["version"] == 2
    if tool == "patch":
        assert case["facts"] == {"quote": {"id": "q"}}
    if tool == "status":
        assert case["status"] == "on_hold"
        assert env.adapter.get_comments(env.case_id) == []
    if tool == "comment":
        assert len(env.adapter.get_comments(env.case_id)) == 1


def test_contract_lists_the_error_codes(env):
    import yaml

    tools = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "contracts" / "tracker.tools.yaml").read_text(encoding="utf-8")
    )["tools"]
    shared = {"NOT_IN_ROSTER", "FORBIDDEN_TYPE", "SCHEMA_VIOLATION", "CHAIN_BROKEN", "TRACKER_UNAVAILABLE", "TIMEOUT",
              "INTERNAL_ERROR"}
    assert set(tools["patch_case_facts"]["errors"]) == shared | {"CONFLICT"}
    assert set(tools["add_comment"]["errors"]) == shared
    assert set(tools["set_case_status"]["errors"]) == shared | {"CONFLICT", "INVALID_TRANSITION", "OPEN_ITEMS_REMAIN"}
