"""XAIOS-109: ``precheck_submission`` refuses a ``simulated`` record that has no simulation evidence.

Uses the fixtures of the XAIOS-61 tests; their ``Env.record`` writes the evidence ``simulate_action``
would leave, so each test here removes or changes it on purpose.
"""

from __future__ import annotations

from datetime import timedelta
from types import MappingProxyType
from typing import Any

import pytest
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.gateway import submission
from test_gateway_precheck_submission import ACTION, SALES, env  # noqa: F401  (env is a pytest fixture)

SUBMIT = ("submit_action", "simulation_evidence", "NOT_SIMULATED")


def _refused(env, record: dict[str, Any]) -> list[dict[str, Any]]:
    """NOT_SIMULATED by rule simulation_evidence with exactly one guard_denial; returns the new evidence."""
    before = len(chain.read(record["case_id"]))
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_submission(**env.args(record))
    assert caught.value.code == "NOT_SIMULATED"
    new = chain.read(record["case_id"])[before:]
    denials = [r for r in new if r["kind"] == "guard_denial"]
    assert len(denials) == 1
    data = denials[0]["data"]
    assert (data["tool"], data["rule"], data["code"]) == SUBMIT
    assert denials[0]["action_id"] == record["action_id"]
    assert data["actor"] == SALES and data["reason"]
    return new


def _states(env, record: dict[str, Any]) -> list[tuple[Any, str]]:
    return [(h["from_state"], h["to_state"]) for h in env.gateway.store.history(record["action_id"])]


def _write(record: dict[str, Any], kind: str, *, state: str = "simulated", case_id: str | None = None,
           action_id: str | None = None, **data: Any) -> None:
    body = {"action_type": record["action_type"], "payload_hash": record["payload_hash"], "state": state,
            "run_id": record["run_id"], **data}
    chain.append(case_id or record["case_id"], kind, {"type": "agent", "id": record["actor"]}, f"{kind} fixture",
                 data=body, action_id=action_id or record["action_id"])


def test_a_record_without_any_evidence_is_refused_and_expired_in_place(env):  # noqa: F811
    record = env.record(evidence=False)
    new = _refused(env, record)
    assert env.gateway.store.get(record["action_id"])["state"] == "expired"
    assert _states(env, record) == [(None, "simulated"), ("simulated", "expired")]
    assert [r["data"]["state"] for r in new if r["kind"] == "simulation"] == ["expired"]
    assert chain.verify(record["case_id"]).ok


def test_the_refused_record_cannot_be_submitted_on_the_next_call_either(env):  # noqa: F811
    record = env.record(evidence=False)
    _refused(env, record)
    env.refused("SIMULATION_EXPIRED", "state", record)


SCENARIOS = {
    "only_policy_evaluation": lambda env, r: env.evidence(r, simulation=False),
    "only_simulation": lambda env, r: env.evidence(r, policy=False),
    "simulation_with_another_payload_hash": lambda env, r: (
        env.evidence(r, simulation=False), env.evidence({**r, "payload_hash": "f" * 64}, policy=False)),
    "simulation_state_rejected": lambda env, r: (
        env.evidence(r, simulation=False), _write(r, "simulation", state="rejected")),
    "simulation_state_expired": lambda env, r: (
        env.evidence(r, simulation=False), _write(r, "simulation", state="expired")),
    "both_kinds_for_another_action": lambda env, r: env.evidence({**r, "action_id": "A-OTHER"}),
    "both_kinds_in_another_cases_chain": lambda env, r: env.evidence({**r, "case_id": env.case("case-2")}),
    "policy_evaluation_for_another_action_type": lambda env, r: (
        env.evidence(r, policy=False), _write(r, "policy_evaluation", action_type="message.send")),
    "simulation_data_under_another_kind": lambda env, r: (
        env.evidence(r, simulation=False), _write(r, "exception")),
}


@pytest.mark.parametrize("scenario", sorted(SCENARIOS))
def test_incomplete_or_mismatching_evidence_is_not_simulated(env, scenario):  # noqa: F811
    record = env.record(evidence=False)
    SCENARIOS[scenario](env, record)
    _refused(env, record)
    assert env.gateway.store.get(record["action_id"])["state"] == "expired"


