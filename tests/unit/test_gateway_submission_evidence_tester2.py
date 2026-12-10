"""XAIOS-109 tester: adversarial tests of rule 9 (``simulation_evidence``) of ``precheck_submission``.

Reuses the fixtures of the XAIOS-61 tests (``Env.record`` writes the evidence ``simulate_action``
leaves; ``evidence=False`` leaves none) and of the XAIOS-92 tests (the real ``simulate_action`` path).
"""

from __future__ import annotations

import json
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import test_gateway_precheck_submission as _dev
import test_gateway_simulate as _sim
from aios.common.errors import ToolError
from aios.evidence import chain, spool
from aios.gateway import simulate, submission
from aios.servers import evidence as evidence_server
from test_gateway_precheck_submission import SALES

env = _dev.env  # the XAIOS-61 fixture
sim_env = _sim.env  # the XAIOS-92 fixture (real simulate_action, double ERP)


def _call(env, record: dict[str, Any], **changes: Any) -> ToolError:
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_submission(**env.args(record, **changes))
    return caught.value


def _write(record: dict[str, Any], kind: str, **data: Any) -> None:
    body = {"action_type": record["action_type"], "payload_hash": record["payload_hash"], "state": "simulated",
            "run_id": record["run_id"]}
    body.update(data)
    for key in [k for k, v in body.items() if v is _MISSING]:
        del body[key]
    chain.append(record["case_id"], kind, {"type": "agent", "id": record["actor"]}, f"{kind} t", data=body,
                 action_id=record["action_id"])


_MISSING = object()


def _expired_state(env, record: dict[str, Any]) -> bool:
    return env.gateway.store.get(record["action_id"])["state"] == "expired"


# --- the evidence must say exactly "simulated" with exactly the record's hash ----------------------------
@pytest.mark.parametrize("state", ["Simulated", "SIMULATED", " simulated", "simulated ", None, 1, "", _MISSING])
def test_the_simulation_state_is_compared_exactly(env, state):
    record = env.record(evidence=False)
    env.evidence(record, simulation=False)
    _write(record, "simulation", state=state)
    assert _call(env, record).code == "NOT_SIMULATED"
    assert _expired_state(env, record)


@pytest.mark.parametrize("value", ["", None, 0, False, "H" * 64, "h" * 63, "h" * 64 + " ", ["h" * 64], _MISSING])
def test_the_payload_hash_is_compared_exactly(env, value):
    record = env.record(evidence=False)
    env.evidence(record, simulation=False)
    _write(record, "simulation", payload_hash=value)
    err = _call(env, record)
    assert err.code in {"NOT_SIMULATED", "INTERNAL_ERROR"}  # never allowed
    assert env.gateway.store.get(record["action_id"])["state"] in {"expired", "simulated"}


def test_an_unhashable_payload_hash_in_the_evidence_is_still_refused(env):
    record = env.record(evidence=False)
    env.evidence(record, simulation=False)
    _write(record, "simulation", payload_hash={"a": 1})
    assert _call(env, record).code in {"NOT_SIMULATED", "INTERNAL_ERROR"}


@pytest.mark.parametrize("action_type", ["Quote.Issue", "QUOTE.ISSUE", " quote.issue", "quote.issue ", "", None, 5])
def test_the_policy_evaluation_action_type_is_compared_exactly(env, action_type):
    record = env.record(evidence=False)
    env.evidence(record, policy=False)
    _write(record, "policy_evaluation", action_type=action_type)
    assert _call(env, record).code == "NOT_SIMULATED"
    assert _expired_state(env, record)


def test_a_simulation_record_does_not_stand_in_for_the_policy_evaluation_and_vice_versa(env):
    record = env.record(evidence=False)
    _write(record, "simulation")
    _write(record, "simulation")
    assert _call(env, record).code == "NOT_SIMULATED"
    other = env.record(evidence=False)
    _write(other, "policy_evaluation")
    _write(other, "policy_evaluation")
    assert _call(env, other).code == "NOT_SIMULATED"


# --- two simulated simulation records of one action ------------------------------------------------------
@pytest.mark.parametrize("other", ["e" * 64, "z" * 64])  # sorts before and after the record's own hash
@pytest.mark.parametrize("old_first", [True, False])
def test_two_disagreeing_simulated_records_are_refused_in_either_order(env, old_first, other):
    record = env.record(evidence=False)
    env.evidence(record, simulation=False)
    hashes = [other, record["payload_hash"]]
    for value in hashes if old_first else hashes[::-1]:
        _write(record, "simulation", payload_hash=value)
    assert _call(env, record).code == "NOT_SIMULATED"
    assert _expired_state(env, record)


