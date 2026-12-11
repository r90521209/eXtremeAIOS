"""Independent tester coverage for XAIOS-81 (D36 case-open check inside the adapter transaction).

Derived from the acceptance criteria only. Temp dirs, no ports, no sleeps.
"""

from __future__ import annotations

import sqlite3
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
from test_tracker_rules import BOSS, NOW, SALES, TENANT, Env

MESSAGE = "the case is not open, so no step of it can be created or claimed; stop working on it."
NOT_OPEN = ["on_hold", "closed", "cancelled", "some_future_status", "OPEN"]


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


def _flip_after_precheck(env: Env, monkeypatch: pytest.MonkeyPatch, status: str) -> list[str]:
    real, flips = env.rules._check_case_open, []

    def check(case_id):
        real(case_id)
        flips.append(status)
        if len(flips) == 1:
            _set_case(env, status)

    monkeypatch.setattr(env.rules, "_check_case_open", check)
    return flips


def _rows(env: Env) -> list[tuple]:
    db = sqlite3.connect(env.adapter._path)
    try:
        items = db.execute("SELECT id, status, version, fields FROM items ORDER BY id").fetchall()
        changes = db.execute("SELECT item_id, version FROM changes ORDER BY rowid").fetchall()
    finally:
        db.close()
    return [tuple(items), tuple(changes)]


def _denials(env: Env) -> list[dict]:
    assert chain.verify(env.case_id).ok
    return env.records(kind="guard_denial")


def _assert_refusal(caught: pytest.ExceptionInfo[ToolError]) -> None:
    assert caught.value.code == "INVALID_STATUS"
    assert caught.value.message == MESSAGE == rules_module._CASE_NOT_OPEN
    assert caught.value.retryable is False


# ---- AC1/AC3: create race ------------------------------------------------------------------
@pytest.mark.parametrize("status", NOT_OPEN)
def test_create_race_refused_leaves_db_identical_except_case(env, monkeypatch, status):
    _flip_after_precheck(env, monkeypatch, status)
    with pytest.raises(ToolError) as caught:
        env.create()
    _assert_refusal(caught)
    items, changes = _rows(env)
    assert [i for i in items if "step" in i[3] and "inquiry" in i[3]] == []
    assert len(changes) == 2  # case creation and the case flip, nothing for a step
    assert {c[0] for c in changes} == {env.case_id}
    denials = _denials(env)
    assert len(denials) == 1
    assert denials[0]["data"]["rule"] == "case_status"
    assert env.records(kind="work_item_change") == []
    assert env.adapter.search(type="step", case_id=env.case_id) == []


def test_create_retry_after_reopen_creates(env, monkeypatch):
    _flip_after_precheck(env, monkeypatch, "on_hold")
    with pytest.raises(ToolError):
        env.create()
    monkeypatch.undo()
    _set_case(env, "open")
    result = env.create()
    assert result["created"] is True
    assert len(env.records(kind="work_item_change")) == 1
    assert len(_denials(env)) == 1


# ---- AC2/AC3: claim race -------------------------------------------------------------------
@pytest.mark.parametrize("status", NOT_OPEN)
def test_claim_race_refused_once_without_retry(env, monkeypatch, status):
    item_id = env.step()
    before, rows_before = env.adapter.get(item_id), _rows(env)
    calls = []
    real = env.adapter.transition

    def spy(*args, **kwargs):
        calls.append((args, kwargs))
        return real(*args, **kwargs)

    monkeypatch.setattr(env.adapter, "transition", spy)
    flips = _flip_after_precheck(env, monkeypatch, status)
    with pytest.raises(ToolError) as caught:
        env.claim(item_id)
    _assert_refusal(caught)
    claim_calls = [c for c in calls if c[0][0] == item_id]
    assert len(claim_calls) == 1
    assert claim_calls[0][1].get("require_open_case") is True
    assert len(flips) == 1  # one early check, one write attempt: not five CONFLICT retries
    after = env.adapter.get(item_id)
    assert (after["status"], after["lease"], after["version"]) == ("ready", None, before["version"])
    assert len(_denials(env)) == 1
    assert env.records(kind="work_item_change") == []
    changes = _rows(env)[1]
    assert len(changes) == len(rows_before[1]) + 1  # only the case flip