def test_two_simulated_evidence_records_that_disagree_are_refused(env):  # noqa: F811
    record = env.record()  # complete evidence, then a second simulated record with another hash
    _write(record, "simulation", payload_hash="f" * 64)
    _refused(env, record)
    assert env.gateway.store.get(record["action_id"])["state"] == "expired"


def test_simulation_evidence_of_another_state_next_to_the_right_one_is_ignored(env):  # noqa: F811
    record = env.record()
    _write(record, "simulation", state="expired", payload_hash="f" * 64)
    env.passes(record)


def test_complete_evidence_passes_and_writes_nothing(env):  # noqa: F811
    record = env.record()
    env.passes(record)
    assert env.gateway.store.get(record["action_id"])["state"] == "simulated"


def test_a_failing_expiry_still_refuses_and_leaves_the_record_simulated(env, monkeypatch, capsys):  # noqa: F811
    record = env.record(evidence=False)

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise OSError("disk")

    monkeypatch.setattr(env.gateway.store, "transition", broken)
    for _ in range(2):  # every submission is refused
        _refused(env, record)
    assert env.gateway.store.get(record["action_id"])["state"] == "simulated"
    assert "could not be expired" in capsys.readouterr().err


def test_an_unreadable_chain_is_internal_error_and_changes_nothing(env, monkeypatch):  # noqa: F811
    record = env.record(evidence=False)

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise chain.ChainBroken("line 3 cannot be parsed")

    before, real = env.snapshot(), chain.read
    monkeypatch.setattr(submission.chain, "read", broken)  # the same module object as ``chain``
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_submission(**env.args(record))
    monkeypatch.setattr(submission.chain, "read", real)
    assert caught.value.code == "INTERNAL_ERROR"
    assert "line 3" not in str(caught.value)
    after = env.snapshot()
    assert after[:2] == before[:2]  # no state change, no expiry
    assert [r["kind"] for r in after[2][len(before[2]):]] == ["exception"]  # no guard_denial, no simulation
    assert env.gateway.store.get(record["action_id"])["state"] == "simulated"


def test_an_os_error_while_reading_the_chain_is_internal_error(env, monkeypatch):  # noqa: F811
    record = env.record()

    def broken(*args: Any, **kwargs: Any) -> Any:
        raise OSError("locked")

    real = chain.read
    monkeypatch.setattr(submission.chain, "read", broken)
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_submission(**env.args(record))
    monkeypatch.setattr(submission.chain, "read", real)
    assert caught.value.code == "INTERNAL_ERROR"
    assert env.gateway.store.get(record["action_id"])["state"] == "simulated"


def test_the_actor_check_comes_before_the_evidence_check(env):  # noqa: F811
    record = env.record(evidence=False)
    env.refused("ACTOR_MISMATCH", "actor", record, actor="o2c-other")
    assert env.gateway.store.get(record["action_id"])["state"] == "simulated"


def test_the_evidence_check_comes_after_separation_of_duties(env, monkeypatch):  # noqa: F811
    actions = dict(env.gateway.actions)
    actions[ACTION] = {**actions[ACTION], "separation_of_duties": ["message.send"]}
    monkeypatch.setattr(env.gateway, "actions", MappingProxyType(actions))
    env.record(action_type="message.send")
    record = env.record(evidence=False)
    env.refused("SEPARATION_OF_DUTIES", "separation_of_duties", record)
    assert env.gateway.store.get(record["action_id"])["state"] == "simulated"


def test_the_age_check_comes_before_the_evidence_check(env):  # noqa: F811
    record = env.record(evidence=False)
    env.clock.advance(timedelta(minutes=61))
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_submission(**env.args(record))
    assert caught.value.code == "SIMULATION_EXPIRED"


def test_a_rejected_record_is_refused_by_the_state_rule_not_the_evidence_rule(env):  # noqa: F811
    record = env.record(state="rejected")
    env.refused("NOT_SIMULATED", "state", record)
