"""Tracker rules 1-6 and the common write framework (XAIOS-55, tracker-service.md section 2).

Every refusal test breaks exactly one rule and checks the error code, that nothing in the
tracker changed, and that one ``guard_denial`` naming the rule was appended to a valid chain.
The roster and processes are the repository's real configuration; data lives in ``tmp_path``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.config import load_for_service
from aios.common.errors import ToolError
from aios.evidence import chain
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


# --- rule 1: identity ------------------------------------------------------------------------
@pytest.mark.parametrize("actor", ["stranger", "developer", "human:builder", "human:fin.mgr"])
def test_actor_outside_the_roster_cannot_create(env, actor):
    record = env.refused(lambda: env.create(actor=actor), "NOT_IN_ROSTER", "identity")
    assert record["data"] == {
        "tool": "create_item", "rule": "identity", "code": "NOT_IN_ROSTER", "actor": actor, "run_id": "run-arg",
    }


def test_actor_outside_the_roster_cannot_claim(env):
    item_id = env.step()
    record = env.refused(lambda: env.claim(item_id, actor="stranger"), "NOT_IN_ROSTER", "identity")
    assert (record["data"]["tool"], record["step_id"]) == ("claim_item", "inquiry")


# --- rule 2: type restriction ----------------------------------------------------------------
@pytest.mark.parametrize("item_type", ["approval", "case"])
def test_agents_cannot_create_approvals_or_cases(env, item_type):
    env.refused(lambda: env.create(type=item_type, fields={}), "FORBIDDEN_TYPE", "type_restriction")


@pytest.mark.parametrize("item_type", ["approval", "exception", "case"])
def test_only_steps_can_be_claimed(env, item_type):
    if item_type == "case":
        item_id = env.case_id
    else:
        item_id = env.adapter.create(item_type, {"case_id": env.case_id, "process_id": "o2c"}, item_type).item["id"]
    env.refused(lambda: env.claim(item_id), "FORBIDDEN_TYPE", "type_restriction")


# --- rule 3: the step exists -----------------------------------------------------------------
@pytest.mark.parametrize("step_id", ["no_such_step", "requisition"])  # the second belongs to p2p
def test_step_outside_the_process_is_unknown(env, step_id):
    env.refused(lambda: env.create(fields={"step_id": step_id}), "UNKNOWN_STEP", "step_exists")


def test_exception_about_an_unknown_step(env):
    fields = {"exception_type": "other", "step_id": "no_such_step"}
    env.refused(lambda: env.create(type="exception", fields=fields), "UNKNOWN_STEP", "step_exists")


# --- rule 4: dependencies --------------------------------------------------------------------
@pytest.mark.parametrize(
    ("status", "outcome"),
    [(None, None), ("ready", None), ("in_progress", None), ("blocked", None), ("cancelled", None),
     ("cancelled", "rejected")],
)
def test_unmet_dependency(env, status, outcome):
    if status is not None:
        env.step("inquiry", status, outcome=outcome)
    env.refused(lambda: env.create(fields={"step_id": "quote"}), "DEPENDENCIES_NOT_MET", "dependencies")


def test_every_dependency_must_be_met(env):
    env.step("shipment", "done")  # revenue_recognition needs shipment and invoice
    env.refused(
        lambda: env.create(fields={"step_id": "revenue_recognition"}), "DEPENDENCIES_NOT_MET", "dependencies"
    )
    env.step("invoice", "done")
    assert env.create(fields={"step_id": "revenue_recognition"})["created"] is True


@pytest.mark.parametrize(("status", "outcome"), [("done", None), ("cancelled", "skipped")])
def test_done_or_skipped_dependency_is_enough(env, status, outcome):
    env.step("inquiry", status, outcome=outcome)
    assert env.create(fields={"step_id": "quote"})["created"] is True


def test_dependency_of_another_case_does_not_count(env):
    env.step("inquiry", "done")
    other = env.case("case-2")
    env.refused(
        lambda: env.create(case_id=other, fields={"step_id": "quote"}),
        "DEPENDENCIES_NOT_MET", "dependencies", chain_case=other,
    )


# --- rule 5: creator -------------------------------------------------------------------------
@pytest.mark.parametrize("actor", [SALES, "p2p-orchestrator", "assurance-verifier"])
def test_only_the_process_orchestrator_creates_steps(env, actor):
    env.refused(lambda: env.create(actor=actor), "FORBIDDEN_TYPE", "creator")


@pytest.mark.parametrize("actor", ["p2p-orchestrator", "p2p-sourcing", "assurance-verifier"])
def test_agents_outside_the_process_cannot_open_exceptions(env, actor):
    env.refused(
        lambda: env.create(actor=actor, type="exception", fields={"exception_type": "other"}),
        "FORBIDDEN_TYPE", "creator",
    )


# --- rule 6: claim ---------------------------------------------------------------------------
@pytest.mark.parametrize("status", ["waiting", "awaiting_approval", "blocked", "done", "cancelled"])
def test_claim_in_a_status_that_cannot_be_claimed(env, status):
    # An expired lease left on the item must not make these statuses claimable.
    lease = {"holder": SALES, "run_id": "r", "expires_at": (NOW - timedelta(hours=1)).isoformat()}
    item_id = env.step(status=status, lease=lease)
    env.refused(lambda: env.claim(item_id), "INVALID_STATUS", "claim")


# No lease at all is claimable since D35 (test_tracker_transitions.py); an unreadable one is not.
@pytest.mark.parametrize(
    "lease", [{}, {"expires_at": "soon"}, {"expires_at": "2025-01-01T00:00:00"}]
)
def test_in_progress_without_a_readable_expired_lease_is_not_claimable(env, lease):
    item_id = env.step(status="in_progress", lease=lease)
    env.refused(lambda: env.claim(item_id), "INVALID_STATUS", "claim")


def test_claim_while_a_lease_is_valid(env):
    item_id = env.step()
    env.claim(item_id)
    env.clock.advance(timedelta(minutes=20))  # the last instant of the lease
    env.refused(lambda: env.claim(item_id), "ALREADY_CLAIMED", "claim")


@pytest.mark.parametrize("actor", ["o2c-credit", BOSS, "assurance-verifier", "p2p-sourcing"])
def test_claim_by_another_role(env, actor):
    item_id = env.step()
    env.refused(lambda: env.claim(item_id, actor=actor), "ROLE_MISMATCH", "claim")


def test_claim_by_the_same_role_name_of_another_process(env):
    item_id = env.adapter.create(
        "step", {"case_id": env.case_id, "process_id": "p2p", "step_id": "inquiry", "role": "sales"}, "p"
    ).item["id"]
    env.refused(lambda: env.claim(item_id), "ROLE_MISMATCH", "claim")


@pytest.mark.parametrize("kind", ["orchestrators", "verifiers"])
def test_only_a_role_agent_claims_even_with_a_matching_role_and_process(env, kind):
    # The real roster gives these kinds no matching role; the claim check must not rely on that.
    entry = {"id": "odd", "kind": kind, "role": "sales", "process_id": "o2c"}
    env.rules = TrackerRules(env.adapter, roster={"odd": entry}, processes={})
    item_id = env.step()
    env.refused(lambda: env.claim(item_id, actor="odd"), "ROLE_MISMATCH", "claim")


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


def test_existing_step_is_returned_even_if_it_was_not_created_by_this_key(env):
    item_id = env.step("inquiry")
    assert env.create()["item"]["id"] == item_id


def test_two_cases_may_use_the_same_key(env):
    other = env.case("case-2")
    mine, theirs = env.create(), env.create(case_id=other)
    assert mine["created"] and theirs["created"]
    assert (mine["item"]["case_id"], theirs["item"]["case_id"]) == (env.case_id, other)
    fields = {"exception_type": "other"}
    one = env.create(type="exception", fields=fields, key="same")
    two = env.create(type="exception", case_id=other, fields=fields, key="same")
    assert one["created"] and two["created"]
    assert two["item"]["case_id"] == other


@pytest.mark.parametrize("actor", [BOSS, SALES])
def test_open_an_exception(env, actor):
    fields = {"exception_type": "amount_mismatch", "step_id": "quote", "title": "t", "summary_md": "s"}
    result = env.create(actor=actor, type="exception", fields=fields)
    item = result["item"]
    assert result["created"] is True
    assert (item["status"], item["owner_role"], item["step_id"]) == ("open", "finance_manager", "quote")
    records = env.records()
    assert [(r["kind"], r["step_id"]) for r in records] == [("work_item_change", "quote"), ("exception", "quote")]
    assert records[1]["data"]["exception_type"] == "amount_mismatch"
    assert records[1]["data"]["owner_role"] == "finance_manager"
    assert env.create(actor=actor, type="exception", fields=fields)["created"] is False
    assert env.create(actor=actor, type="exception", fields=fields, key="second")["created"] is True
    assert chain.verify(env.case_id).ok


def test_undeclared_exception_type(env):
    for fields in ({"exception_type": "made_up"}, {}):
        env.refused(lambda f=fields: env.create(type="exception", fields=f), "SCHEMA_VIOLATION", "input")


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


def test_expired_lease_can_be_claimed_again(env):
    item_id = env.step()
    env.claim(item_id)
    env.clock.advance(timedelta(minutes=20, seconds=1))
    again = env.claim(item_id, run_id="run-2")
    assert (again["status"], again["version"], again["lease"]["run_id"]) == ("in_progress", 3, "run-2")


# --- input -----------------------------------------------------------------------------------
@pytest.mark.parametrize("minutes", [0, -1, 1.5, "20", True, None, 10**10, 10**30])
def test_bad_lease_minutes(env, minutes):
    item_id = env.step()
    env.refused(lambda: env.claim(item_id, minutes=minutes), "SCHEMA_VIOLATION", "input")


@pytest.mark.parametrize(
    "key", ["status", "case_id", "lease", "role", "facts", "decided_by", "action_ids", "process_id",
            "owner_role", "outcome", "exception_type"],
)
def test_fields_outside_the_allow_list(env, key):
    env.refused(lambda: env.create(fields={"step_id": "inquiry", key: "x"}), "SCHEMA_VIOLATION", "input")


@pytest.mark.parametrize("key", ["status", "owner_role", "resolution", "case_id"])
def test_exception_fields_outside_the_allow_list(env, key):
    fields = {"exception_type": "other", key: "x"}
    env.refused(lambda: env.create(type="exception", fields=fields), "SCHEMA_VIOLATION", "input")


@pytest.mark.parametrize(
    "arguments",
    [
        {"actor": None}, {"actor": ["o2c-orchestrator"]}, {"run_id": 7}, {"run_id": " "}, {"type": None},
        {"type": ["step"]}, {"type": "ticket"}, {"fields": []}, {"fields": "step_id"}, {"fields": {1: "x", "z": 2}},
        {"fields": {}}, {"fields": {"step_id": 3}}, {"fields": {"step_id": ["inquiry"]}},
        {"fields": {"step_id": "inquiry", "title": None}}, {"fields": {"step_id": "inquiry", "title": "\ud800"}},
        {"key": None}, {"key": ""},
    ],
)
def test_create_type_errors_are_schema_violations(env, arguments):
    env.refused(lambda: env.create(**arguments), "SCHEMA_VIOLATION", "input")


@pytest.mark.parametrize("case_id", ["missing", "../../x", "", None, 5, "\ud800"])
def test_unidentified_case_is_recorded_on_the_platform_chain(env, case_id):
    env.refused(
        lambda: env.rules.create_item(BOSS, "r", "step", case_id, {"step_id": "inquiry"}, "k"),
        "SCHEMA_VIOLATION", "input", chain_case="_platform",
    )


def test_case_id_that_is_not_a_case(env):
    item_id = env.step()
    env.refused(
        lambda: env.create(case_id=item_id), "SCHEMA_VIOLATION", "input", chain_case="_platform"
    )


@pytest.mark.parametrize("item_id", ["missing", None, 5, "\ud800"])
def test_claim_of_no_item(env, item_id):
    env.refused(lambda: env.claim(item_id), "SCHEMA_VIOLATION", "input", chain_case="_platform")


def test_unrecordable_actor_is_still_recorded(env):
    record = env.refused(lambda: env.create(actor="x\ud800" * 500), "SCHEMA_VIOLATION", "input")
    assert len(record["data"]["actor"]) < 2000


# --- common framework ------------------------------------------------------------------------
def _failing_append(monkeypatch, error: Exception) -> None:
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(chain, "append", fail)
    monkeypatch.setattr(chain, "_append_missing", fail)


@pytest.mark.parametrize("error", [OSError("disk full"), ToolError("TIMEOUT", "busy")])
def test_refusal_stands_when_evidence_cannot_be_written(env, monkeypatch, error):
    before = env.snapshot()
    _failing_append(monkeypatch, error)
    with pytest.raises(ToolError) as caught:
        env.create(actor="stranger")
    assert caught.value.code == "NOT_IN_ROSTER"
    assert env.snapshot() == before


@pytest.mark.parametrize(
    ("error", "code"),
    [(OSError("/secret/path"), "INTERNAL_ERROR"), (chain.ChainBroken("bad tail"), "CHAIN_BROKEN")],
)
def test_change_without_evidence_is_an_error_and_is_not_rolled_back(env, monkeypatch, error, code):
    item_id = env.step()
    _failing_append(monkeypatch, error)
    with pytest.raises(ToolError) as caught:
        env.claim(item_id)
    assert caught.value.code == code
    assert "/secret/path" not in caught.value.message
    assert env.adapter.get(item_id)["status"] == "in_progress"
    with pytest.raises(ToolError):
        env.create(type="exception", fields={"exception_type": "other"})
    assert len(env.adapter.search(type="exception")) == 1


def test_change_then_evidence_then_comment_and_the_item_is_read_again(env, monkeypatch):
    """The shared tail of every write (transition notes use it in XAIOS-72)."""
    item = env.adapter.get(env.step(status="in_progress"))
    order: list[str] = []
    real_append, real_comment = chain._append_missing, env.adapter.comment

    def append(*args, **kwargs):
        order.append("evidence")
        return real_append(*args, **kwargs)

    def comment(*args, **kwargs):
        order.append("comment")
        return real_comment(*args, **kwargs)

    monkeypatch.setattr(chain, "_append_missing", append)
    monkeypatch.setattr(env.adapter, "comment", comment)
    result = env.rules._record_change("claim_item", item, SALES, "r", note="備註")
    assert order == ["evidence", "comment"]
    assert result["version"] == item["version"] + 1 == env.adapter.get(item["id"])["version"]

    order.clear()
    _failing_append(monkeypatch, OSError("x"))
    with pytest.raises(ToolError):
        env.rules._record_change("claim_item", item, SALES, "r", note="no")
    assert order == []


def test_a_write_in_between_does_not_block_a_valid_claim(env, monkeypatch):
    item_id = env.step()
    real = env.adapter.transition

    def comment_first(*args, **kwargs):
        monkeypatch.setattr(env.adapter, "transition", real)
        env.adapter.comment(item_id, "note", author="human:someone")
        return real(*args, **kwargs)

    monkeypatch.setattr(env.adapter, "transition", comment_first)
    assert env.claim(item_id)["status"] == "in_progress"


def test_an_item_that_keeps_changing_is_a_conflict(env, monkeypatch):
    item_id = env.step()

    def conflict(*args, **kwargs):
        raise ToolError("CONFLICT", "stale")

    monkeypatch.setattr(env.adapter, "transition", conflict)
    env.refused(lambda: env.claim(item_id), "CONFLICT", "claim")


def test_contract_lists_the_codes_of_the_two_write_tools(env):
    tools = yaml.safe_load((REPO / "contracts" / "tracker.tools.yaml").read_text(encoding="utf-8"))["tools"]
    shared = {"NOT_IN_ROSTER", "FORBIDDEN_TYPE", "SCHEMA_VIOLATION", "CONFLICT", "CHAIN_BROKEN",
              "TRACKER_UNAVAILABLE", "TIMEOUT", "INTERNAL_ERROR"}
    # INVALID_STATUS: a step on a case that is not open (D36).
    assert set(tools["create_item"]["errors"]) == shared | {"UNKNOWN_STEP", "DEPENDENCIES_NOT_MET", "INVALID_STATUS"}
    assert set(tools["claim_item"]["errors"]) == shared | {"ROLE_MISMATCH", "ALREADY_CLAIMED", "INVALID_STATUS"}


# --- evidence that failed once is completed by the retry -------------------------------------
def _timeout_once(monkeypatch, kind: str) -> None:
    """The next write of a ``kind`` record times out; everything else goes through."""
    real, failed = chain._commit_record, []

    def commit(path, record, **kwargs):
        if record["kind"] == kind and not failed:
            failed.append(kind)
            raise ToolError("TIMEOUT", "chain lock busy")
        return real(path, record, **kwargs)

    monkeypatch.setattr(chain, "_commit_record", commit)


def _fails(call, code: str) -> None:
    with pytest.raises(ToolError) as caught:
        call()
    assert caught.value.code == code, caught.value


def _kinds(env) -> list[str]:
    assert chain.verify(env.case_id).ok
    return [r["kind"] for r in env.records()]


@pytest.mark.parametrize("path", ["existing_step", "adapter_replay"])
def test_retry_records_a_step_whose_evidence_timed_out(env, monkeypatch, path):
    _timeout_once(monkeypatch, "work_item_change")
    _fails(env.create, "TIMEOUT")
    [item] = env.adapter.search(type="step")
    if path == "adapter_replay":  # the search misses it, so the adapter answers created=False
        monkeypatch.setattr(env.adapter, "search", lambda **kwargs: [])
    env.adapter.transition(item["id"], "in_progress", item["version"])  # it has moved on since
    _timeout_once(monkeypatch, "work_item_change")
    _fails(env.create, "TIMEOUT")  # a repeat that cannot record must fail too
    assert env.create()["created"] is False
    assert env.create()["created"] is False
    assert _kinds(env) == ["work_item_change"]
    data = env.records()[0]["data"]
    assert (data["operation"], data["item_id"], data["to_status"], data["recovered"]) == (
        "create_item", item["id"], "ready", True,
    )


@pytest.mark.parametrize("failing", ["work_item_change", "exception"])  # both, or only the second
def test_retry_records_an_exception_whose_evidence_timed_out(env, monkeypatch, failing):
    def create():
        return env.create(type="exception", fields={"exception_type": "other"})

    _timeout_once(monkeypatch, failing)
    _fails(create, "TIMEOUT")
    assert _kinds(env) == ([] if failing == "work_item_change" else ["work_item_change"])
    assert create()["created"] is False
    assert create()["created"] is False
    assert _kinds(env) == ["work_item_change", "exception"]


def test_a_recovered_record_stored_as_a_blob_is_not_written_twice(env, monkeypatch):
    run_id = "r" * (chain.BLOB_THRESHOLD_BYTES + 1)
    _timeout_once(monkeypatch, "work_item_change")
    _fails(lambda: env.create(run_id=run_id), "TIMEOUT")
    env.create(run_id=run_id)
    env.create(run_id=run_id)
    assert _kinds(env) == ["work_item_change"]
    assert "_blob" in env.records()[0]["data"]


def test_retry_records_a_claim_whose_evidence_timed_out_and_is_still_refused(env, monkeypatch):
    item_id = env.step()
    _timeout_once(monkeypatch, "work_item_change")
    _fails(lambda: env.claim(item_id), "TIMEOUT")
    leased = env.adapter.get(item_id)
    env.clock.advance(timedelta(minutes=5))
    # Not the holder's run: only the denial is added.
    env.refused(lambda: env.claim(item_id, run_id="another-run"), "ALREADY_CLAIMED", "claim")
    _timeout_once(monkeypatch, "work_item_change")
    for _ in range(3):  # the first of these cannot record; the refusal stands all the same
        _fails(lambda: env.claim(item_id), "ALREADY_CLAIMED")
    assert env.adapter.get(item_id) == leased  # the lease was not extended
    assert sorted(_kinds(env)) == ["guard_denial"] * 4 + ["work_item_change"]
    [record] = env.records(kind="work_item_change")
    assert (record["data"]["operation"], record["data"]["run_id"], record["step_id"]) == (
        "claim_item", "run-arg", "inquiry",
    )


def test_a_later_lease_of_the_same_run_gets_its_own_claim_record(env, monkeypatch):
    item_id = env.step()
    env.claim(item_id)
    env.clock.advance(timedelta(minutes=21))
    _timeout_once(monkeypatch, "work_item_change")
    _fails(lambda: env.claim(item_id), "TIMEOUT")
    _fails(lambda: env.claim(item_id), "ALREADY_CLAIMED")
    assert sorted(_kinds(env)) == ["guard_denial", "work_item_change", "work_item_change"]


# --- case status (D36) -----------------------------------------------------------------------
NOT_OPEN = ["on_hold", "closed", "cancelled", "some_future_status", "OPEN"]


def _set_case(env, status: str) -> None:
    env.adapter.transition(env.case_id, status, env.adapter.get(env.case_id)["version"])


@pytest.mark.parametrize("status", NOT_OPEN)
def test_no_step_is_created_on_a_case_that_is_not_open(env, status):
    _set_case(env, status)
    env.refused(env.create, "INVALID_STATUS", "case_status")


@pytest.mark.parametrize("status", NOT_OPEN)
def test_no_step_is_claimed_on_a_case_that_is_not_open(env, status):
    item_id = env.step()
    _set_case(env, status)
    env.refused(lambda: env.claim(item_id), "INVALID_STATUS", "case_status")


def test_an_expired_lease_is_not_reclaimed_on_a_case_that_is_not_open(env):
    item_id = env.step()
    env.claim(item_id)
    env.clock.advance(timedelta(minutes=21))
    _set_case(env, "on_hold")
    env.refused(lambda: env.claim(item_id, run_id="run-2"), "INVALID_STATUS", "case_status")


@pytest.mark.parametrize("case_id", [None, "no-such-case"])
def test_a_step_whose_case_cannot_be_read_is_not_claimed(env, case_id):
    fields = {"process_id": "o2c", "step_id": "inquiry", "role": "sales"}
    if case_id is not None:
        fields["case_id"] = case_id
    item_id = env.adapter.create("step", fields, "orphan").item["id"]
    env.refused(lambda: env.claim(item_id), "INVALID_STATUS", "case_status", chain_case=case_id or "_platform")


@pytest.mark.parametrize("status", NOT_OPEN)
def test_exceptions_are_still_opened_on_a_case_that_is_not_open(env, status):
    _set_case(env, status)
    for expected in (True, False):  # the repeat is still answered too
        result = env.create(type="exception", fields={"exception_type": "other"})
        assert (result["created"], result["item"]["status"]) == (expected, "open")


def test_a_case_that_is_open_again_takes_step_work(env):
    _set_case(env, "on_hold")
    env.refused(env.create, "INVALID_STATUS", "case_status")
    _set_case(env, "open")
    assert env.claim(env.create()["item"]["id"])["status"] == "in_progress"


def test_a_case_put_on_hold_between_two_claim_attempts_stops_the_claim(env, monkeypatch):
    item_id = env.step()
    real = env.adapter.transition

    def transition(target, *args, **kwargs):
        if target != item_id:
            return real(target, *args, **kwargs)
        _set_case(env, "on_hold")
        raise ToolError("CONFLICT", "someone else wrote first")

    monkeypatch.setattr(env.adapter, "transition", transition)
    _fails(lambda: env.claim(item_id), "INVALID_STATUS")
    assert env.adapter.get(item_id)["status"] == "ready"


def test_repeated_create_on_a_held_case_recovers_the_record_and_is_refused(env, monkeypatch):
    _timeout_once(monkeypatch, "work_item_change")
    _fails(env.create, "TIMEOUT")
    _set_case(env, "on_hold")
    before = env.snapshot()
    _fails(env.create, "INVALID_STATUS")
    assert env.snapshot() == before
    assert _kinds(env) == ["work_item_change", "guard_denial"]
    assert env.records(kind="work_item_change")[0]["data"]["recovered"] is True
    env.refused(env.create, "INVALID_STATUS", "case_status")  # nothing left to recover


def test_repeated_claim_on_a_held_case_recovers_the_record_and_is_refused(env, monkeypatch):
    item_id = env.step()
    _timeout_once(monkeypatch, "work_item_change")
    _fails(lambda: env.claim(item_id), "TIMEOUT")
    _set_case(env, "on_hold")
    before = env.snapshot()
    _fails(lambda: env.claim(item_id), "INVALID_STATUS")
    assert env.snapshot() == before
    assert _kinds(env) == ["work_item_change", "guard_denial"]
    assert env.records(kind="work_item_change")[0]["data"]["recovered"] is True
    env.refused(lambda: env.claim(item_id), "INVALID_STATUS", "case_status")


def test_a_failed_recovery_does_not_replace_the_refusal(env, monkeypatch):
    env.create()
    _set_case(env, "closed")

    def broken(*args, **kwargs):
        raise OSError("disk")

    monkeypatch.setattr(chain, "_append_missing", broken)
    env.refused(env.create, "INVALID_STATUS", "case_status")


# --- concurrent claim ------------------------------------------------------------------------
# Each child reads the step, then waits until the other has read it too before writing, so the
# two claims really overlap.
_CLAIMER = """
import sys, time
from pathlib import Path
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common.config import load_for_service
from aios.common.errors import ToolError
from aios.tracker.rules import TrackerRules

