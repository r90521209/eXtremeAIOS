"""``Gateway.precheck_submission`` (XAIOS-61, gateway.md section 3, rules 0 to 8 in order).

Records are written straight into the store (no simulation), so the checks are exercised on their
own; the configuration is the repository's, tracker, evidence and store live in ``tmp_path``.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MappingProxyType
from typing import Any

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.gateway import engine, submission
from aios.gateway.store import ActionStoreError

TENANT = "demo-tw-mfg"
SALES = "o2c-sales"
OTHER = "o2c-sales-other"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
ACTION = "quote.issue"
RATIONALE = "customer asked for it"


class Tracker:
    def __init__(self, adapter: LocalTrackerAdapter) -> None:
        self.adapter = adapter
        self.failure: Exception | None = None

    def get_item(self, item_id: str) -> dict[str, Any]:
        if self.failure is not None:
            raise self.failure
        return {"item": self.adapter.get(item_id), "comments": []}


class Erp:
    def preview(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the ERP adapter must not be used")


class Env:
    def __init__(self, data_dir: Path, ticking: clock.FixedClock) -> None:
        self.data_dir = data_dir
        self.clock = ticking
        self.adapter = LocalTrackerAdapter()
        self.tracker = Tracker(self.adapter)
        self.gateway = engine.start(erp=Erp(), tracker=self.tracker)
        self.case_id = self.case("case-1")
        self.step_id = self.step()
        self.count = 0

    def case(self, key: str) -> str:
        return self.adapter.create("case", {"process_id": "o2c", "title": key}, key).item["id"]

    def step(self, key: str = "s", **changes: Any) -> str:
        lease = {"holder": SALES, "run_id": "run-claim", "expires_at": (NOW + timedelta(minutes=90)).isoformat()}
        fields = {"case_id": self.case_id, "process_id": "o2c", "step_id": "quote", "role": "sales",
                  "status": "in_progress", "lease": lease, **changes}
        return self.adapter.create("step", fields, key).item["id"]

    def record(self, *, evidence: bool = True, **changes: Any) -> dict[str, Any]:
        """Write a request straight into the store (``simulated`` or ``rejected`` are the legal starts)."""
        self.count += 1
        record = {
            "action_id": f"A-{self.count}", "tenant_id": TENANT, "case_id": self.case_id,
            "step_item_id": self.step_id, "action_type": ACTION, "actor": SALES, "run_id": "run-sim",
            "state": "simulated", "payload": {"k": 1}, "payload_hash": "h" * 64, "policy_version": "v1",
            "created_at": NOW.isoformat(), **changes,
        }
        stored = self.gateway.store.create(record)
        if evidence and stored["state"] == "simulated":
            self.evidence(stored)
        return stored

    def evidence(self, record: dict[str, Any], *, policy: bool = True, simulation: bool = True) -> None:
        """Write the evidence ``simulate_action`` leaves for a request (XAIOS-109: submit needs it)."""
        for kind, wanted, data in (
            ("policy_evaluation", policy, {"action_type": record["action_type"], "run_id": record["run_id"]}),
            ("simulation", simulation, {"action_type": record["action_type"], "payload_hash": record["payload_hash"],
                                        "state": "simulated", "run_id": record["run_id"]}),
        ):
            if wanted:
                chain.append(record["case_id"], kind, {"type": "agent", "id": record["actor"]}, f"{kind} fixture",
                             data=data, action_id=record["action_id"])

    def move(self, record: dict[str, Any], state: str) -> None:
        """Put a record into any state directly in the database (test setup only)."""
        db = sqlite3.connect(self.data_dir / "gateway" / "actions.sqlite")
        try:
            row = db.execute("SELECT record FROM action_requests WHERE action_id=?", (record["action_id"],))
            body = json.loads(row.fetchone()[0])
            body["state"] = state
            db.execute("UPDATE action_requests SET state=?, record=? WHERE action_id=?",
                       (state, json.dumps(body), record["action_id"]))
            db.commit()
        finally:
            db.close()

    def args(self, record: dict[str, Any] | None = None, **changes: Any) -> dict[str, Any]:
        return {"actor": SALES, "run_id": "run-arg", "action_id": (record or {}).get("action_id", "A-1"),
                "rationale": RATIONALE, **changes}

    def snapshot(self) -> Any:
        db = sqlite3.connect(self.data_dir / "gateway" / "actions.sqlite")
        try:
            return (db.execute("SELECT * FROM action_requests ORDER BY rowid").fetchall(),
                    db.execute("SELECT * FROM state_history ORDER BY seq").fetchall(),
                    chain.read(self.case_id), chain.read("_platform"))
        finally:
            db.close()

    def refused(self, code: str, rule: str | None, record: dict[str, Any] | None = None, *,
                chain_case: str | None = None, **changes: Any) -> list[dict[str, Any]]:
        """Refused with ``code``; the only new evidence is one guard_denial of ``rule`` (none if None)."""
        chain_case = chain_case or self.case_id
        before_chain, before = len(chain.read(chain_case)), self.snapshot()
        with pytest.raises(ToolError) as caught:
            self.gateway.precheck_submission(**self.args(record, **changes))
        assert caught.value.code == code, caught.value
        new = chain.read(chain_case)[before_chain:]
        if rule is None:
            assert self.snapshot() == before
            return new
        assert [r["kind"] for r in new] == ["guard_denial"]
        data = new[0]["data"]
        assert (data["tool"], data["rule"], data["code"]) == ("submit_action", rule, code)
        for key, default in (("actor", SALES), ("run_id", "run-arg")):
            sent = changes.get(key, default)
            assert data[key] == (sent if isinstance(sent, str) and sent.isascii() else data[key])
            assert isinstance(data[key], str)
        assert chain.verify(chain_case).ok
        assert self.snapshot()[:2] == before[:2]  # records and history unchanged
        return new

    def passes(self, record: dict[str, Any], **changes: Any) -> None:
        """The legal call: returns the stored record and writes nothing."""
        before = self.snapshot()
        result = self.gateway.precheck_submission(**self.args(record, **changes))
        assert result == self.gateway.store.get(record["action_id"])
        assert self.snapshot() == before

    def downgrade(self, content: str) -> None:
        (self.data_dir / "gateway" / "autonomy_state.json").write_text(content, encoding="utf-8")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    with clock.use_clock(clock.FixedClock(NOW)) as ticking:
        yield Env(tmp_path / TENANT, ticking)
    context._reset_for_tests()


# --- the legal path ------------------------------------------------------------------------
def test_a_legal_call_returns_the_record_and_writes_nothing(env):
    env.passes(env.record())


def test_exactly_60_minutes_is_still_allowed(env):
    record = env.record()
    env.clock.advance(timedelta(minutes=60))
    env.passes(record)


# --- rule 0 --------------------------------------------------------------------------------
def test_suspended_refuses_first_without_evidence_and_without_changes(env):
    record = env.record()
    (env.data_dir / "gateway" / "suspended.json").write_text("{}", encoding="utf-8")
    env.refused("SUSPENDED", None, record)
    env.refused("SUSPENDED", None, record, actor="  ")  # before the input check


# --- rule 1 --------------------------------------------------------------------------------
@pytest.mark.parametrize("field", ["actor", "run_id", "action_id", "rationale"])
@pytest.mark.parametrize("value", ["", "  \t", None, 7, ["x"], "\ud800"])
def test_a_field_that_is_not_text_is_a_schema_violation(env, field, value):
    record = env.record()
    # a bad action_id names no record, so its denial goes to _platform
    chain_case = "_platform" if field == "action_id" else env.case_id
    env.refused("SCHEMA_VIOLATION", "input", record, chain_case=chain_case, **{field: value})


# --- rule 2 --------------------------------------------------------------------------------
def test_an_unknown_action_is_not_simulated_and_the_denial_is_on_the_platform_chain(env):
    env.record()
    env.refused("NOT_SIMULATED", "exists", action_id="A-NOPE", chain_case="_platform")


# --- rules 3 and 4 -------------------------------------------------------------------------
def test_another_actors_action_is_an_actor_mismatch(env):
    env.refused("ACTOR_MISMATCH", "actor", env.record(), actor=OTHER)


def test_another_actors_rejected_action_is_an_actor_mismatch_not_a_state_error(env):
    env.refused("ACTOR_MISMATCH", "actor", env.record(state="rejected"), actor=OTHER)


def test_a_rejected_record_is_not_simulated(env):
    env.refused("NOT_SIMULATED", "state", env.record(state="rejected"))


@pytest.mark.parametrize(
    "state",
    ["pending_approval", "approved", "executing", "executed", "verified", "failed", "compensated", "denied"],
)
def test_a_state_that_is_not_simulated_is_not_simulated(env, state):
    record = env.record()
    env.move(record, state)
    env.refused("NOT_SIMULATED", "state", record)


def test_an_expired_record_is_simulation_expired_and_stays_as_it_is(env):
    record = env.record()
    env.gateway.store.transition(record["action_id"], "simulated", "expired")
    env.refused("SIMULATION_EXPIRED", "state", record)
    assert [h["to_state"] for h in env.gateway.store.history(record["action_id"])] == ["simulated", "expired"]


# --- rule 5 --------------------------------------------------------------------------------
def test_over_60_minutes_expires_the_request_with_evidence(env):
    record = env.record()
    env.clock.advance(timedelta(minutes=60, seconds=1))
    before = len(chain.read(env.case_id))
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_submission(**env.args(record))
    assert caught.value.code == "SIMULATION_EXPIRED"
    assert env.gateway.store.get(record["action_id"])["state"] == "expired"
    assert [(h["from_state"], h["to_state"]) for h in env.gateway.store.history(record["action_id"])] == [
        (None, "simulated"), ("simulated", "expired")]
    new = chain.read(env.case_id)[before:]
    assert [r["kind"] for r in new] == ["simulation", "guard_denial"]
    assert new[0]["action_id"] == record["action_id"]
    assert new[0]["data"] == {"action_type": ACTION, "payload_hash": "h" * 64, "state": "expired",
                              "reason": "older than 60 minutes at submit", "run_id": "run-sim"}
    assert new[1]["data"]["rule"] == "age"
    assert chain.verify(env.case_id).ok


def test_expire_request_only_moves_a_simulated_record(env):
    record = env.record(state="rejected")
    before = env.snapshot()
    with pytest.raises(ActionStoreError):
        submission.expire_request(env.gateway, record, "x")
    assert env.snapshot() == before


# --- rule 6 --------------------------------------------------------------------------------
@pytest.mark.parametrize("situation", ["not in progress", "other holder", "lease expired", "other case"])
def test_a_step_the_actor_does_not_hold_is_step_not_claimed(env, situation):
    lease = {"holder": SALES, "run_id": "r", "expires_at": (NOW + timedelta(minutes=90)).isoformat()}
    if situation == "not in progress":
        step = env.step("s3", status="ready", lease=None)
    elif situation == "other holder":
        step = env.step("s3", lease={**lease, "holder": OTHER})
    elif situation == "lease expired":
        step = env.step("s3", lease={**lease, "expires_at": (NOW - timedelta(minutes=1)).isoformat()})
    else:
        step = env.adapter.create(
            "step",
            {"case_id": env.case("case-2"), "process_id": "o2c", "step_id": "quote", "role": "sales",
             "status": "in_progress", "lease": lease},
            "s2",
        ).item["id"]
    env.refused("STEP_NOT_CLAIMED", "step_claim", env.record(step_item_id=step))


# --- rule 7 --------------------------------------------------------------------------------
def test_a_level_1_action_cannot_be_submitted(env):
    record = env.record()
    env.downgrade(json.dumps({ACTION: 1}))
    new = env.refused("AUTONOMY_LEVEL", "autonomy", record)
    assert new[0]["data"]["level"] == 1


def test_the_level_rule_comes_from_the_tenant_not_from_the_number_1(env, monkeypatch):
    record = env.record()
    rules = {**env.gateway.autonomy["level_rules"], "3": {"agent_may_submit": False, "allowed_gate_modes": []}}
    monkeypatch.setattr(env.gateway, "autonomy", {**env.gateway.autonomy, "level_rules": rules})
    env.refused("AUTONOMY_LEVEL", "autonomy", record)


@pytest.mark.parametrize("content", ["not json", "[]", json.dumps({ACTION: 9})])
def test_an_unreadable_downgrade_state_is_autonomy_level(env, content):
    record = env.record()
    env.downgrade(content)
    new = env.refused("AUTONOMY_LEVEL", "autonomy", record)
    assert new[0]["data"]["reason"] == "state_unreadable"


# --- rule 8 --------------------------------------------------------------------------------
@pytest.fixture
def sod(env, monkeypatch):
    actions = dict(env.gateway.actions)
    actions[ACTION] = {**actions[ACTION], "separation_of_duties": ["message.send"]}
    monkeypatch.setattr(env.gateway, "actions", MappingProxyType(actions))
    return env


@pytest.mark.parametrize("state", ["simulated", "rejected", "expired", "approved", "denied"])
def test_separation_of_duties_refuses_the_same_actor_in_any_state(sod, state):
    earlier = sod.record(action_type="message.send", state="rejected" if state == "rejected" else "simulated")
    if state not in ("simulated", "rejected"):
        sod.move(earlier, state)
    sod.refused("SEPARATION_OF_DUTIES", "separation_of_duties", sod.record())


def test_separation_of_duties_ignores_other_cases_other_actors_and_other_types(sod):
    sod.record(action_type="message.send", case_id=sod.case("case-2"))
    sod.record(action_type="message.send", actor=OTHER)
    sod.record()  # same type as the submitted one, not in the list
    sod.passes(sod.record())


def test_separation_of_duties_reads_requests_and_not_the_roster(sod, monkeypatch):
    sod.record(action_type="message.send")
    record = sod.record()
    monkeypatch.setattr(sod.gateway, "roster", {})
    sod.refused("SEPARATION_OF_DUTIES", "separation_of_duties", record)


# --- order ---------------------------------------------------------------------------------
def test_the_actor_check_comes_before_age_and_autonomy(env):
    record = env.record()
    env.downgrade(json.dumps({ACTION: 1}))
    env.clock.advance(timedelta(hours=2))
    env.refused("ACTOR_MISMATCH", "actor", record, actor=OTHER)
    assert env.gateway.store.get(record["action_id"])["state"] == "simulated"  # not expired by the foreign call


def test_age_comes_before_the_step_and_the_step_before_the_level(env):
    record = env.record(step_item_id=env.step("s3", status="ready", lease=None))
    env.downgrade(json.dumps({ACTION: 1}))
    env.refused("STEP_NOT_CLAIMED", "step_claim", record)  # before autonomy
    env.clock.advance(timedelta(hours=2))
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_submission(**env.args(record))
    assert caught.value.code == "SIMULATION_EXPIRED"  # before the step
    assert [r["data"]["rule"] for r in chain.read(env.case_id, kinds=["guard_denial"])] == ["step_claim", "age"]


# --- failures ------------------------------------------------------------------------------
def test_a_denial_that_cannot_be_written_is_still_the_same_refusal(env, monkeypatch, capsys):
    def broken(*args: Any, **kwargs: Any) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(chain, "append", broken)
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_submission(**env.args(action_id="A-NOPE"))
    assert caught.value.code == "NOT_SIMULATED"
    assert "guard_denial evidence not written" in capsys.readouterr().err


def test_tracker_unavailable_is_passed_on_unchanged(env):
    record = env.record()
    before = env.snapshot()
    env.tracker.failure = ToolError("TRACKER_UNAVAILABLE", "down")
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_submission(**env.args(record))
    assert caught.value.code == "TRACKER_UNAVAILABLE"
    assert env.snapshot() == before


def test_an_unexpected_error_is_internal_error_without_details_and_with_exception_evidence(env, monkeypatch):
    record = env.record()

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("secret /var/path")

    actions = dict(env.gateway.actions)
    actions[ACTION] = {**actions[ACTION], "separation_of_duties": ["message.send"]}
    monkeypatch.setattr(env.gateway, "actions", MappingProxyType(actions))
    monkeypatch.setattr(env.gateway.store, "list_for_case", boom)
    before = env.snapshot()
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_submission(**env.args(record))
    assert caught.value.code == "INTERNAL_ERROR"
    assert "secret" not in str(caught.value) and "/var" not in str(caught.value)
    after = env.snapshot()
    assert after[:2] == before[:2]
    assert [r["kind"] for r in after[2][len(before[2]):]] == ["exception"]


def test_a_store_error_while_reading_is_internal_error(env, monkeypatch):
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise sqlite3.OperationalError("locked")

    monkeypatch.setattr(env.gateway.store, "get", boom)
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_submission(**env.args(action_id="A-1"))
    assert caught.value.code == "INTERNAL_ERROR"


def test_list_for_case_is_read_only_and_filters_by_case_and_type(env):
    env.record(action_type="message.send")
    env.record()
    env.record(action_type="message.send", case_id=env.case("case-2"))
    before = env.snapshot()
    found = env.gateway.store.list_for_case(env.case_id, ["message.send"])
    assert [r["action_id"] for r in found] == ["A-1"]
    assert env.gateway.store.list_for_case(env.case_id, []) == []
    assert env.snapshot() == before


# --- the read-only connection of list_for_case ---------------------------------------------------
_ODD_NAMES = ["a b", "a#b", "a%41b", "a b#c%41d"] + ([] if sys.platform == "win32" else ["a?b", "a b#c?d%41"])


@pytest.mark.parametrize("name", _ODD_NAMES)
def test_list_for_case_reads_the_right_database_under_an_odd_data_dir(tmp_path, monkeypatch, name):
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / name))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    try:
        with clock.use_clock(clock.FixedClock(NOW)):
            odd = Env(tmp_path / name / TENANT, clock.FixedClock(NOW))
            odd.record(action_type="message.send")
            assert [r["action_id"] for r in odd.gateway.store.list_for_case(odd.case_id, ["message.send"])] == ["A-1"]
            odd.gateway.store.path.unlink()
            with pytest.raises(sqlite3.OperationalError):
                odd.gateway.store.list_for_case(odd.case_id, ["message.send"])
    finally:
        context._reset_for_tests()