def test_claim_succeeds_after_reopen(env, monkeypatch):
    item_id = env.step()
    _flip_after_precheck(env, monkeypatch, "closed")
    with pytest.raises(ToolError):
        env.claim(item_id)
    monkeypatch.undo()
    _set_case(env, "open")
    assert env.claim(item_id)["status"] == "in_progress"


def test_claim_precheck_alone_still_one_denial(env):
    item_id = env.step()
    _set_case(env, "on_hold")
    with pytest.raises(ToolError) as caught:
        env.claim(item_id)
    _assert_refusal(caught)
    assert len(_denials(env)) == 1


# ---- AC4: fail closed ----------------------------------------------------------------------
def _orphan(env: Env, case_id) -> dict:
    return env.adapter.create(
        "step", {"case_id": case_id, "step_id": "inquiry", "process_id": "o2c", "role": "sales"}, "orphan"
    ).item


@pytest.mark.parametrize("target", ["missing", "item_not_case", "empty_string"])
def test_create_and_transition_fail_closed_on_bad_case(env, target):
    bad = {"missing": "no-such", "item_not_case": env.step("quote"), "empty_string": ""}[target]
    rows = _rows(env)
    with pytest.raises(CaseNotOpen) as caught:
        env.adapter.create("step", {"case_id": bad, "step_id": "inquiry"}, "k-bad", require_open_case=True)
    assert caught.value.code == "INVALID_STATUS"
    assert _rows(env) == rows
    if target != "empty_string":
        orphan = _orphan(env, bad)
        rows = _rows(env)
        with pytest.raises(CaseNotOpen):
            env.adapter.transition(orphan["id"], "in_progress", orphan["version"], {}, require_open_case=True)
        assert _rows(env) == rows


def test_create_without_case_id_and_non_string_case_id_fail_closed(env):
    rows = _rows(env)
    with pytest.raises(CaseNotOpen):
        env.adapter.create("step", {"step_id": "inquiry"}, "k-none", require_open_case=True)
    for bad in (123, ["x"], {"a": 1}, None):
        with pytest.raises(ToolError) as caught:  # CaseNotOpen is a ToolError; either way nothing is written
            env.adapter.create("step", {"case_id": bad, "step_id": "inquiry"}, "k-odd", require_open_case=True)
        assert caught.value.code in ("INVALID_STATUS", "SCHEMA_VIOLATION")
    assert _rows(env) == rows


def test_case_not_open_is_a_tool_error_with_invalid_status():
    assert issubclass(CaseNotOpen, ToolError)
    assert CaseNotOpen().code == "INVALID_STATUS"


# ---- AC5: replay ---------------------------------------------------------------------------
def test_replay_with_skipped_precheck_recovers_and_leaves_step(env, monkeypatch):
    first = env.create()["item"]
    _set_case(env, "on_hold")
    monkeypatch.setattr(env.rules, "_check_case_open", lambda case_id: None)
    real, calls = env.adapter.search, []

    def blind(*args, **kwargs):
        calls.append(1)
        return [] if len(calls) == 1 else real(*args, **kwargs)

    monkeypatch.setattr(env.adapter, "search", blind)
    recovered = []
    real_recover = env.rules._recover_create
    monkeypatch.setattr(
        env.rules, "_recover_create", lambda item, a, r: (recovered.append(item["id"]), real_recover(item, a, r))[1]
    )
    rows = _rows(env)
    with pytest.raises(ToolError) as caught:
        env.create()
    _assert_refusal(caught)
    assert recovered == [first["id"]]
    assert _rows(env) == rows
    assert env.adapter.get(first["id"]) == first
    assert len(_denials(env)) == 1