item_id, gate, me = sys.argv[1], Path(sys.argv[2]), sys.argv[3]
config = load_for_service()
adapter = LocalTrackerAdapter()
real = adapter.transition

def transition(*args, **kwargs):
    adapter.transition = real
    (gate / me).touch()
    deadline = time.monotonic() + 60
    while len(list(gate.iterdir())) < 2:
        if time.monotonic() > deadline:
            raise SystemExit("the other claimer never arrived")
        time.sleep(0.01)
    return real(*args, **kwargs)

adapter.transition = transition
try:
    TrackerRules(adapter, roster=config.roster, processes=config.processes).claim_item(
        "o2c-sales", "run-" + me, item_id, 20
    )
    print("OK")
except ToolError as exc:
    print(exc.code)
"""


def test_two_processes_claim_the_same_step(env, tmp_path):
    item_id = env.step()
    gate = tmp_path / "gate"
    gate.mkdir()
    child_env = {**os.environ, "PYTHONPATH": str(REPO / "services")}
    children = [
        subprocess.Popen(
            [sys.executable, "-c", _CLAIMER, item_id, str(gate), name],
            env=child_env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        for name in ("a", "b")
    ]
    results = []
    deadline = time.monotonic() + 90
    try:
        for child in children:
            out, err = child.communicate(timeout=max(1.0, deadline - time.monotonic()))
            assert child.returncode == 0, err
            results.append(out.strip())
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
    assert sorted(results) == ["ALREADY_CLAIMED", "OK"]
    assert env.adapter.get(item_id)["version"] == 2
    assert sorted(r["kind"] for r in env.records()) == ["guard_denial", "work_item_change"]
    assert chain.verify(env.case_id).ok
