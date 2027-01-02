"""Tracker rules 1-6 and the common write framework (XAIOS-55, tracker-service.md section 2).

Every refusal test breaks exactly one rule and checks the error code, that nothing in the
tracker changed, and that one ``guard_denial`` naming the rule was appended to a valid chain.
The roster and processes are the repository's real configuration; data lives in ``tmp_path``.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.config import load_for_service
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.tools import case as case_tool
from aios.tracker.rules import TrackerRules

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
BOSS, SALES = "o2c-orchestrator", "o2c-sales"
NOW = datetime(2026, 1, 1, tzinfo=UTC)


@dataclass
class Env:
    adapter: LocalTrackerAdapter
    rules: TrackerRules
    clock: clock.FixedClock
    case_id: str

    def case(self, key: str, process_id: str = "o2c") -> str:
        return self.adapter.create("case", {"process_id": process_id, "title": key}, key).item["id"]

    def create(self, actor=BOSS, type="step", case_id=None, fields=None, key="k", run_id="run-arg"):
        return self.rules.create_item(
            actor,
            run_id,
            type,
            self.case_id if case_id is None else case_id,
            {"step_id": "inquiry"} if fields is None else fields,
            key,
        )

    def claim(self, item_id, actor=SALES, minutes=20, run_id="run-arg"):
        return self.rules.claim_item(actor, run_id, item_id, minutes)["item"]

    def step(self, step_id="inquiry", status="ready", **fields) -> str:
        """A step item put directly into the store, in any state."""
        return self.adapter.create(
            "step",
            {"case_id": self.case_id, "process_id": "o2c", "step_id": step_id, "role": "sales", "status": status,
             **fields},
            f"direct-{step_id}",
        ).item["id"]

    def snapshot(self):
        items = self.adapter.search()
        return items, {item["id"]: self.adapter.get_comments(item["id"]) for item in items}

    def records(self, case_id=None, kind=None) -> list[dict]:
        records = chain.read(self.case_id if case_id is None else case_id)
        return [r for r in records if kind is None or r["kind"] == kind]

    def refused(self, call, code: str, rule: str, *, chain_case=None) -> dict:
        chain_case = self.case_id if chain_case is None else chain_case
        before, count = self.snapshot(), len(self.records(chain_case))
        with pytest.raises(ToolError) as caught:
            call()
        assert caught.value.code == code, caught.value
        assert self.snapshot() == before
        new = self.records(chain_case)[count:]
        assert [r["kind"] for r in new] == ["guard_denial"]
        assert (new[0]["data"]["rule"], new[0]["data"]["code"]) == (rule, code)
        assert new[0]["run_id"] == "run-ctx"
        assert chain.verify(chain_case).ok
        return new[0]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    config = load_for_service()
    ticking = clock.FixedClock(NOW)
    with clock.use_clock(ticking):
        adapter = LocalTrackerAdapter()
        rules = TrackerRules(adapter, roster=config.roster, processes=config.processes)
        state = Env(adapter, rules, ticking, "")
        state.case_id = state.case("case-1")
        yield state
    context._reset_for_tests()


# --- rule 2: type restriction ----------------------------------------------------------------
@pytest.mark.parametrize("item_type", ["approval", "case"])
def test_agents_cannot_create_approvals_or_cases(env, item_type):
    env.refused(lambda: env.create(type=item_type, fields={}), "FORBIDDEN_TYPE", "type_restriction")


# --- held cases (XAIOS-371) ------------------------------------------------------------------
def _set_status(env: Env, case_id: str, to_status: str, actor: str = BOSS):
    version = env.adapter.get(case_id)["version"]
    return env.rules.set_case_status(actor, "run-arg", case_id, to_status, version, "note")


def _step_of(env: Env, case_id: str, step_id: str, status: str, outcome: str, process_id: str = "o2c",
             role: str | None = None) -> str:  # fmt: skip
    """A step item of any case, put directly into the store."""
    return env.adapter.create(
        "step",
        {"case_id": case_id, "process_id": process_id, "step_id": step_id, "role": role, "status": status,
         "outcome": outcome},
        f"{case_id}-{step_id}",
    ).item["id"]


def _reopened_and_accepted(env: Env) -> str:
    """A case whose quote a supervisor rejected; after a person resolved that, the quote was done again."""
    facts = {"quote": {"id": "Q-1", "amount_twd": 1, "discount_pct": 0, "valid_until": "2026-01-31", "outcome": "accepted"}}
    case_id = env.adapter.create("case", {"process_id": "o2c", "title": "reopened", "facts": facts}, "case-6").item["id"]
    step = _step_of(env, case_id, "quote", "blocked", "rejected", role="sales")
    exception = env.adapter.create(
        "exception",
        {"case_id": case_id, "process_id": "o2c", "step_id": "quote", "title": "check",
         "exception_type": "approval_rejected", "owner_role": "ops_duty"},
        "exception-2",
    ).item
    env.adapter.transition(exception["id"], "resolved", exception["version"])

    def move(actor: str, to_status: str, outcome: str | None = None) -> None:
        version = env.adapter.get(step)["version"]
        env.rules.transition_item(actor, "run-arg", step, to_status, version, outcome=outcome, note="note")

    move(BOSS, "ready", "rejected")  # an outcome given before the step ends does not count either
    env.claim(step)
    move(SALES, "done")
    return case_id


def test_an_agent_cannot_release_a_held_case(env):
    """AC1: with the exception open and again with it resolved, to ``open`` and to ``cancelled``."""
    exception = env.adapter.create(
        "exception",
        {"case_id": env.case_id, "process_id": "o2c", "title": "check", "exception_type": "missing_information",
         "owner_role": "ops_duty"},
        "exception-1",
    ).item
    _set_status(env, env.case_id, "on_hold")
    for exception_status in ("open", "resolved"):
        if exception_status == "resolved":
            env.adapter.transition(exception["id"], "resolved", exception["version"])
        assert env.adapter.get(exception["id"])["status"] == exception_status
        for target in ("open", "cancelled"):
            env.refused(lambda to=target: _set_status(env, env.case_id, to), "FORBIDDEN_TYPE", "held_case")


def test_other_case_moves_still_work(env):
    """XAIOS-371 AC2 and XAIOS-372 AC2: the orchestrator holds an open case and cancels one whose quote
    was rejected; a person resumes and cancels held ones.
    """
    held, dropped, other = env.case_id, env.case("case-2"), env.case("case-3")
    _step_of(env, dropped, "quote", "done", "rejected")
    assert _set_status(env, held, "on_hold")["case"]["status"] == "on_hold"
    assert _set_status(env, dropped, "cancelled")["case"]["status"] == "cancelled"
    _set_status(env, other, "on_hold")
    assert case_tool.main(["resume", held, "--as", "human:ops.duty", "--reason", "checked"]) == 0
    assert case_tool.main(["cancel", other, "--as", "human:ops.duty", "--reason", "withdrawn"]) == 0
    assert [env.adapter.get(i)["status"] for i in (held, dropped, other)] == ["open", "cancelled", "cancelled"]


# --- cancellation by an agent (XAIOS-372) ----------------------------------------------------
def test_an_agent_cancels_only_what_the_process_declares(env):
    """AC1: no step; a supervisor's rejection (blocked), also after the step was done again; another outcome;
    ``rejected`` that only holds.
    """
    no_step = env.case_id
    refused_by_supervisor, accepted = env.case("case-2"), env.case("case-3")
    purchase, closing = env.case("case-4", "p2p"), env.case("case-5", "r2r")
    _step_of(env, refused_by_supervisor, "quote", "blocked", "rejected")
    env.adapter.create(
        "exception",
        {"case_id": refused_by_supervisor, "process_id": "o2c", "step_id": "quote", "title": "check",
         "exception_type": "approval_rejected", "owner_role": "ops_duty"},
        "exception-1",
    )
    _step_of(env, accepted, "quote", "done", "accepted")
    _step_of(env, purchase, "budget_check", "done", "rejected", "p2p")
    _step_of(env, closing, "review_approval", "done", "rejected", "r2r")
    for case_id, actor in (
        (no_step, BOSS),
        (refused_by_supervisor, BOSS),
        (_reopened_and_accepted(env), BOSS),
        (accepted, BOSS),
        (purchase, "p2p-orchestrator"),
        (closing, "r2r-orchestrator"),
    ):
        env.refused(
            lambda c=case_id, a=actor: _set_status(env, c, "cancelled", a),
            "FORBIDDEN_TYPE",
            "cancel_case",
            chain_case=case_id,
        )
        assert env.adapter.get(case_id)["status"] == "open"


# --- rule 6: claim ---------------------------------------------------------------------------


# No lease at all is claimable since D35 (test_tracker_transitions.py); an unreadable one is not.


# --- acceptance scenarios --------------------------------------------------------------------
def test_create_step_and_repeat(env):
    fields = {"step_id": "inquiry", "title": "詢價", "summary_md": "內容"}
    first = env.create(fields=fields)
    item = first["item"]
    assert first["created"] is True
    assert (item["status"], item["role"], item["process_id"], item["case_id"]) == (
        "ready", "sales", "o2c", env.case_id,
    )
    assert (item["title"], item["summary_md"]) == ("詢價", "內容")
    records = env.records()
    assert [(r["kind"], r["step_id"]) for r in records] == [("work_item_change", "inquiry")]
    assert records[0]["data"] == {
        "operation": "create_item", "item_id": item["id"], "item_type": "step", "to_status": "ready",
        "outcome": None, "actor": BOSS, "run_id": "run-arg",
    }
    assert records[0]["run_id"] == "run-ctx"
    assert env.create(fields=fields) == {"item": item, "created": False}
    assert env.create(fields=fields, key="another") == {"item": item, "created": False}
    assert len(env.adapter.search(type="step")) == 1
    assert len(env.records()) == 1


def test_claim_sets_lease_and_status_in_one_write(env, monkeypatch):
    item_id = env.step()
    monkeypatch.setattr(env.adapter, "update", lambda *a, **k: pytest.fail("claim must be a single write"))
    item = env.claim(item_id)
    assert (item["status"], item["version"]) == ("in_progress", 2)
    assert item["lease"] == {
        "holder": SALES, "run_id": "run-arg", "expires_at": (NOW + timedelta(minutes=20)).isoformat(),
        "claimed_version": 2,
    }
    assert item == env.adapter.get(item_id)
    [record] = env.records()
    assert (record["kind"], record["step_id"]) == ("work_item_change", "inquiry")
    assert (record["data"]["operation"], record["data"]["to_status"]) == ("claim_item", "in_progress")