# ---- AC6: adapter alone --------------------------------------------------------------------
def test_adapter_transition_open_equals_default(env):
    a, b = env.adapter.get(env.step()), env.adapter.get(env.step("quote"))
    plain = env.adapter.transition(a["id"], "in_progress", a["version"], {"outcome": None})
    checked = env.adapter.transition(b["id"], "in_progress", b["version"], {"outcome": None}, require_open_case=True)
    drop = ("id", "step_id", "created_at", "updated_at")
    assert {k: v for k, v in plain.items() if k not in drop} == {k: v for k, v in checked.items() if k not in drop}
    assert checked["version"] == b["version"] + 1
    assert _rows(env)[1].count((b["id"], b["version"] + 1)) == 1


def test_adapter_transition_on_hold_refused_but_default_succeeds(env):
    step = env.adapter.get(env.step())
    _set_case(env, "on_hold")
    rows = _rows(env)
    with pytest.raises(CaseNotOpen):
        env.adapter.transition(step["id"], "in_progress", step["version"], {}, require_open_case=True)
    assert _rows(env) == rows
    moved = env.adapter.transition(step["id"], "in_progress", step["version"], {})
    assert moved["version"] == step["version"] + 1


def test_flag_is_keyword_only_and_defaults_off(env):
    step = env.adapter.get(env.step())
    with pytest.raises(TypeError):
        env.adapter.transition(step["id"], "in_progress", step["version"], {}, True)  # type: ignore[misc]
    with pytest.raises(TypeError):
        env.adapter.create("step", {"case_id": env.case_id, "step_id": "inquiry"}, "k", {}, True)  # type: ignore[misc]


def test_case_read_is_inside_the_write_lock_so_a_second_writer_cannot_interleave(env, monkeypatch):
    """After the case row is read, a second connection cannot take the write lock until COMMIT."""
    step = env.adapter.get(env.step())
    real_connect = env.adapter._connect
    outcome: list[str] = []

    class Spy:
        def __init__(self, db):
            self._db = db

        def execute(self, sql, *args):
            result = self._db.execute(sql, *args)
            reads_item = sql.lstrip().startswith("SELECT") and "FROM items WHERE id = ?" in " ".join(sql.split())
            if reads_item and not outcome:
                other = sqlite3.connect(env.adapter._path, timeout=0, isolation_level=None)
                try:
                    other.execute("BEGIN IMMEDIATE")
                    outcome.append("got-lock")
                    other.execute("ROLLBACK")
                except sqlite3.OperationalError:
                    outcome.append("blocked")
                finally:
                    other.close()
            return result

    @contextmanager
    def connect():
        with real_connect() as db:
            yield Spy(db)

    monkeypatch.setattr(env.adapter, "_connect", connect)
    env.adapter.transition(step["id"], "in_progress", step["version"], {}, require_open_case=True)
    assert outcome == ["blocked"]


@pytest.mark.parametrize("call", ["create", "transition"])
def test_flip_between_precheck_style_read_and_write_is_caught(env, monkeypatch, call):
    """A writer that sneaks in just before the adapter's transaction is seen by the in-transaction check."""
    step = env.adapter.get(env.step())
    real_tx = env.adapter._transaction
    done = []

    @contextmanager
    def tx():
        if not done:
            done.append(1)
            _set_case(env, "closed")
        with real_tx() as db:
            yield db

    monkeypatch.setattr(env.adapter, "_transaction", tx)
    with pytest.raises(CaseNotOpen):
        if call == "create":
            env.adapter.create("step", {"case_id": env.case_id, "step_id": "quote"}, "kq", require_open_case=True)
        else:
            env.adapter.transition(step["id"], "in_progress", step["version"], {}, require_open_case=True)
    monkeypatch.undo()
    assert env.adapter.get(step["id"]) == step
    assert env.adapter.search(type="step", case_id=env.case_id) == [step]


