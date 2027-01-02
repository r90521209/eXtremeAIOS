"""Acceptance tests of ``aios.tools.case`` (XAIOS-300, D73): one test per criterion (D45)."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import context
from aios.common.config import load_for_service
from aios.evidence import chain
from aios.tools import case

TENANT = "demo-tw-mfg"
HUMAN = "human:ops.duty"


@dataclass
class Env:
    adapter: LocalTrackerAdapter
    case_id: str
    exception_id: str


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    adapter = LocalTrackerAdapter()
    case_id = adapter.create("case", {"process_id": "o2c", "title": "case-1"}, "case-1").item["id"]
    exception = adapter.create(
        "exception",
        {
            "case_id": case_id,
            "process_id": "o2c",
            "title": "missing info",
            "exception_type": "missing_information",
            "owner_role": "ops_duty",
            "step_id": "intake",
        },
        "exception-1",
    ).item
    yield Env(adapter, case_id, exception["id"])
    context._reset_for_tests()


def _changes(case_id: str) -> list[dict]:
    return [r for r in chain.read(case_id) if r["kind"] == "work_item_change"]


def _snapshot(env: Env) -> tuple:
    return (
        env.adapter.get(env.case_id)["version"],
        env.adapter.get(env.exception_id)["version"],
        len(chain.read(env.case_id)),
    )


def test_ac1_resolve_exception(env):
    n = len(chain.read(env.case_id))
    assert case.main(["resolve-exception", env.exception_id, "--as", HUMAN, "--resolution", "supplied the data"]) == 0
    item = env.adapter.get(env.exception_id)
    assert (item["status"], item["resolution"]) == ("resolved", "supplied the data")
    assert len(chain.read(env.case_id)) == n + 1
    record = _changes(env.case_id)[-1]
    assert record["data"]["operation"] == "resolve_exception"
    assert record["data"]["step_id"] == "intake"
    assert record["actor"]["id"] == HUMAN
    assert record["step_id"] is None


def test_ac2_cancel_case(env):
    n = len(chain.read(env.case_id))
    assert case.main(["cancel", env.case_id, "--as", HUMAN, "--reason", "customer withdrew"]) == 0
    assert env.adapter.get(env.case_id)["status"] == "cancelled"
    assert len(chain.read(env.case_id)) == n + 1
    record = _changes(env.case_id)[-1]
    assert record["data"]["operation"] == "cancel_case"
    assert record["data"]["reason"] == "customer withdrew"
    assert record["actor"]["id"] == HUMAN


def test_ac3_bad_actor_or_text_changes_nothing(env):
    agent = min(load_for_service().roster)
    before = _snapshot(env)
    bad = [
        ["resolve-exception", env.exception_id, "--as", agent, "--resolution", "x"],
        ["resolve-exception", env.exception_id, "--as", "ops.duty", "--resolution", "x"],
        ["resolve-exception", env.exception_id, "--as", HUMAN, "--resolution", "  "],
        ["cancel", env.case_id, "--as", agent, "--reason", "x"],
        ["cancel", env.case_id, "--as", "service:dispatcher", "--reason", "x"],
        ["cancel", env.case_id, "--as", HUMAN, "--reason", ""],
    ]
    assert [case.main(argv) for argv in bad] == [1] * len(bad)
    assert _snapshot(env) == before


def test_ac4_wrong_state_or_missing_item_changes_nothing(env):
    assert case.main(["resolve-exception", env.exception_id, "--as", HUMAN, "--resolution", "done"]) == 0
    assert case.main(["cancel", env.case_id, "--as", HUMAN, "--reason", "stop"]) == 0
    closed = env.adapter.create("case", {"process_id": "o2c", "title": "case-2"}, "case-2").item
    closed = env.adapter.transition(closed["id"], "closed", closed["version"])
    before = (*_snapshot(env), env.adapter.get(closed["id"])["version"], len(chain.read(closed["id"])))
    bad = [
        ["resolve-exception", env.exception_id, "--as", HUMAN, "--resolution", "again"],  # already resolved
        ["resolve-exception", env.case_id, "--as", HUMAN, "--resolution", "x"],  # not an exception
        ["cancel", env.case_id, "--as", HUMAN, "--reason", "again"],  # already cancelled
        ["cancel", closed["id"], "--as", HUMAN, "--reason", "x"],  # already closed
        ["cancel", env.exception_id, "--as", HUMAN, "--reason", "x"],  # not a case
        ["cancel", "no-such-case", "--as", HUMAN, "--reason", "x"],
        ["resolve-exception", "no-such-item", "--as", HUMAN, "--resolution", "x"],
    ]
    assert [case.main(argv) for argv in bad] == [1] * len(bad)
    after = (*_snapshot(env), env.adapter.get(closed["id"])["version"], len(chain.read(closed["id"])))
    assert after == before


def _hold(env: Env, case_id: str) -> None:
    env.adapter.transition(case_id, "on_hold", env.adapter.get(case_id)["version"])


def test_resume_opens_a_held_case_with_evidence(env):
    """XAIOS-370 AC1."""
    _hold(env, env.case_id)
    assert case.main(["resolve-exception", env.exception_id, "--as", HUMAN, "--resolution", "done"]) == 0
    n = len(chain.read(env.case_id))
    assert case.main(["resume", env.case_id, "--as", HUMAN, "--reason", "checked by hand"]) == 0
    assert env.adapter.get(env.case_id)["status"] == "open"
    assert len(chain.read(env.case_id)) == n + 1
    record = _changes(env.case_id)[-1]
    assert (record["data"]["operation"], record["data"]["reason"]) == ("resume_case", "checked by hand")
    assert record["actor"]["id"] == HUMAN


def test_resume_refusals_change_nothing(env, monkeypatch, capsys):
    """XAIOS-370 AC2."""
    def resume(case_id: str, actor: str = HUMAN, reason: str = "go on") -> int:
        return case.main(["resume", case_id, "--as", actor, "--reason", reason])

    script = env.adapter.create("case", {"process_id": "o2c", "title": "s", "facts": {"handler": "script"}}, "s").item["id"]
    waiting = env.adapter.create("case", {"process_id": "o2c", "title": "w"}, "w").item["id"]
    running = env.adapter.create("case", {"process_id": "o2c", "title": "r"}, "r").item["id"]
    for case_id in (env.case_id, script, waiting):
        _hold(env, case_id)
    cases = (env.case_id, script, waiting, running)

    def everything() -> tuple:
        items = [(i["id"], i["status"], i["version"]) for i in env.adapter.search()]
        return sorted(items), [len(chain.read(c)) for c in cases]

    before = everything()
    assert resume(env.case_id) == 1  # an exception is still open
    assert env.exception_id in capsys.readouterr().err
    assert resume(running) == 1  # not on hold
    assert resume(script) == 1
    assert "never wakes" in capsys.readouterr().err
    assert resume(waiting, actor=min(load_for_service().roster)) == 1
    assert resume(waiting, actor="service:dispatcher") == 1
    assert resume(waiting, reason="  ") == 1
    assert everything() == before

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(chain, "append", broken)
    assert resume(waiting) == 4
    assert env.adapter.get(waiting)["status"] == "on_hold"


def test_ac5_evidence_failure_leaves_tracker_unchanged(env, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(chain, "append", broken)
    assert case.main(["resolve-exception", env.exception_id, "--as", HUMAN, "--resolution", "x"]) == 4
    assert case.main(["cancel", env.case_id, "--as", HUMAN, "--reason", "x"]) == 4
    assert env.adapter.get(env.exception_id)["status"] == "open"
    assert env.adapter.get(env.case_id)["status"] == "open"
