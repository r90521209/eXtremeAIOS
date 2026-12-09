"""Pre-checks of ``simulate_action`` and their refusals (XAIOS-60, gateway.md section 2).

Every refusal breaks exactly one thing of an otherwise legal call and checks the error code,
the rule named by the one new ``guard_denial``, that the action store stayed empty and that
neither the ERP adapter nor a function of the action module was touched. The configuration is
the repository's; tracker, evidence and store live in ``tmp_path``.
"""

from __future__ import annotations

import sqlite3
import sys
import types
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.gateway import engine

TENANT = "demo-tw-mfg"
SALES = "o2c-sales"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
MODULE = "aios.gateway.actions.message_send"
PAYLOAD = {"to_customer_id": "C-1", "template": "free_text", "variables": {}, "related_document_id": "D-1"}


class UntouchableErp:
    """Any use of the ERP adapter is a failure of these tests."""

    def __init__(self) -> None:
        self.used: list[str] = []

    def __getattr__(self, name: str) -> Any:
        self.used.append(name)
        raise AssertionError(f"the ERP adapter was used: {name}")


class Tracker:
    """The injected tracker interface over the real local adapter."""

    def __init__(self, adapter: LocalTrackerAdapter) -> None:
        self.adapter = adapter
        self.failure: Exception | None = None

    def get_item(self, item_id: str) -> dict[str, Any]:
        if self.failure is not None:
            raise self.failure
        return {"item": self.adapter.get(item_id), "comments": []}


class Env:
    def __init__(self, data_dir: Path, ticking: clock.FixedClock) -> None:
        self.data_dir = data_dir
        self.clock = ticking
        self.adapter = LocalTrackerAdapter()
        self.tracker = Tracker(self.adapter)
        self.erp = UntouchableErp()
        self.gateway = engine.start(erp=self.erp, tracker=self.tracker)
        self.case_id = self.case("case-1")
        self.step_id = self.step()
        self.module_calls: list[str] = []

    def case(self, key: str) -> str:
        return self.adapter.create("case", {"process_id": "o2c", "title": key}, key).item["id"]

    def lease(self, holder: str = SALES, minutes: int = 20) -> dict[str, str]:
        return {"holder": holder, "run_id": "run-claim", "expires_at": (NOW + timedelta(minutes=minutes)).isoformat()}

    def step(self, key: str = "s", **changes: Any) -> str:
        fields = {
            "case_id": self.case_id,
            "process_id": "o2c",
            "step_id": "inquiry",
            "role": "sales",
            "status": "in_progress",
            "lease": self.lease(),
            **changes,
        }
        return self.adapter.create("step", fields, key).item["id"]

    def args(self, **changes: Any) -> dict[str, Any]:
        return {
            "actor": SALES,
            "run_id": "run-arg",
            "case_id": self.case_id,
            "step_item_id": self.step_id,
            "action_type": "message.send",
            "payload": dict(PAYLOAD),
            **changes,
        }

    def stored(self) -> int:
        db = sqlite3.connect(self.data_dir / "gateway" / "actions.sqlite")
        try:
            return sum(db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                       for t in ("action_requests", "state_history"))
        finally:
            db.close()

    def refused(self, code: str, rule: str, *, chain_case: str | None = None, **changes: Any) -> dict[str, Any]:
        args = self.args(**changes)
        chain_case = self.case_id if chain_case is None else chain_case
        before = len(chain.read(chain_case))
        with pytest.raises(ToolError) as caught:
            self.gateway.simulate_action(**args)
        assert caught.value.code == code, caught.value
        new = chain.read(chain_case)[before:]
        assert [r["kind"] for r in new] == ["guard_denial"]
        assert (new[0]["data"]["tool"], new[0]["data"]["rule"], new[0]["data"]["code"]) == (
            "simulate_action", rule, code,
        )
        assert new[0]["run_id"] == "run-ctx"
        assert chain.verify(chain_case).ok
        self.untouched()
        return new[0]

    def untouched(self) -> None:
        assert self.stored() == 0
        assert self.erp.used == []
        assert self.module_calls == []

    def module(self, monkeypatch: pytest.MonkeyPatch, schema: Any) -> None:
        """Put an action module for message.send in place; calling it is recorded."""
        module = types.ModuleType(MODULE)
        module.PAYLOAD_SCHEMA = schema
        for name in ("derive", "check_invariants", "verify"):
            setattr(module, name, lambda *a, _name=name: self.module_calls.append(_name))
        monkeypatch.setitem(sys.modules, MODULE, module)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    ticking = clock.FixedClock(NOW)
    with clock.use_clock(ticking):
        yield Env(tmp_path / TENANT, ticking)
    context._reset_for_tests()


# --- legal calls --------------------------------------------------------------------------
def test_legal_call_passes_every_pre_check(env):
    assert env.gateway.precheck_simulation(**env.args())["id"] == env.step_id
    assert chain.read(env.case_id) == []
    assert chain.read("_platform") == []
    env.untouched()


