"""Independent checks of XAIOS-72 (spec rules 1-12, D35, D37), written from the spec.

They sweep every configured process (not only o2c), replay calls, and race two writers.
Data lives in ``tmp_path`` (the ``env`` fixture of ``test_tracker_rules``).
"""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.tracker.rules import TrackerRules
from test_tracker_rules import BOSS, REPO, SALES, env  # noqa: F401 - fixture
from test_tracker_transitions import (  # noqa: F401 - fixtures
    INQUIRY,
    changes,
    claims,
    leased,
    loaded,
    move,
    set_facts,
    t,
    with_actions,
)


def _process_ids() -> list[str]:
    return sorted(p.name for p in (REPO / "config" / "processes").iterdir() if p.is_dir())


def _facts_schema(pid: str) -> dict:
    import yaml

    return yaml.safe_load((REPO / "config" / "processes" / pid / "facts.schema.yaml").read_text(encoding="utf-8"))


def _steps(pid: str) -> list[dict]:
    import yaml

    path = REPO / "config" / "processes" / pid / "process.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))["steps"]


ALL_STEPS = [(pid, step) for pid in _process_ids() for step in _steps(pid)]
STEP_IDS = [f"{pid}-{step['id']}" for pid, step in ALL_STEPS]


def _nullable(pid: str, path: str) -> bool:
    group, name = path.split(".")
    declared = _facts_schema(pid)["properties"][group]["properties"][name].get("type")
    return isinstance(declared, list) and "null" in declared


def _role_agent(t, pid: str, role: str) -> str:  # noqa: F811
    [actor] = [
        a for a, e in t.config.roster.items()
        if e.get("kind") == "agents" and e.get("process_id") == pid and e.get("role") == role
    ]
    return actor


def _orchestrator(t, pid: str) -> str:  # noqa: F811
    [actor] = [
        a for a, e in t.config.roster.items()
        if e.get("kind") == "orchestrators" and e.get("process_id") == pid
    ]
    return actor


def _put(t, pid: str, step: dict, facts: dict | None = None, **fields) -> tuple[str, str]:  # noqa: F811
    case_id = t.case(f"c-{pid}-{step['id']}", pid)
    if facts is not None:
        t.adapter.set_facts(case_id, facts, t.adapter.get(case_id)["version"])
    item = t.adapter.create(
        "step",
        {"case_id": case_id, "process_id": pid, "step_id": step["id"], "role": step["role"], **fields},
        f"s-{pid}-{step['id']}",
    ).item
    return case_id, item["id"]


# --- every configured step -------------------------------------------------------------------
@pytest.mark.parametrize(("pid", "step"), ALL_STEPS, ids=STEP_IDS)
def test_every_step_needs_its_facts_and_null_counts_only_where_allowed(t, pid, step):  # noqa: F811
    paths = step["produces_facts"]
    facts: dict = {}
    for path in paths:
        group, name = path.split(".")
        facts.setdefault(group, {})[name] = None
    case_id, item_id = _put(t, pid, step, facts)
    actor = _role_agent(t, pid, step["role"])
    t.claim(item_id, actor=actor)
    if all(_nullable(pid, p) for p in paths):
        assert move(t, item_id, "done", actor)["status"] == "done"
        return
    t.refused(
        lambda: move(t, item_id, "done", actor), "EXIT_CRITERIA_EVIDENCE_MISSING", "completion", chain_case=case_id
    )
    # With a value for every field the schema does not allow to be null, the step completes.
    for path in paths:
        if not _nullable(pid, path):
            group, name = path.split(".")
            facts[group][name] = 0
    t.adapter.set_facts(case_id, facts, t.adapter.get(case_id)["version"])
    assert move(t, item_id, "done", actor)["status"] == "done"


@pytest.mark.parametrize(("pid", "step"), ALL_STEPS, ids=STEP_IDS)
def test_wake_on_is_limited_to_the_events_of_that_step(t, pid, step):  # noqa: F811
    declared = (step.get("waits_for") or {}).get("events", [])
    foreign = next(
        e for _, other in ALL_STEPS for e in (other.get("waits_for") or {}).get("events", []) if e not in declared
    )
    case_id, item_id = _put(t, pid, step)
    actor = _role_agent(t, pid, step["role"])
    t.claim(item_id, actor=actor)
    t.refused(
        lambda: move(t, item_id, "waiting", actor, wake_on=[*declared, foreign]),
        "INVALID_TRANSITION", "waiting", chain_case=case_id,
    )
    assert move(t, item_id, "waiting", actor, wake_on=declared)["wake_on"] == declared


@pytest.mark.parametrize(("pid", "step"), ALL_STEPS, ids=STEP_IDS)
def test_skip_is_refused_without_facts_and_allowed_only_by_a_true_condition(t, pid, step):  # noqa: F811
    case_id, item_id = _put(t, pid, step)
    boss = _orchestrator(t, pid)
    skip = lambda: move(t, item_id, "cancelled", boss, outcome="skipped")
    t.refused(skip, "INVALID_TRANSITION", "skip", chain_case=case_id)
    if "skip_when" not in step:
        return
    [clause] = step["skip_when"]["all"]
    value = clause.get("value")
    if "value_from" in clause:
        value = t.config.tenant["business_rules"]
        for part in clause["value_from"].split(".")[1:]:
            value = value[part]
    _, group, name = clause["fact"].split(".")
    t.adapter.set_facts(case_id, {group: {name: value}}, t.adapter.get(case_id)["version"])
    assert skip()["outcome"] == "skipped"


