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


def test_ac5_evidence_failure_leaves_tracker_unchanged(env, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(chain, "append", broken)
    assert case.main(["resolve-exception", env.exception_id, "--as", HUMAN, "--resolution", "x"]) == 4
    assert case.main(["cancel", env.case_id, "--as", HUMAN, "--reason", "x"]) == 4
    assert env.adapter.get(env.exception_id)["status"] == "open"
    assert env.adapter.get(env.case_id)["status"] == "open"