def test_lease_is_still_valid_at_its_expiry_instant(env):
    env.clock.advance(timedelta(minutes=20))
    assert env.gateway.precheck_simulation(**env.args())["id"] == env.step_id


def test_module_without_a_schema_adds_no_check(env, monkeypatch):
    env.module(monkeypatch, None)
    env.gateway.precheck_simulation(**env.args())
    env.untouched()


def test_a_legal_call_without_an_action_module_creates_nothing(env):
    # XAIOS-92: the pre-checks pass, but message.send has no module yet: INTERNAL_ERROR, no
    # request, one exception record (the simulation itself is tested in test_gateway_simulate.py).
    with pytest.raises(ToolError) as caught:
        env.gateway.simulate_action(**env.args())
    assert caught.value.code == "INTERNAL_ERROR"
    assert [r["kind"] for r in chain.read(env.case_id)] == ["exception"]
    env.untouched()


def test_the_suspend_flag_does_not_block_the_read_tool(env):
    (env.data_dir / "gateway" / engine.SUSPEND_FLAG_NAME).write_text("", encoding="utf-8")
    env.gateway.precheck_simulation(**env.args())


# --- identity, catalog, grant -------------------------------------------------------------
@pytest.mark.parametrize("actor", ["stranger", "developer", "human:builder"])
def test_actor_outside_the_roster(env, actor):
    record = env.refused("NOT_IN_ROSTER", "identity", actor=actor)
    assert record["data"] == {
        "tool": "simulate_action", "rule": "identity", "code": "NOT_IN_ROSTER", "actor": actor, "run_id": "run-arg",
    }
    assert record["step_id"] == "inquiry"


@pytest.mark.parametrize("action_type", ["no.such_action", "os"])
def test_action_outside_the_catalog(env, action_type):
    env.refused("UNKNOWN_ACTION", "unknown_action", action_type=action_type)


@pytest.mark.parametrize("actor", ["o2c-credit", "o2c-orchestrator", "assurance-verifier"])
def test_action_not_granted_to_the_actor(env, actor):
    # The actor even holds the lease: only the grant stands in the way.
    step = env.step("theirs", lease=env.lease(actor))
    env.refused("NOT_IN_ROSTER", "grant", actor=actor, step_item_id=step)


# --- the step -----------------------------------------------------------------------------
def test_step_item_that_does_not_exist(env):
    env.refused("STEP_NOT_CLAIMED", "step_claim", step_item_id="01JZZZZZZZZZZZZZZZZZZZZZZZ")


def test_step_item_id_naming_something_else(env):
    # Looks claimed in every other respect.
    item = env.adapter.create(
        "exception", {"case_id": env.case_id, "process_id": "o2c", "status": "in_progress"}, "x"
    ).item["id"]
    env.refused("STEP_NOT_CLAIMED", "step_claim", step_item_id=item)


def test_step_item_id_naming_the_case(env):
    env.refused("STEP_NOT_CLAIMED", "step_claim", step_item_id=env.case_id)


def test_step_of_another_case(env):
    other = env.case("case-2")
    record = env.refused("STEP_NOT_CLAIMED", "step_claim", case_id=other, chain_case=other)
    assert record["step_id"] is None


@pytest.mark.parametrize("status", ["ready", "waiting", "awaiting_approval", "blocked", "done", "cancelled"])
def test_step_not_in_progress(env, status):
    env.refused("STEP_NOT_CLAIMED", "step_claim", step_item_id=env.step(status, status=status))


def test_lease_held_by_someone_else(env):
    # o2c-fulfillment is granted message.send, but the lease is o2c-sales's.
    env.refused("STEP_NOT_CLAIMED", "step_claim", actor="o2c-fulfillment")


@pytest.mark.parametrize(
    "lease",
    [None, "o2c-sales", {"holder": SALES}, {"holder": SALES, "expires_at": "soon"},
     {"holder": SALES, "expires_at": "2027-01-01T00:00:00"}],
)
def test_unreadable_lease(env, lease):
    env.refused("STEP_NOT_CLAIMED", "step_claim", step_item_id=env.step("bad", lease=lease))


def test_expired_lease(env):
    env.clock.advance(timedelta(minutes=20, microseconds=1))
    env.refused("STEP_NOT_CLAIMED", "step_claim")


def test_the_step_is_read_on_every_call(env):
    env.gateway.precheck_simulation(**env.args())
    item = env.adapter.get(env.step_id)
    env.adapter.transition(env.step_id, "ready", item["version"], {"lease": None})
    env.refused("STEP_NOT_CLAIMED", "step_claim")


# --- the step's actions -------------------------------------------------------------------
def test_granted_action_that_the_step_does_not_list(env):
    # o2c-sales holds quote.issue; the inquiry step lists only message.send.
    env.refused("SCHEMA_VIOLATION", "step_actions", action_type="quote.issue")


@pytest.mark.parametrize("changes", [{"step_id": "no_such_step"}, {"process_id": "nope"}])
def test_step_item_without_a_definition(env, changes):
    env.refused("SCHEMA_VIOLATION", "step_actions", step_item_id=env.step("odd", **changes))