# --- completion cannot be talked into success ------------------------------------------------
@pytest.mark.parametrize("answer", ["Verified", "VERIFIED", " verified", "verified ", "", True, b"verified",
                                    ["verified"], {"state": "verified"}])
def test_only_the_exact_state_verified_counts(t, answer):  # noqa: F811
    item_id = with_actions(t, "verified")
    t.actions["act-0"] = answer
    t.refused(lambda: move(t, item_id, "done"), "EXIT_CRITERIA_EVIDENCE_MISSING", "completion")


def test_facts_of_another_case_do_not_complete_a_step(t):  # noqa: F811
    other = t.case("case-2")
    t.adapter.set_facts(other, {"inquiry": INQUIRY}, 1)
    item_id = leased(t)
    t.refused(lambda: move(t, item_id, "done"), "EXIT_CRITERIA_EVIDENCE_MISSING", "completion")


# --- replays ---------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "second",
    [{"to": "waiting"}, {"to": "done"}, {"to": "waiting", "note": "other"}, {"to": "cancelled", "run_id": "run-2"}],
)
def test_a_replayed_expected_version_is_a_conflict_and_adds_no_record(t, second):  # noqa: F811
    set_facts(t, {"inquiry": INQUIRY})
    item_id = leased(t)
    version = t.adapter.get(item_id)["version"]
    move(t, item_id, "waiting", version=version)
    t.refused(lambda: move(t, item_id, version=version, **second), "CONFLICT", "version")
    assert len(changes(t)) == 1


@pytest.mark.parametrize(("minutes", "run_id"), [(600, "run-arg"), (20, "run-2"), (1, "run-2")])
def test_a_repeated_claim_with_other_arguments_changes_nothing(t, minutes, run_id):  # noqa: F811
    item_id = leased(t)
    t.refused(lambda: t.claim(item_id, minutes=minutes, run_id=run_id), "ALREADY_CLAIMED", "claim")
    assert len(claims(t)) == 1


def test_two_writers_with_the_same_version_have_one_winner(t, monkeypatch):  # noqa: F811
    item_id = leased(t)
    version = t.adapter.get(item_id)["version"]
    barrier = threading.Barrier(2)
    real = t.adapter.transition

    def together(*args):
        barrier.wait(timeout=10)
        return real(*args)

    monkeypatch.setattr(t.adapter, "transition", together)
    results: list[str] = []

    def run(target):
        try:
            move(t, item_id, target, version=version)
            results.append("ok")
        except ToolError as exc:
            results.append(exc.code)

    threads = [threading.Thread(target=run, args=(to,)) for to in ("ready", "cancelled")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert sorted(results) == ["CONFLICT", "ok"]
    assert len(changes(t)) == 1
    assert chain.verify(t.case_id).ok


# --- leases ----------------------------------------------------------------------------------
def test_the_former_holder_has_no_right_until_it_claims_again(t):  # noqa: F811
    item_id = leased(t)
    move(t, item_id, "waiting")
    move(t, item_id, "in_progress")
    for target in ("done", "blocked", "ready", "cancelled", "waiting", "awaiting_approval"):
        t.refused(lambda to=target: move(t, item_id, to), "FORBIDDEN_TYPE", "actor")


def test_one_microsecond_after_expiry_is_too_late(t):  # noqa: F811
    item_id = leased(t)
    t.clock.advance(timedelta(minutes=20, microseconds=1))
    t.refused(lambda: move(t, item_id, "ready"), "FORBIDDEN_TYPE", "actor")


def test_reopening_a_blocked_step_cannot_also_mark_it_skipped(t):  # noqa: F811
    item = t.create(type="exception", fields={"exception_type": "other", "step_id": "contract"})["item"]
    t.adapter.transition(item["id"], "resolved", item["version"])
    set_facts(t, {"quote": {"amount_twd": 1}})
    item_id = t.step("contract", status="blocked")
    t.refused(lambda: move(t, item_id, "ready", BOSS, outcome="skipped"), "INVALID_TRANSITION", "skip")


# --- tenant and evidence ---------------------------------------------------------------------
def test_the_tenant_is_not_an_argument(t):  # noqa: F811
    item_id = leased(t)
    with pytest.raises(TypeError):
        t.rules.transition_item(SALES, "r", item_id, "ready", 2, note="n", tenant_id="other")


def test_a_very_long_outcome_still_leaves_a_record(t):  # noqa: F811
    item_id = leased(t)
    assert move(t, item_id, "ready", outcome="x" * 200_000)["status"] == "ready"
    assert len(t.records(kind="work_item_change")) == 2
    assert chain.verify(t.case_id).ok


def test_rules_need_no_gateway_answer_to_refuse_a_foreign_agent(t):  # noqa: F811
    item_id = leased(t)
    t.rules = TrackerRules(t.adapter, roster=t.config.roster, processes=t.config.processes)
    t.refused(lambda: move(t, item_id, "done", BOSS), "FORBIDDEN_TYPE", "actor")