# ---- AC7: scope unchanged ------------------------------------------------------------------
def test_exception_created_on_non_open_case_without_flag(env, monkeypatch):
    _set_case(env, "on_hold")
    seen = []
    real = env.adapter.create
    monkeypatch.setattr(env.adapter, "create", lambda *a, **k: (seen.append(k), real(*a, **k))[1])
    result = env.create(type="exception", fields={"exception_type": "other"})
    assert result["created"] is True
    assert all("require_open_case" not in k for k in seen)


def test_approval_created_on_non_open_case(env, monkeypatch):
    lease = {"holder": SALES, "run_id": "r", "expires_at": "2099-01-01T00:00:00+00:00"}
    step_id = env.step(status="in_progress", lease=lease)
    _set_case(env, "on_hold")
    seen = []
    real = env.adapter.create
    monkeypatch.setattr(env.adapter, "create", lambda *a, **k: (seen.append(k), real(*a, **k))[1])
    result = env.rules.create_approval(
        "A1", env.case_id, step_id, "sales_manager", "h1", "Approve A1", "details", "run-gw"
    )
    assert result["created"] is True and result["item"]["type"] == "approval"
    assert all("require_open_case" not in k for k in seen)


def test_patch_facts_comment_and_status_unaffected_on_non_open_case(env):
    _set_case(env, "on_hold")
    env.rules.add_comment(BOSS, "r", env.case_id, "hello")
    version = env.adapter.get(env.case_id)["version"]
    patched = env.rules.patch_case_facts(BOSS, "r", env.case_id, {"quote": {"id": "q"}}, version)
    assert patched["case"]["facts"]["quote"]["id"] == "q"
    reopened = env.rules.set_case_status(
        BOSS, "r", env.case_id, "open", env.adapter.get(env.case_id)["version"], "back"
    )
    assert reopened["case"]["status"] == "open"
    assert _denials(env) == []


def test_transition_item_unaffected_on_non_open_case(env):
    step_id = env.step()
    env.claim(step_id)
    _set_case(env, "on_hold")
    version = env.adapter.get(step_id)["version"]
    out = env.rules.transition_item(
        SALES, "run-arg", step_id, "waiting", version, wake_at="2099-01-01T09:00:00+08:00", note="n"
    )
    assert out["item"]["status"] == "waiting"
    assert _denials(env) == []


def test_sales_agent_claim_error_is_not_retryable_conflict_code(env, monkeypatch):
    item_id = env.step()
    _flip_after_precheck(env, monkeypatch, "on_hold")
    with pytest.raises(ToolError) as caught:
        env.claim(item_id, actor=SALES)
    assert caught.value.code != "CONFLICT"


@pytest.mark.parametrize("call", ["create", "transition"])
def test_the_case_row_is_read_on_the_writing_connection_between_begin_and_commit(env, monkeypatch, call):
    step = env.adapter.get(env.step())
    log: list[tuple[str, tuple]] = []
    connections: list[int] = []
    real_connect = env.adapter._connect

    class Spy:
        def __init__(self, db):
            self._db = db

        def execute(self, sql, *args):
            log.append((" ".join(sql.split()), args[0] if args else ()))
            return self._db.execute(sql, *args)

    @contextmanager
    def connect():
        connections.append(1)
        with real_connect() as db:
            yield Spy(db)

    monkeypatch.setattr(env.adapter, "_connect", connect)
    if call == "create":
        env.adapter.create("step", {"case_id": env.case_id, "step_id": "quote"}, "kq", require_open_case=True)
    else:
        env.adapter.transition(step["id"], "in_progress", step["version"], {}, require_open_case=True)
    assert len(connections) == 1  # check and write share one connection
    sqls = [entry[0] for entry in log]
    begin, commit = sqls.index("BEGIN IMMEDIATE"), sqls.index("COMMIT")
    case_reads = [
        i for i, (sql, params) in enumerate(log) if sql.startswith("SELECT") and tuple(params) == (env.case_id,)
    ]
    assert case_reads
    assert all(begin < i < commit for i in case_reads)