# --- payload and other inputs -------------------------------------------------------------
@pytest.mark.parametrize("payload", [None, [], "text", 1])
def test_payload_that_is_not_an_object(env, payload):
    env.refused("SCHEMA_VIOLATION", "input", payload=payload)


@pytest.mark.parametrize("field", sorted(PAYLOAD))
def test_payload_missing_a_declared_field(env, field):
    env.refused("SCHEMA_VIOLATION", "input", payload={k: v for k, v in PAYLOAD.items() if k != field})


@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), float("-inf"), [{"x": float("nan")}], {1: 2}, (1,), {1}, "\ud800"]
)
def test_payload_that_is_not_valid_json(env, value):
    env.refused("SCHEMA_VIOLATION", "input", payload={**PAYLOAD, "variables": value})


def test_payload_against_the_structure_of_the_action_module(env, monkeypatch):
    env.module(monkeypatch, {"type": "object", "properties": {"template": {"const": "reminder"}}})
    env.refused("SCHEMA_VIOLATION", "input")
    env.gateway.precheck_simulation(**env.args(payload={**PAYLOAD, "template": "reminder"}))
    env.untouched()


@pytest.mark.parametrize("name", ["actor", "run_id", "case_id", "step_item_id", "action_type"])
@pytest.mark.parametrize("value", [None, "", "  ", 7, ["x"], "\ud800"])
def test_input_that_is_not_text(env, name, value):
    chain_case = "_platform" if name == "case_id" else env.case_id
    env.refused("SCHEMA_VIOLATION", "input", chain_case=chain_case, **{name: value})


# --- order of the checks ------------------------------------------------------------------
@pytest.mark.parametrize(
    ("changes", "code", "rule"),
    [
        ({"actor": "stranger", "action_type": "no.such_action"}, "NOT_IN_ROSTER", "identity"),
        ({"action_type": "no.such_action", "step_item_id": "none"}, "UNKNOWN_ACTION", "unknown_action"),
        ({"action_type": "credit.decide", "step_item_id": "none"}, "NOT_IN_ROSTER", "grant"),
        ({"action_type": "quote.issue", "step_item_id": "none"}, "STEP_NOT_CLAIMED", "step_claim"),
        ({"action_type": "quote.issue", "payload": None}, "SCHEMA_VIOLATION", "step_actions"),
    ],
)
def test_the_first_failing_check_decides(env, changes, code, rule):
    env.refused(code, rule, **changes)


# --- where the refusal is recorded, and failures ------------------------------------------
@pytest.mark.parametrize("case_id", ["01JZZZZZZZZZZZZZZZZZZZZZZZ", "../../etc", "a-step"])
def test_unknown_case_is_recorded_on_the_platform_chain(env, case_id):
    case_id = env.step_id if case_id == "a-step" else case_id
    env.refused("STEP_NOT_CLAIMED", "step_claim", case_id=case_id, chain_case="_platform")


def test_each_attempt_is_recorded(env):
    env.refused("NOT_IN_ROSTER", "identity", actor="stranger")
    env.refused("NOT_IN_ROSTER", "identity", actor="stranger")


def test_refusal_stands_when_evidence_cannot_be_written(env, monkeypatch, capsys):
    def broken(*args: Any, **kwargs: Any) -> str:
        raise OSError("disk full")

    monkeypatch.setattr(chain, "append", broken)
    with pytest.raises(ToolError) as caught:
        env.gateway.simulate_action(**env.args(actor="stranger"))
    assert caught.value.code == "NOT_IN_ROSTER"
    assert "guard_denial evidence not written" in capsys.readouterr().err
    env.untouched()


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (ToolError("TRACKER_UNAVAILABLE", "down"), "TRACKER_UNAVAILABLE"),
        (ToolError("TIMEOUT", "slow"), "TIMEOUT"),
        (RuntimeError("boom"), "INTERNAL_ERROR"),
    ],
)
def test_unreadable_tracker_lets_nothing_through(env, failure, code):
    env.tracker.failure = failure
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_simulation(**env.args())
    assert caught.value.code == code
    env.untouched()


def test_refusal_stands_when_the_tracker_is_down(env):
    env.tracker.failure = ToolError("TRACKER_UNAVAILABLE", "down")
    env.refused("NOT_IN_ROSTER", "identity", actor="stranger", chain_case="_platform")


@pytest.mark.parametrize("schema", [{"type": "no-such-type"}, {"$ref": "#/$defs/missing"}])
def test_broken_module_schema_lets_nothing_through(env, monkeypatch, schema):
    env.module(monkeypatch, schema)
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_simulation(**env.args())
    assert caught.value.code == "INTERNAL_ERROR"
    env.untouched()


def test_module_with_a_missing_import_lets_nothing_through(env, monkeypatch):
    def missing(name: str) -> Any:
        raise ModuleNotFoundError("No module named 'nowhere'", name="nowhere")

    monkeypatch.setattr("importlib.import_module", missing)
    with pytest.raises(ToolError) as caught:
        env.gateway.precheck_simulation(**env.args())
    assert caught.value.code == "INTERNAL_ERROR"