def test_there_is_no_healing_once_refused_and_expired(env):
    record = env.record(evidence=False)
    assert _call(env, record).code == "NOT_SIMULATED"
    env.evidence(record)  # even complete evidence written later cannot revive an expired request
    assert _call(env, record).code == "SIMULATION_EXPIRED"
    assert _expired_state(env, record)


def test_evidence_of_another_action_in_the_same_case_is_not_counted(env):
    mine = env.record(evidence=False)
    other = env.record()  # complete evidence, other action_id, same case chain
    assert other["case_id"] == mine["case_id"]
    assert _call(env, mine).code == "NOT_SIMULATED"
    env.passes(other)  # and the other action is untouched


def test_evidence_in_another_case_chain_is_not_counted_even_with_the_same_action_id(env):
    record = env.record(evidence=False)
    env.evidence({**record, "case_id": env.case("case-2")})
    assert _call(env, record).code == "NOT_SIMULATED"


# --- reading ----------------------------------------------------------------------------------------------
def test_a_really_tampered_chain_is_internal_error_and_nothing_is_expired(env):
    record = env.record()
    path = chain._chain_path(record["case_id"])
    path.write_bytes(path.read_bytes() + b"this is not json\n")
    before = env.gateway.store.get(record["action_id"])
    err = _call(env, record)
    assert err.code == "INTERNAL_ERROR"
    assert "not json" not in str(err)
    assert env.gateway.store.get(record["action_id"]) == before
    assert [(h["from_state"], h["to_state"]) for h in env.gateway.store.history(record["action_id"])] == [
        (None, "simulated")
    ]


def test_the_read_is_filtered_by_kind_and_a_big_chain_stays_cheap(env, monkeypatch):
    record = env.record()
    seen: list[Any] = []
    real = chain.read

    def spy(case_id, **kwargs):
        seen.append(kwargs)
        return real(case_id, **kwargs)

    monkeypatch.setattr(submission.chain, "read", spy)
    for n in range(300):
        chain.append(record["case_id"], "decision", {"type": "agent", "id": SALES}, f"noise {n}", data={"n": n})
    started = time.monotonic()
    env.passes(record)
    assert time.monotonic() - started < 20  # generous, platform independent
    filtered = [k["kinds"] for k in seen if k.get("kinds")]
    assert filtered and set(filtered[0]) == {"policy_evaluation", "simulation"}


def test_many_unrelated_records_do_not_hide_missing_evidence(env):
    record = env.record(evidence=False)
    for n in range(50):
        chain.append(record["case_id"], "decision", {"type": "agent", "id": SALES}, f"noise {n}", data={"n": n})
    assert _call(env, record).code == "NOT_SIMULATED"


# --- concurrency ------------------------------------------------------------------------------------------
def test_concurrent_submissions_of_a_record_without_evidence_are_all_refused_and_expire_once(env):
    record = env.record(evidence=False)
    codes: list[str] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(6)

    def worker() -> None:
        try:
            barrier.wait()
            env.gateway.precheck_submission(**env.args(record))
            codes.append("ALLOWED")
        except ToolError as exc:
            codes.append(exc.code)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert len(codes) == 6 and set(codes) <= {"NOT_SIMULATED", "SIMULATION_EXPIRED", "INTERNAL_ERROR"}
    assert "ALLOWED" not in codes
    history = [(h["from_state"], h["to_state"]) for h in env.gateway.store.history(record["action_id"])]
    assert history.count(("simulated", "expired")) == 1
    expired_evidence = [r for r in chain.read(record["case_id"], kinds=["simulation"]) if r["data"]["state"] == "expired"]
    assert len(expired_evidence) == 1
    assert chain.verify(record["case_id"]).ok


# --- order of rules: the other checks still win over rule 9 -------------------------------------------------
def test_the_step_rule_wins_over_the_evidence_rule(env):
    lease = {"holder": _dev.OTHER, "run_id": "r", "expires_at": (_dev.NOW + timedelta(minutes=90)).isoformat()}
    step = env.step("s3", lease=lease)
    record = env.record(evidence=False, step_item_id=step)
    assert _call(env, record).code == "STEP_NOT_CLAIMED"
    assert env.gateway.store.get(record["action_id"])["state"] == "simulated"


def test_the_level_rule_wins_over_the_evidence_rule(env):
    record = env.record(evidence=False)
    env.downgrade(json.dumps({_dev.ACTION: 1}))
    assert _call(env, record).code == "AUTONOMY_LEVEL"
    assert env.gateway.store.get(record["action_id"])["state"] == "simulated"


