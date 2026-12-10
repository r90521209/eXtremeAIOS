"""D36 race window closed in the local adapter (XAIOS-81).

The rules layer reads the case, then writes. ``require_open_case`` makes the local adapter read
the case again inside the write's own ``BEGIN IMMEDIATE`` transaction. The race is simulated by
letting the early check pass and then moving the case out of ``open`` before the write.
Data lives in ``tmp_path``; there are no ports and no sleeps.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from aios.adapters.tracker.base import CaseNotOpen
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.config import load_for_service
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.tracker import rules as rules_module
from aios.tracker.rules import TrackerRules
from test_tracker_rules import NOW, TENANT, Env

NOT_OPEN = ["on_hold", "closed", "cancelled", "some_future_status", "OPEN"]
MESSAGE = rules_module._CASE_NOT_OPEN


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


def _set_case(env: Env, status: str) -> None:
    env.adapter.transition(env.case_id, status, env.adapter.get(env.case_id)["version"])


def _race(env: Env, monkeypatch: pytest.MonkeyPatch, status: str) -> list[int]:
    """The early check passes, then the case leaves ``open``. Returns the count of flips."""
    real, flips = env.rules._check_case_open, []

    def check(case_id):
        real(case_id)
        if not flips:
            flips.append(1)
            _set_case(env, status)

    monkeypatch.setattr(env.rules, "_check_case_open", check)
    return flips


def _skip_precheck(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(env.rules, "_check_case_open", lambda case_id: None)


def _blind_first_search(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """The first step search misses the existing step, as if it were created just after it."""
    real, calls = env.adapter.search, []

    def search(*args, **kwargs):
        calls.append(1)
        return [] if len(calls) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(env.adapter, "search", search)


def _steps(env: Env) -> list[dict]:
    return env.adapter.search(type="step", case_id=env.case_id)


def _change_count(env: Env) -> int:
    return len(env.adapter.changes_since(None).changes)


def _kinds(env: Env) -> list[str]:
    assert chain.verify(env.case_id).ok
    return [r["kind"] for r in env.records()]


def _refusal(caught: pytest.ExceptionInfo[ToolError]) -> None:
    assert (caught.value.code, caught.value.message) == ("INVALID_STATUS", MESSAGE)
    assert caught.value.retryable is False


def _assert_one_denial(env: Env, tool: str) -> None:
    denials = env.records(kind="guard_denial")
    assert len(denials) == 1
    assert (denials[0]["data"]["rule"], denials[0]["data"]["code"], denials[0]["data"]["tool"]) == (
        "case_status", "INVALID_STATUS", tool,
    )


# --- the race through the rules layer ----------------------------------------------------------
def test_create_is_refused_when_the_case_is_held_after_the_early_check(env, monkeypatch):
    flips = _race(env, monkeypatch, "on_hold")
    changes = _change_count(env)
    with pytest.raises(ToolError) as caught:
        env.create()
    _refusal(caught)
    assert flips == [1]
    _assert_one_denial(env, "create_item")
    assert _steps(env) == []
    assert _change_count(env) == changes + 1  # the case flip only
    assert env.records(kind="work_item_change") == []
    # the same call succeeds once the case is open again
    _set_case(env, "open")
    monkeypatch.undo()
    result = env.create()
    assert result["created"] is True


def test_claim_is_refused_when_the_case_is_held_after_the_early_check(env, monkeypatch):
    item_id = env.step()
    before = env.adapter.get(item_id)
    calls = []
    real = env.adapter.transition

    def transition(*args, **kwargs):
        calls.append(args[0])
        return real(*args, **kwargs)

    monkeypatch.setattr(env.adapter, "transition", transition)
    flips = _race(env, monkeypatch, "on_hold")
    with pytest.raises(ToolError) as caught:
        env.claim(item_id)
    _refusal(caught)
    assert flips == [1]
    assert calls.count(item_id) == 1  # refused once, not retried as a CONFLICT
    _assert_one_denial(env, "claim_item")
    assert env.adapter.get(item_id) == before
    assert env.adapter.get(item_id)["lease"] is None
    assert env.records(kind="work_item_change") == []


@pytest.mark.parametrize("status", NOT_OPEN)
def test_create_is_refused_for_every_status_the_case_can_race_into(env, monkeypatch, status):
    _race(env, monkeypatch, status)
    with pytest.raises(ToolError) as caught:
        env.create()
    _refusal(caught)
    assert _steps(env) == []
    assert _kinds(env) == ["guard_denial"]


@pytest.mark.parametrize("status", NOT_OPEN)
def test_claim_is_refused_for_every_status_the_case_can_race_into(env, monkeypatch, status):
    item_id = env.step()
    before = env.adapter.get(item_id)
    _race(env, monkeypatch, status)
    with pytest.raises(ToolError) as caught:
        env.claim(item_id)
    _refusal(caught)
    assert env.adapter.get(item_id) == before
    assert _kinds(env) == ["guard_denial"]


def test_a_replayed_create_after_the_hold_is_refused_before_the_idempotency_lookup(env, monkeypatch):
    first = env.create()["item"]
    _set_case(env, "on_hold")
    _skip_precheck(env, monkeypatch)
    _blind_first_search(env, monkeypatch)
    recovered = []
    real = env.rules._recover_create

    def spy(item, actor, run_id):
        recovered.append(item["id"])
        return real(item, actor, run_id)

    monkeypatch.setattr(env.rules, "_recover_create", spy)
    with pytest.raises(ToolError) as caught:
        env.create()
    _refusal(caught)
    assert recovered == [first["id"]]
    assert env.adapter.get(first["id"]) == first


def test_a_replayed_create_after_the_hold_adds_the_missing_creation_record(env, monkeypatch):
    real, failed = chain._commit_record, []

    def commit(path, record, **kwargs):
        if record["kind"] == "work_item_change" and not failed:
            failed.append(1)
            raise ToolError("TIMEOUT", "chain lock busy")
        return real(path, record, **kwargs)

    monkeypatch.setattr(chain, "_commit_record", commit)
    with pytest.raises(ToolError) as timed_out:
        env.create()
    assert timed_out.value.code == "TIMEOUT"
    step = _steps(env)[0]
    _set_case(env, "on_hold")
    _skip_precheck(env, monkeypatch)
    _blind_first_search(env, monkeypatch)
    with pytest.raises(ToolError) as caught:
        env.create()
    _refusal(caught)
    changes = env.records(kind="work_item_change")
    assert len(changes) == 1 and changes[0]["data"]["recovered"] is True
    assert _steps(env) == [step]


# --- the adapter alone -------------------------------------------------------------------------
def _ready_step(env: Env) -> dict:
    return env.adapter.get(env.step())


def test_transition_with_the_requirement_matches_one_without_on_an_open_case(env):
    other = env.step("quote")
    first, second = env.adapter.get(env.step()), env.adapter.get(other)
    changes = _change_count(env)
    plain = env.adapter.transition(first["id"], "in_progress", first["version"], {"outcome": None})
    checked = env.adapter.transition(second["id"], "in_progress", second["version"], {"outcome": None},
                                     require_open_case=True)
    assert plain["version"] == first["version"] + 1 and checked["version"] == second["version"] + 1
    assert {k: v for k, v in checked.items() if k not in ("id", "step_id", "created_at", "updated_at")} == {
        k: v for k, v in plain.items() if k not in ("id", "step_id", "created_at", "updated_at")
    }
    assert _change_count(env) == changes + 2


@pytest.mark.parametrize("status", NOT_OPEN)
def test_transition_with_the_requirement_is_refused_on_a_case_that_is_not_open(env, status):
    step = _ready_step(env)
    _set_case(env, status)
    changes = _change_count(env)
    with pytest.raises(CaseNotOpen) as caught:
        env.adapter.transition(step["id"], "in_progress", step["version"], {}, require_open_case=True)
    assert caught.value.code == "INVALID_STATUS"
    assert env.adapter.get(step["id"]) == step
    assert _change_count(env) == changes


def test_transition_without_the_requirement_ignores_the_case_status(env):
    step = _ready_step(env)
    _set_case(env, "on_hold")
    moved = env.adapter.transition(step["id"], "in_progress", step["version"], {})
    assert (moved["status"], moved["version"]) == ("in_progress", step["version"] + 1)


def test_the_case_is_checked_before_the_version(env):
    step = _ready_step(env)
    _set_case(env, "closed")
    with pytest.raises(CaseNotOpen):
        env.adapter.transition(step["id"], "in_progress", step["version"] + 5, {}, require_open_case=True)
    with pytest.raises(ToolError) as caught:  # without the requirement the stale version is a CONFLICT
        env.adapter.transition(step["id"], "in_progress", step["version"] + 5, {})
    assert caught.value.code == "CONFLICT"


@pytest.mark.parametrize("status", NOT_OPEN)
def test_create_with_the_requirement_is_refused_on_a_case_that_is_not_open(env, status):
    _set_case(env, status)
    changes = _change_count(env)
    with pytest.raises(CaseNotOpen) as caught:
        env.adapter.create("step", {"case_id": env.case_id, "step_id": "inquiry"}, "k1", require_open_case=True)
    assert caught.value.code == "INVALID_STATUS"
    assert _steps(env) == []
    assert _change_count(env) == changes


def test_create_with_the_requirement_succeeds_on_an_open_case_and_replays(env):
    fields = {"case_id": env.case_id, "step_id": "inquiry"}
    first = env.adapter.create("step", fields, "k1", require_open_case=True)
    again = env.adapter.create("step", fields, "k1", require_open_case=True)
    assert (first.created, again.created, again.item["id"]) == (True, False, first.item["id"])


def test_create_without_the_requirement_ignores_the_case_status(env):
    _set_case(env, "on_hold")
    created = env.adapter.create("step", {"case_id": env.case_id, "step_id": "inquiry"}, "k1")
    assert created.created is True


def test_create_with_the_requirement_refuses_a_replay_on_a_case_that_is_not_open(env):
    fields = {"case_id": env.case_id, "step_id": "inquiry"}
    env.adapter.create("step", fields, "k1")
    _set_case(env, "on_hold")
    with pytest.raises(CaseNotOpen):
        env.adapter.create("step", fields, "k1", require_open_case=True)
    assert env.adapter.create("step", fields, "k1").created is False  # no requirement: as before


@pytest.mark.parametrize("target", ["missing", "not_a_case"])
def test_a_case_that_is_missing_or_not_a_case_fails_closed(env, target):
    bad = "no-such-case" if target == "missing" else env.step()
    fields = {"case_id": bad, "step_id": "inquiry"}
    changes = _change_count(env)
    count = len(env.adapter.search())
    with pytest.raises(CaseNotOpen) as caught:
        env.adapter.create("step", fields, "orphan", require_open_case=True)
    assert caught.value.code == "INVALID_STATUS"
    orphan = env.adapter.create("step", fields, "orphan-direct").item  # a step the rules layer would refuse
    changes_after = _change_count(env)
    with pytest.raises(CaseNotOpen):
        env.adapter.transition(orphan["id"], "in_progress", orphan["version"], {}, require_open_case=True)
    assert env.adapter.get(orphan["id"]) == orphan
    assert _change_count(env) == changes_after
    assert changes_after == changes + 1 and len(env.adapter.search()) == count + 1


def test_create_without_a_case_id_fails_closed(env):
    changes = _change_count(env)
    with pytest.raises(CaseNotOpen):
        env.adapter.create("step", {"step_id": "inquiry"}, "no-case", require_open_case=True)
    assert _change_count(env) == changes


def test_transition_of_an_item_without_a_case_id_fails_closed(env):
    orphan = env.adapter.create("step", {"step_id": "inquiry"}, "no-case").item
    with pytest.raises(CaseNotOpen):
        env.adapter.transition(orphan["id"], "in_progress", orphan["version"], {}, require_open_case=True)


class _Spy:
    """Logs every statement run on one connection, in order."""

    def __init__(self, db, log):
        self._db, self._log = db, log

    def execute(self, sql, *args):
        self._log.append(" ".join(sql.split()))
        return self._db.execute(sql, *args)


@pytest.mark.parametrize("call", ["create", "transition"])
def test_the_case_is_read_on_the_writing_connection_inside_the_lock(env, monkeypatch, call):
    step = _ready_step(env)
    log: list[str] = []
    real = env.adapter._connect

    @contextmanager
    def connect():
        log.append("CONNECT")
        with real() as db:
            yield _Spy(db, log)

    monkeypatch.setattr(env.adapter, "_connect", connect)
    if call == "create":
        env.adapter.create("step", {"case_id": env.case_id, "step_id": "quote"}, "k-quote", require_open_case=True)
    else:
        env.adapter.transition(step["id"], "in_progress", step["version"], {}, require_open_case=True)
    assert log.count("CONNECT") == 1
    begin, commit = log.index("BEGIN IMMEDIATE"), log.index("COMMIT")
    reads = [i for i, sql in enumerate(log) if sql.startswith("SELECT") and "FROM items WHERE id = ?" in sql]
    writes = [i for i, sql in enumerate(log) if sql.startswith(("INSERT INTO items", "UPDATE items"))]
    case_reads = [i for i in reads if begin < i < commit]
    assert case_reads and writes
    assert min(case_reads) < min(writes)  # checked before the write, inside the transaction
    assert all(begin < i < commit for i in writes)


# --- nothing else changes ----------------------------------------------------------------------
def test_exceptions_and_other_writes_do_not_require_an_open_case(env, monkeypatch):
    _set_case(env, "on_hold")
    seen = []
    real = env.adapter.create

    def create(*args, **kwargs):
        seen.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(env.adapter, "create", create)
    result = env.create(type="exception", fields={"exception_type": "other"})
    assert result["created"] is True
    assert seen == [{}]  # the exception item is not asked for the requirement


def test_the_rules_layer_still_runs_its_early_check(env, monkeypatch):
    calls = []
    real = env.rules._check_case_open
    monkeypatch.setattr(env.rules, "_check_case_open", lambda case_id: (calls.append(case_id), real(case_id))[1])
    env.claim(env.create()["item"]["id"])
    assert calls == [env.case_id, env.case_id]


def test_the_message_and_code_are_the_ones_of_the_early_check(env):
    _set_case(env, "on_hold")
    with pytest.raises(ToolError) as caught:
        env.create()
    _refusal(caught)
