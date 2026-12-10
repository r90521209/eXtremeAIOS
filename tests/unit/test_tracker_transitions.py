"""Tracker step transitions and step leases (XAIOS-72; tracker-service.md section 2, D35, D37).

Same conventions as ``test_tracker_rules``: a refusal changes nothing in the tracker and leaves
one ``guard_denial`` naming the rule on a valid chain. Configuration is the repository's real
one; gateway action states are a dictionary; facts are placed with the adapter's ``set_facts``.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import yaml
from aios.common.config import load_for_service
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.tracker.rules import TrackerRules
from test_tracker_rules import (
    BOSS,
    NOW,
    REPO,
    SALES,
    _failing_append,
    _set_case,
    _timeout_once,
    env,  # noqa: F401 - fixture
)

CONTRACT = yaml.safe_load((REPO / "contracts" / "tracker.tools.yaml").read_text(encoding="utf-8"))
TABLE = CONTRACT["model"]["transitions"]["step"]
STATUSES = CONTRACT["model"]["statuses"]["step"]
# D42: no agent may move a step to awaiting_approval (the refusal comes before every other check), so
# the tests of the other rules walk the in_progress targets an agent can reach.
AGENT_TARGETS = [target for target in TABLE["in_progress"] if target != "awaiting_approval"]
MOVES = [(source, target) for source, targets in TABLE.items() for target in targets]
# What the inquiry step must have produced; requested_date may be null by its facts schema.
INQUIRY = {"customer_id": "C-1", "items": [{"product_id": "P", "qty": 1}], "requested_date": None, "is_complete": True}


@pytest.fixture(scope="module")
def loaded() -> dict:
    """The configuration, read once: it is read-only and validating it is slow."""
    return {}


@pytest.fixture
def t(env, loaded):  # noqa: F811
    config = loaded.get("config") or loaded.setdefault("config", load_for_service())
    env.actions = {}
    env.config = config
    env.rules = TrackerRules(
        env.adapter,
        roster=config.roster,
        processes=config.processes,
        business_rules=config.tenant["business_rules"],
        action_state=env.actions.__getitem__,
    )
    return env


def move(t, item_id, to, actor=SALES, *, version=None, note="備註", run_id="run-arg", **extra):
    version = t.adapter.get(item_id)["version"] if version is None else version
    return t.rules.transition_item(actor, run_id, item_id, to, version, note=note, **extra)["item"]


def leased(t, step_id="inquiry", **fields) -> str:
    item_id = t.step(step_id, **fields)
    t.claim(item_id)
    return item_id


def lease_of(holder=SALES, expires=NOW + timedelta(hours=1)) -> dict:
    return {"holder": holder, "run_id": "r", "expires_at": expires.isoformat()}


def set_facts(t, facts) -> None:
    t.adapter.set_facts(t.case_id, facts, t.adapter.get(t.case_id)["version"])


def with_actions(t, *states) -> str:
    """A leased inquiry step with its facts recorded and one action per state ('?' = unknown)."""
    ids = [f"act-{number}" for number in range(len(states))]
    t.actions.update({a: state for a, state in zip(ids, states, strict=True) if state != "?"})
    set_facts(t, {"inquiry": INQUIRY})
    return leased(t, action_ids=ids or None)


def exception_for(t, step_id="inquiry", *, resolved=False, key="e1") -> str:
    fields = {"exception_type": "other", "step_id": step_id}
    item = t.create(type="exception", fields=fields, key=key)["item"]
    if resolved:
        t.adapter.transition(item["id"], "resolved", item["version"])
    return item["id"]


def changes(t) -> list[dict]:
    return [r for r in t.records(kind="work_item_change") if r["data"]["operation"] == "transition_item"]


def claims(t) -> list[dict]:
    return [r for r in t.records(kind="work_item_change") if r["data"]["operation"] == "claim_item"]


# --- rule 1: identity ------------------------------------------------------------------------
@pytest.mark.parametrize("actor", ["stranger", "human:fin.mgr", "developer"])
def test_actor_outside_the_roster(t, actor):
    item_id = leased(t)
    record = t.refused(lambda: move(t, item_id, "ready", actor), "NOT_IN_ROSTER", "identity")
    assert record["data"] == {
        "tool": "transition_item", "rule": "identity", "code": "NOT_IN_ROSTER", "actor": actor, "run_id": "run-arg",
    }
    assert record["step_id"] == "inquiry"


# --- rule 2: type restriction ----------------------------------------------------------------
@pytest.mark.parametrize(
    ("item_type", "to"), [("approval", "approved"), ("exception", "resolved"), ("case", "on_hold")]
)
@pytest.mark.parametrize("actor", [SALES, BOSS])
def test_only_steps_are_transitioned(t, item_type, to, actor):
    if item_type == "case":
        item_id = t.case_id
    else:
        item_id = t.adapter.create(item_type, {"case_id": t.case_id, "process_id": "o2c"}, item_type).item["id"]
    t.refused(lambda: move(t, item_id, to, actor), "FORBIDDEN_TYPE", "type_restriction")


# --- rule 7: transition table ----------------------------------------------------------------
@pytest.mark.parametrize(
    ("source", "target"),
    [
        (s, to)
        for s in STATUSES
        for to in [*STATUSES, "nowhere"]
        if to not in TABLE.get(s, []) and to != "awaiting_approval"  # D42: FORBIDDEN_TYPE, see test_xaios121
    ],
)
def test_moves_outside_the_table(t, source, target):
    item_id = t.step(status=source, lease=lease_of() if source == "in_progress" else None)
    t.refused(lambda: move(t, item_id, target), "INVALID_TRANSITION", "transition")


# --- rule 8: who may move --------------------------------------------------------------------
@pytest.mark.parametrize(
    "lease",
    [None, lease_of(expires=NOW - timedelta(seconds=1)), lease_of("o2c-credit"), {"holder": SALES}, "junk"],
    ids=["no-lease", "expired", "held-by-another", "unreadable", "not-a-lease"],
)
@pytest.mark.parametrize("target", TABLE["in_progress"])
def test_role_agent_needs_its_own_valid_lease(t, lease, target):
    item_id = t.step(status="in_progress", lease=lease)
    t.refused(lambda: move(t, item_id, target), "FORBIDDEN_TYPE", "actor")


def test_a_lease_is_valid_to_its_last_instant(t):
    item_id = leased(t)
    t.clock.advance(timedelta(minutes=20))
    assert move(t, item_id, "ready")["status"] == "ready"


@pytest.mark.parametrize("source", ["waiting", "awaiting_approval"])
@pytest.mark.parametrize("actor", ["o2c-credit", "p2p-sourcing", "p2p-orchestrator", BOSS, "assurance-verifier"])
def test_resume_only_by_the_matching_role_agent(t, source, actor):
    item_id = t.step(status=source)
    t.refused(lambda: move(t, item_id, "in_progress", actor), "FORBIDDEN_TYPE", "actor")


@pytest.mark.parametrize("source", ["waiting", "awaiting_approval"])
def test_same_role_name_of_another_process_cannot_resume(t, source):
    item_id = t.adapter.create(
        "step", {"case_id": t.case_id, "process_id": "p2p", "step_id": "inquiry", "role": "sales", "status": source},
        "p",
    ).item["id"]
    t.refused(lambda: move(t, item_id, "in_progress"), "FORBIDDEN_TYPE", "actor")


@pytest.mark.parametrize("source", ["waiting", "awaiting_approval", "blocked", "ready"])
@pytest.mark.parametrize("lease", [None, lease_of()], ids=["no-lease", "leftover-lease"])
def test_role_agent_makes_no_other_move_outside_in_progress(t, source, lease):
    # D35, D37: a leftover lease on a step that is not in_progress gives no right either.
    item_id = t.step(status=source, lease=lease)
    for target in TABLE[source]:
        if (source, target) not in {("waiting", "in_progress"), ("awaiting_approval", "in_progress")}:
            t.refused(lambda to=target: move(t, item_id, to), "FORBIDDEN_TYPE", "actor")


@pytest.mark.parametrize(
    ("actor", "source", "target"),
    [
        (actor, source, target)
        for actor in (BOSS, "assurance-verifier")
        for source, target in MOVES
        # Allowed to the orchestrator once the exceptions are resolved.
        if (actor, source, target) != (BOSS, "blocked", "ready")
    ],
)
def test_orchestrator_and_verifier_make_no_other_move(t, source, target, actor):
    exception_for(t, resolved=True)
    item_id = t.step(status=source, lease=lease_of(actor) if source == "in_progress" else None)
    t.refused(lambda: move(t, item_id, target, actor), "FORBIDDEN_TYPE", "actor")


@pytest.mark.parametrize("outcome", [None, "rejected"])
def test_orchestrator_cancels_a_ready_step_only_as_skipped(t, outcome):
    set_facts(t, {"quote": {"amount_twd": 1}})
    item_id = t.step("contract")
    t.refused(lambda: move(t, item_id, "cancelled", BOSS, outcome=outcome), "FORBIDDEN_TYPE", "actor")


def test_orchestrator_of_another_process_cannot_skip(t):
    set_facts(t, {"quote": {"amount_twd": 1}})
    item_id = t.step("contract")
    t.refused(
        lambda: move(t, item_id, "cancelled", "p2p-orchestrator", outcome="skipped"), "FORBIDDEN_TYPE", "actor"
    )


# --- blocked -> ready ------------------------------------------------------------------------
def test_blocked_step_is_reopened_when_every_exception_is_resolved(t):
    exception_for(t, resolved=True)
    exception_for(t, resolved=True, key="e2")
    exception_for(t, "quote", key="other-step")  # an open one of another step does not count
    item_id = t.step(status="blocked")
    assert move(t, item_id, "ready", BOSS)["status"] == "ready"


@pytest.mark.parametrize("situation", ["none", "one-open", "only-another-step", "only-another-case"])
def test_blocked_step_is_not_reopened_without_resolved_exceptions(t, situation):
    if situation == "one-open":
        exception_for(t, resolved=True)
        exception_for(t, key="e2")
    elif situation == "only-another-step":
        exception_for(t, "quote", resolved=True)
    elif situation == "only-another-case":
        other = t.case("case-2")
        item = t.create(
            type="exception", case_id=other, fields={"exception_type": "other", "step_id": "inquiry"}
        )["item"]
        t.adapter.transition(item["id"], "resolved", item["version"])
    item_id = t.step(status="blocked")
    t.refused(lambda: move(t, item_id, "ready", BOSS), "FORBIDDEN_TYPE", "actor")


# --- rule 9: skip ----------------------------------------------------------------------------
@pytest.mark.parametrize("amount", [1, "threshold"])
def test_skip_a_contract_and_then_create_the_order(t, amount):
    threshold = t.config.tenant["business_rules"]["contract"]["skip_when_amount_twd_lte"]
    set_facts(t, {"quote": {"amount_twd": threshold if amount == "threshold" else amount}})
    item_id = t.step("contract")
    item = move(t, item_id, "cancelled", BOSS, outcome="skipped")
    assert (item["status"], item["outcome"], item["lease"]) == ("cancelled", "skipped", None)
    assert (changes(t)[0]["data"]["outcome"], changes(t)[0]["step_id"]) == ("skipped", "contract")
    assert t.create(fields={"step_id": "order"})["created"] is True


@pytest.mark.parametrize(
    ("step_id", "facts"),
    [
        ("contract", {"quote": {"amount_twd": 200001}}),  # does not hold
        ("contract", {}),  # fact missing (D28)
        ("contract", {"quote": {"amount_twd": None}}),
        ("contract", {"quote": {"amount_twd": "1"}}),  # evaluation error
        ("inquiry", {"quote": {"amount_twd": 1}}),  # no skip_when
        ("no_such_step", {"quote": {"amount_twd": 1}}),
    ],
)
def test_skip_that_is_not_allowed(t, step_id, facts):
    set_facts(t, facts)
    item_id = t.step(step_id)
    t.refused(lambda: move(t, item_id, "cancelled", BOSS, outcome="skipped"), "INVALID_TRANSITION", "skip")


def test_skip_without_the_tenant_rules_is_refused(t):
    set_facts(t, {"quote": {"amount_twd": 1}})
    t.rules = TrackerRules(t.adapter, roster=t.config.roster, processes=t.config.processes)
    item_id = t.step("contract")
    t.refused(lambda: move(t, item_id, "cancelled", BOSS, outcome="skipped"), "INVALID_TRANSITION", "skip")


@pytest.mark.parametrize("target", AGENT_TARGETS)
def test_skipped_is_only_for_ready_to_cancelled(t, target):
    # Everything else about the move is legal, and the skip condition itself holds.
    set_facts(t, {"quote": {"amount_twd": 1}, "contract": {"id": "K", "signed_at": None}})
    item_id = leased(t, "contract")
    t.refused(lambda: move(t, item_id, target, outcome="skipped"), "INVALID_TRANSITION", "skip")


# --- rule 10: completion ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "states",
    [
        (), ("verified",), ("verified", "verified"), ("rejected", "verified"), ("denied", "verified"),
        ("expired", "verified"), ("rejected", "denied", "expired", "verified"),
    ],
    ids=str,
)
def test_done(t, states):
    item = move(t, with_actions(t, *states), "done")
    assert (item["status"], item["lease"]) == ("done", None)


@pytest.mark.parametrize(
    "states",
    [
        *[("verified", s) for s in ("simulated", "pending_approval", "approved", "executing", "executed", "failed",
                                    "compensated", "?")],
        ("denied",), ("rejected",), ("expired",), ("rejected", "denied", "expired"),
    ],
    ids=str,
)
def test_not_done_while_actions_are_unverified(t, states):
    item_id = with_actions(t, *states)
    t.refused(lambda: move(t, item_id, "done"), "EXIT_CRITERIA_EVIDENCE_MISSING", "completion")
    assert t.adapter.get(item_id)["status"] == "in_progress"


def _broken_lookup(action_id):
    raise OSError("gateway store")


@pytest.mark.parametrize("source", [None, _broken_lookup, lambda action_id: None], ids=["none", "fails", "no-answer"])
def test_not_done_when_the_gateway_cannot_be_asked(t, source):
    item_id = with_actions(t, "verified")
    t.rules = TrackerRules(t.adapter, roster=t.config.roster, processes=t.config.processes, action_state=source)
    t.refused(lambda: move(t, item_id, "done"), "EXIT_CRITERIA_EVIDENCE_MISSING", "completion")


@pytest.mark.parametrize("action_ids", ["act-0", "", {}, 0, False, {"act-0": "verified"}, 1, True], ids=repr)
def test_unreadable_action_ids_block_completion(t, action_ids):
    set_facts(t, {"inquiry": INQUIRY})
    item_id = leased(t, action_ids=action_ids)
    t.refused(lambda: move(t, item_id, "done"), "EXIT_CRITERIA_EVIDENCE_MISSING", "completion")


def test_a_step_without_actions_needs_no_gateway(t):
    set_facts(t, {"inquiry": INQUIRY})
    item_id = leased(t)
    t.rules = TrackerRules(t.adapter, roster=t.config.roster, processes=t.config.processes)
    assert move(t, item_id, "done")["status"] == "done"


@pytest.mark.parametrize("name", sorted(INQUIRY))
def test_not_done_without_a_produced_fact(t, name):
    set_facts(t, {"inquiry": {k: v for k, v in INQUIRY.items() if k != name}})
    item_id = leased(t)
    t.refused(lambda: move(t, item_id, "done"), "EXIT_CRITERIA_EVIDENCE_MISSING", "completion")


@pytest.mark.parametrize("name", ["items", "is_complete"])
def test_null_does_not_count_where_the_schema_forbids_it(t, name):
    set_facts(t, {"inquiry": {**INQUIRY, name: None}})
    item_id = leased(t)
    t.refused(lambda: move(t, item_id, "done"), "EXIT_CRITERIA_EVIDENCE_MISSING", "completion")


@pytest.mark.parametrize("name", ["customer_id", "requested_date"])
def test_null_counts_where_the_schema_allows_it(t, name):
    set_facts(t, {"inquiry": {**INQUIRY, name: None}})
    assert move(t, leased(t), "done")["status"] == "done"


def test_a_step_unknown_to_its_process_cannot_be_completed(t):
    item_id = leased(t, "no_such_step")
    t.refused(lambda: move(t, item_id, "done"), "EXIT_CRITERIA_EVIDENCE_MISSING", "completion")


# --- rule 11 and the wake fields -------------------------------------------------------------
WAKE_AT = "2026-01-31T09:00:00+08:00"


@pytest.mark.parametrize(
    ("step_id", "events"),
    [("quote", ["delivery.confirmed"]), ("quote", ["customer.accepted_quote", "timer.due"]),
     ("inquiry", ["timer.due"])],
)
def test_wake_on_outside_the_declared_events(t, step_id, events):
    item_id = leased(t, step_id)
    t.refused(lambda: move(t, item_id, "waiting", wake_on=events), "INVALID_TRANSITION", "waiting")


def test_waiting_and_leaving_it(t, monkeypatch):
    item_id = leased(t, "quote")
    monkeypatch.setattr(t.adapter, "update", lambda *a, **k: pytest.fail("a transition must be a single write"))
    writes = []
    real = t.adapter.transition
    monkeypatch.setattr(t.adapter, "transition", lambda *a: writes.append(a) or real(*a))
    item = move(t, item_id, "waiting", wake_on=["customer.accepted_quote"], wake_at=WAKE_AT)
    assert (item["status"], item["wake_on"], item["wake_at"], item["lease"]) == (
        "waiting", ["customer.accepted_quote"], WAKE_AT, None,
    )
    assert len(writes) == 1
    assert writes[0][1] == "waiting"
    assert writes[0][3] == {"lease": None, "wake_on": ["customer.accepted_quote"], "wake_at": WAKE_AT}
    back = move(t, item_id, "in_progress")
    assert (back["wake_on"], back["wake_at"], back["lease"]) == (None, None, None)


def test_a_step_without_waits_for_takes_an_empty_wake_on(t):
    assert move(t, leased(t), "waiting", wake_on=[])["status"] == "waiting"


@pytest.mark.parametrize(
    ("target", "extra"),
    [
        ("ready", {"wake_on": ["customer.accepted_quote"]}), ("ready", {"wake_on": []}),
        ("blocked", {"wake_at": WAKE_AT}), ("waiting", {"wake_at": "2026-01-31T09:00:00"}),
        ("waiting", {"wake_at": "2026-01-31"}), ("waiting", {"wake_at": "2026-01-31 09:00:00+00:00"}),
        ("waiting", {"wake_at": "tomorrow"}), ("waiting", {"wake_at": 5}),
        ("waiting", {"wake_on": "customer.accepted_quote"}), ("waiting", {"wake_on": [1]}),
        ("waiting", {"outcome": " "}), ("waiting", {"outcome": 3}),
    ],
)
def test_wake_field_and_outcome_input_errors(t, target, extra):
    item_id = leased(t, "quote")
    t.refused(lambda: move(t, item_id, target, **extra), "SCHEMA_VIOLATION", "input")


# --- rule 12: optimistic lock ----------------------------------------------------------------
@pytest.mark.parametrize("offset", [-1, 1])
def test_stale_expected_version(t, offset):
    item_id = leased(t)
    version = t.adapter.get(item_id)["version"] + offset
    t.refused(lambda: move(t, item_id, "ready", version=version), "CONFLICT", "version")


def test_a_stale_caller_is_told_to_read_again_before_anything_else_is_judged(t):
    item_id = leased(t)  # done would also be refused here: no facts are recorded
    version = t.adapter.get(item_id)["version"] - 1
    t.refused(lambda: move(t, item_id, "done", version=version), "CONFLICT", "version")


def test_a_write_between_the_checks_and_the_write_is_a_recorded_conflict(t, monkeypatch):
    item_id = leased(t)
    real = t.adapter.transition

    def comment_first(*args):
        t.adapter.comment(item_id, "x", author="human:someone")
        return real(*args)

    monkeypatch.setattr(t.adapter, "transition", comment_first)
    with pytest.raises(ToolError) as caught:
        move(t, item_id, "ready")
    assert caught.value.code == "CONFLICT"
    assert t.adapter.get(item_id)["status"] == "in_progress"
    assert t.records()[-1]["data"]["rule"] == "version"


# --- input -----------------------------------------------------------------------------------
@pytest.mark.parametrize("note", [None, "", "  ", 4])
def test_note_is_required(t, note):
    item_id = leased(t)
    t.refused(lambda: move(t, item_id, "ready", note=note), "SCHEMA_VIOLATION", "input")


@pytest.mark.parametrize(
    "arguments",
    [{"actor": None}, {"run_id": " "}, {"to": None}, {"to": 3}, {"version": "2"}, {"version": True}],
)
def test_type_errors(t, arguments):
    item_id = leased(t)
    call = {"to": "ready", **arguments}
    t.refused(lambda: move(t, item_id, **call), "SCHEMA_VIOLATION", "input")


@pytest.mark.parametrize("item_id", ["missing", None, 5])
def test_no_such_item(t, item_id):
    t.refused(
        lambda: move(t, item_id, "ready", version=1), "SCHEMA_VIOLATION", "input", chain_case="_platform"
    )


def test_a_refusal_stands_when_it_cannot_be_recorded(t, monkeypatch):
    item_id = leased(t)
    before = t.snapshot()
    _failing_append(monkeypatch, OSError("disk"))
    with pytest.raises(ToolError) as caught:
        move(t, item_id, "done")
    assert caught.value.code == "EXIT_CRITERIA_EVIDENCE_MISSING"
    assert t.snapshot() == before


# --- leases (D35) ----------------------------------------------------------------------------
@pytest.mark.parametrize("target", AGENT_TARGETS)
def test_leaving_in_progress_clears_the_lease_in_the_same_write(t, target, monkeypatch):
    set_facts(t, {"inquiry": INQUIRY})
    item_id = leased(t)
    real, writes = t.adapter.transition, []
    monkeypatch.setattr(t.adapter, "transition", lambda *a: writes.append(a) or real(*a))
    item = move(t, item_id, target)
    assert (item["status"], item["lease"]) == (target, None)
    [(_, to_status, _, fields)] = writes
    assert (to_status, fields["lease"]) == (target, None)


@pytest.mark.parametrize("source", ["waiting", "awaiting_approval"])
def test_resume_then_claim(t, source):
    item_id = t.step(status=source, lease=lease_of())
    resumed = move(t, item_id, "in_progress")
    assert (resumed["status"], resumed["lease"]) == ("in_progress", None)
    assert t.claim(item_id)["lease"]["holder"] == SALES


def test_rejected_approval_goes_to_an_exception(t):
    item_id = t.step(status="awaiting_approval")
    move(t, item_id, "in_progress")
    t.claim(item_id)
    created = t.create(actor=SALES, type="exception", fields={"exception_type": "approval_rejected",
                                                             "step_id": "inquiry"})
    item = move(t, item_id, "blocked")
    assert created["created"] is True
    assert (item["status"], item["lease"]) == ("blocked", None)


def test_in_progress_without_a_lease_is_claimable(t):
    item_id = t.step(status="in_progress")
    assert t.claim(item_id)["lease"]["holder"] == SALES


def test_claims_with_the_same_expiry_each_have_a_record(t):
    item_id = leased(t)
    first = t.adapter.get(item_id)["lease"]["expires_at"]
    move(t, item_id, "waiting")
    move(t, item_id, "in_progress")
    assert t.claim(item_id)["lease"]["expires_at"] == first
    move(t, item_id, "ready")
    assert t.claim(item_id)["lease"]["expires_at"] == first
    assert len(claims(t)) == 3
    assert chain.verify(t.case_id).ok


def test_a_repeated_claim_recovers_the_second_record_of_the_same_expiry(t, monkeypatch):
    item_id = leased(t)
    move(t, item_id, "waiting")
    move(t, item_id, "in_progress")
    _timeout_once(monkeypatch, "work_item_change")
    with pytest.raises(ToolError):
        t.claim(item_id)
    with pytest.raises(ToolError) as caught:
        t.claim(item_id)
    assert caught.value.code == "ALREADY_CLAIMED"
    assert [r["data"].get("recovered", False) for r in claims(t)] == [False, True]


def test_a_comment_does_not_make_the_claim_record_look_missing(t):
    item_id = leased(t)
    t.adapter.comment(item_id, "備註", author="human:someone")
    with pytest.raises(ToolError) as caught:
        t.claim(item_id)
    assert caught.value.code == "ALREADY_CLAIMED"
    assert len(claims(t)) == 1


def test_a_case_that_is_not_open_still_takes_transitions(t):
    # D36 covers creating and claiming only.
    item_id = t.step(status="waiting")
    _set_case(t, "on_hold")
    assert move(t, item_id, "in_progress")["status"] == "in_progress"
    with pytest.raises(ToolError) as caught:
        t.claim(item_id)
    assert caught.value.code == "INVALID_STATUS"
    assert t.adapter.get(item_id)["lease"] is None


# --- evidence and the note -------------------------------------------------------------------
def test_every_transition_has_its_own_record(t):
    set_facts(t, {"inquiry": INQUIRY})
    item_id = leased(t)
    versions = []
    for target in ("waiting", "in_progress"):
        versions.append(move(t, item_id, target)["version"] - 1)  # the note adds one
    t.claim(item_id)
    move(t, item_id, "waiting")
    move(t, item_id, "in_progress")
    t.claim(item_id)
    versions.append(move(t, item_id, "done")["version"] - 1)
    records = changes(t)
    assert [r["data"]["to_status"] for r in records] == ["waiting", "in_progress", "waiting", "in_progress", "done"]
    assert {r["step_id"] for r in records} == {"inquiry"}
    assert all(r["data"]["outcome"] is None and r["data"]["operation"] == "transition_item" for r in records)
    written = [r["refs"][0]["version"] for r in records]
    assert len(set(written)) == 5
    assert [written[0], written[1], written[-1]] == versions
    assert chain.verify(t.case_id).ok


def test_item_then_evidence_then_note_and_the_returned_version_is_usable(t, monkeypatch):
    item_id = leased(t)
    order: list[str] = []
    for target, name, label in (
        (t.adapter, "transition", "item"), (chain, "_append_missing", "evidence"), (t.adapter, "comment", "note"),
    ):
        real = getattr(target, name)
        monkeypatch.setattr(
            target, name, lambda *a, _real=real, _label=label, **k: order.append(_label) or _real(*a, **k)
        )
    version = t.adapter.get(item_id)["version"]
    item = move(t, item_id, "waiting", note="等待回覆")
    assert order == ["item", "evidence", "note"]
    assert item == t.adapter.get(item_id)
    assert item["version"] == version + 2
    [comment] = t.adapter.get_comments(item_id)
    assert (comment["author"], comment["body"]) == (SALES, "等待回覆")
    assert move(t, item_id, "in_progress", version=item["version"])["status"] == "in_progress"


@pytest.mark.parametrize(
    ("error", "code"), [(OSError("x"), "INTERNAL_ERROR"), (chain.ChainBroken("bad"), "CHAIN_BROKEN")]
)
def test_transition_without_evidence_fails_and_is_not_rolled_back(t, monkeypatch, error, code):
    item_id = leased(t)
    _failing_append(monkeypatch, error)
    with pytest.raises(ToolError) as caught:
        move(t, item_id, "ready")
    assert caught.value.code == code
    assert t.adapter.get(item_id)["status"] == "ready"
    assert t.adapter.get_comments(item_id) == []


def test_contract_of_transition_item():
    tool = CONTRACT["tools"]["transition_item"]
    assert set(tool["errors"]) == {
        "NOT_IN_ROSTER", "FORBIDDEN_TYPE", "INVALID_TRANSITION", "EXIT_CRITERIA_EVIDENCE_MISSING", "CONFLICT",
        "SCHEMA_VIOLATION", "CHAIN_BROKEN", "TRACKER_UNAVAILABLE", "TIMEOUT", "INTERNAL_ERROR",
    }
    for state in ("rejected", "denied", "expired", "verified", "produces_facts"):
        assert state in tool["notes"]