@pytest.mark.parametrize("state", ["expired", "approved", "rejected"])
def test_the_state_rule_wins_over_the_evidence_rule(env, state):
    record = env.record(evidence=False)
    env.move(record, state)
    assert _call(env, record).code == ("SIMULATION_EXPIRED" if state == "expired" else "NOT_SIMULATED")
    rules = [r["data"]["rule"] for r in chain.read(record["case_id"], kinds=["guard_denial"])]
    assert rules == ["state"]


def test_an_old_record_without_evidence_is_age_expired_not_evidence_refused(env):
    record = env.record(evidence=False)
    env.clock.advance(timedelta(minutes=61))
    assert _call(env, record).code == "SIMULATION_EXPIRED"
    rules = [r["data"]["rule"] for r in chain.read(record["case_id"], kinds=["guard_denial"])]
    assert rules == ["age"]


# --- what the refusal reveals ------------------------------------------------------------------------------
def test_the_refusal_does_not_leak_evidence_content(env):
    record = env.record(evidence=False)
    env.evidence(record, simulation=False)
    _write(record, "simulation", payload_hash="deadbeef" * 8, secret_note="TOP-SECRET-NOTE")
    err = _call(env, record)
    text = f"{err.code} {err}"
    for leak in ("deadbeef", "TOP-SECRET-NOTE", record["payload_hash"]):
        assert leak not in text
    (denial,) = chain.read(record["case_id"], kinds=["guard_denial"])
    assert set(denial["data"]) <= {"tool", "rule", "code", "actor", "run_id", "action_id", "reason"}
    assert "deadbeef" not in str(denial) and "TOP-SECRET-NOTE" not in str(denial)


# --- can an agent forge the evidence? ---------------------------------------------------------------------
def test_no_agent_write_path_can_produce_policy_evaluation_or_simulation_records():
    assert spool._KINDS == frozenset({"tool_call", "guard_denial"})  # hook spool: two kinds only
    source = Path(evidence_server.__file__).read_text(encoding="utf-8")
    assert '"decision"' in source and '"independent_review"' in source
    assert '"simulation"' not in source and '"policy_evaluation"' not in source


# --- the double fault through the real simulate path -----------------------------------------------------
def _double_fault(sim_env):
    real_append, real_transition = simulate.chain.append, sim_env.gateway.store.transition

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise ToolError("INTERNAL_ERROR", "x")

    sim_env.monkeypatch.setattr(simulate.chain, "append", boom)
    sim_env.monkeypatch.setattr(sim_env.gateway.store, "transition", boom)
    with pytest.raises(ToolError):
        sim_env.simulate()
    sim_env.monkeypatch.setattr(simulate.chain, "append", real_append)
    sim_env.monkeypatch.setattr(sim_env.gateway.store, "transition", real_transition)
    (record,) = sim_env.records()
    return record


def test_double_fault_then_submit_expires_it_and_a_second_submit_says_expired(sim_env):
    record = _double_fault(sim_env)
    assert record["state"] == "simulated"
    for code in ("NOT_SIMULATED", "SIMULATION_EXPIRED"):
        with pytest.raises(ToolError) as caught:
            sim_env.gateway.precheck_submission(SALES, "run-s", record["action_id"], "go")
        assert caught.value.code == code
    assert sim_env.records()[0]["state"] == "expired"


def test_double_fault_with_a_still_failing_store_is_refused_every_time(sim_env):
    record = _double_fault(sim_env)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise OSError("disk")

    sim_env.monkeypatch.setattr(sim_env.gateway.store, "transition", boom)
    for _ in range(3):
        with pytest.raises(ToolError) as caught:
            sim_env.gateway.precheck_submission(SALES, "run-s", record["action_id"], "go")
        assert caught.value.code == "NOT_SIMULATED"
    assert sim_env.records()[0]["state"] == "simulated"


def test_after_the_refusal_the_same_simulation_can_be_repeated_and_then_submitted(sim_env):
    """What the expiry buys: the repeat (D39 only returns an existing ``simulated`` request) is a new one."""
    record = _double_fault(sim_env)
    with pytest.raises(ToolError):
        sim_env.gateway.precheck_submission(SALES, "run-s", record["action_id"], "go")
    again = sim_env.simulate()
    assert again["action_id"] != record["action_id"]
    assert sim_env.gateway.precheck_submission(SALES, "run-s", again["action_id"], "go")["state"] == "simulated"


def test_a_normal_simulation_is_submittable_twice_without_writes(sim_env):
    result = sim_env.simulate()
    before = len(chain.read(sim_env.case_id))
    for _ in range(2):
        sim_env.gateway.precheck_submission(SALES, "run-s", result["action_id"], "go")
    assert len(chain.read(sim_env.case_id)) == before
