"""Independent tests for XAIOS-55: gaps not covered by test_tracker_rules.py.

Mainly: the same step (or exception key) created by two processes at once, and a few lease,
identity and cross-process edges. Data lives in ``tmp_path``.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import timedelta, timezone

import pytest
from aios.evidence import chain
from test_tracker_rules import BOSS, NOW, REPO, SALES, env  # noqa: F401 - env is a fixture

# Each child passes every check, then waits until the other has too before it stores.
_CREATOR = """
import sys, time
from pathlib import Path
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common.config import load_for_service
from aios.tracker.rules import TrackerRules

case_id, gate, me, item_type, field, value = sys.argv[1], Path(sys.argv[2]), *sys.argv[3:7]
config = load_for_service()
adapter = LocalTrackerAdapter()
real = adapter.create

def create(*args, **kwargs):
    (gate / me).touch()
    deadline = time.monotonic() + 60
    while len(list(gate.iterdir())) < 2:
        if time.monotonic() > deadline:
            raise SystemExit("the other creator never arrived")
        time.sleep(0.01)
    return real(*args, **kwargs)

adapter.create = create
key = "same" if item_type == "exception" else "key-" + me
result = TrackerRules(adapter, roster=config.roster, processes=config.processes).create_item(
    "o2c-orchestrator", "run-" + me, item_type, case_id, {field: value}, key
)
print(result["created"], result["item"]["id"])
"""


@pytest.mark.parametrize(
    ("item_type", "field", "value", "kinds"),
    [
        ("step", "step_id", "inquiry", ["work_item_change"]),  # different caller keys
        ("exception", "exception_type", "other", ["exception", "work_item_change"]),  # same key
    ],
)
def test_two_processes_create_the_same_item(env, tmp_path, item_type, field, value, kinds):  # noqa: F811
    gate = tmp_path / "gate"
    gate.mkdir()
    child_env = {**os.environ, "PYTHONPATH": str(REPO / "services")}
    children = [
        subprocess.Popen(
            [sys.executable, "-c", _CREATOR, env.case_id, str(gate), name, item_type, field, value],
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
            results.append(out.split())
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
    assert sorted(created for created, _ in results) == ["False", "True"]
    assert len({item_id for _, item_id in results}) == 1
    assert len(env.adapter.search(type=item_type)) == 1
    assert sorted(r["kind"] for r in env.records()) == kinds
    assert chain.verify(env.case_id).ok


def test_the_holder_cannot_extend_its_own_valid_lease(env):  # noqa: F811
    item_id = env.step()
    env.claim(item_id)
    env.refused(lambda: env.claim(item_id, minutes=999), "ALREADY_CLAIMED", "claim")


@pytest.mark.parametrize("hours", [-12, 8, 14])
def test_lease_expiry_is_compared_as_an_instant_not_as_text(env, hours):  # noqa: F811
    expires = (NOW + timedelta(seconds=1)).astimezone(timezone(timedelta(hours=hours)))
    item_id = env.step(status="in_progress", lease={"holder": SALES, "expires_at": expires.isoformat()})
    env.refused(lambda: env.claim(item_id), "ALREADY_CLAIMED", "claim")
    env.clock.advance(timedelta(seconds=2))
    assert env.claim(item_id)["status"] == "in_progress"


@pytest.mark.parametrize("actor", ["", "   ", {"id": BOSS}, 0, "O2C-ORCHESTRATOR", BOSS + " "])
def test_malformed_or_lookalike_actor_is_refused_and_recorded(env, actor):  # noqa: F811
    code, rule = ("SCHEMA_VIOLATION", "input")
    if isinstance(actor, str) and actor.strip():
        code, rule = ("NOT_IN_ROSTER", "identity")
    env.refused(lambda: env.create(actor=actor), code, rule)


@pytest.mark.parametrize("item_type", ["step", "exception"])
def test_orchestrator_cannot_write_into_a_case_of_another_process(env, item_type):  # noqa: F811
    other = env.case("p2p-case", "p2p")
    fields = {"step_id": "requisition"} if item_type == "step" else {"exception_type": "other"}
    env.refused(
        lambda: env.create(type=item_type, case_id=other, fields=fields),
        "FORBIDDEN_TYPE", "creator", chain_case=other,
    )


def test_repeating_an_exception_key_with_other_content_changes_nothing(env):  # noqa: F811
    first = env.create(type="exception", fields={"exception_type": "other"})["item"]
    before, count = env.snapshot(), len(env.records())
    again = env.create(actor=SALES, type="exception", fields={"exception_type": "amount_mismatch"})
    assert again == {"item": first, "created": False}
    assert (env.snapshot(), len(env.records())) == (before, count)
