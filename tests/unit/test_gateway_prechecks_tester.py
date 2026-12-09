"""Independent verification of XAIOS-60: hostile ``simulate_action`` calls.

Unlike the developer's tests, the steps here are created and leased by the real tracker rules
layer, and every refusal is checked against a snapshot of the whole data directory: the only
file content that may change is one ``guard_denial`` on the expected chain.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.gateway import engine
from aios.tracker.rules import TrackerRules

TENANT = "demo-tw-mfg"
SALES = "o2c-sales"
ORCHESTRATOR = "o2c-orchestrator"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
PAYLOAD = {"to_customer_id": "C-1", "template": "free_text", "variables": {}, "related_document_id": "D-1"}


class ReadOnlyTracker:
    """``get_item`` over the real local adapter; no other method exists."""

    def __init__(self, adapter: LocalTrackerAdapter) -> None:
        self._adapter = adapter

    def get_item(self, item_id: str) -> dict[str, Any]:
        return {"item": self._adapter.get(item_id), "comments": []}


class NoErp:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the ERP adapter was used: {name}")


class World:
    def __init__(self, root: Path, ticking: clock.FixedClock) -> None:
        self.root = root
        self.clock = ticking
        self.adapter = LocalTrackerAdapter()
        self.gateway = engine.start(erp=NoErp(), tracker=ReadOnlyTracker(self.adapter))
        self.rules = TrackerRules(self.adapter, roster=self.gateway.roster, processes=self.gateway.config.processes)
        self.case_id = self.case("case-1")
        self.step_id = self.step(self.case_id)
        self.rules.claim_item(SALES, "run-claim", self.step_id, 20)

    def case(self, key: str) -> str:
        return self.adapter.create("case", {"process_id": "o2c", "title": key}, key).item["id"]

    def step(self, case_id: str, step_id: str = "inquiry") -> str:
        fields = {"step_id": step_id}
        return self.rules.create_item(ORCHESTRATOR, "run-o", "step", case_id, fields, step_id)["item"]["id"]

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

    def snapshot(self) -> dict[str, bytes]:
        return {
            p.relative_to(self.root).as_posix(): p.read_bytes()
            for p in self.root.rglob("*")
            if p.is_file() and p.suffix != ".lock"
        }

    def refused(self, code: str, rule: str, *, chain_case: str | None = None, **changes: Any) -> dict[str, Any]:
        chain_case = self.case_id if chain_case is None else chain_case
        before_files = self.snapshot()
        before = len(chain.read(chain_case))
        with pytest.raises(ToolError) as caught:
            self.gateway.simulate_action(**self.args(**changes))
        assert (caught.value.code, getattr(caught.value, "rule", None)) == (code, rule), caught.value
        new = chain.read(chain_case)[before:]
        assert [r["kind"] for r in new] == ["guard_denial"]
        data = new[0]["data"]
        assert set(data) == {"tool", "rule", "code", "actor", "run_id"}
        assert (data["tool"], data["rule"], data["code"]) == ("simulate_action", rule, code)
        assert chain.verify(chain_case).ok
        after = self.snapshot()
        written = {name for name in before_files.keys() | after.keys() if before_files.get(name) != after.get(name)}
        assert written == {f"{TENANT}/evidence/{chain_case}.jsonl"}
        return new[0]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    ticking = clock.FixedClock(NOW)
    with clock.use_clock(ticking):
        yield World(tmp_path / "data", ticking)
    context._reset_for_tests()


def test_a_lease_taken_with_claim_item_passes_and_writes_nothing(world):
    before = world.snapshot()
    assert world.gateway.precheck_simulation(**world.args())["id"] == world.step_id
    assert world.snapshot() == before


@pytest.mark.parametrize(
    "actor",
    [
        "O2C-SALES",
        "o2c-sales ",
        " o2c-sales",
        "o2c-sales\n",
        "o2c-sales\x00",
        "o2c-sales\u200b",
        "o2c\u2011sales",  # non-breaking hyphen
        "o2\u0441-sales",  # Cyrillic es
        "\uff4f2c-sales",  # fullwidth o
        "agent:o2c-sales",
        "x" * 100_000,
        "o2c-sales/../o2c-sales",
    ],
    ids=lambda v: ascii(v[:30]),
)
def test_actor_look_alikes_are_not_the_actor(world, actor):
    record = world.refused("NOT_IN_ROSTER", "identity", actor=actor)
    assert len(record["data"]["actor"]) <= 200


@pytest.mark.parametrize(
    "action_type",
    ["Message.send", "message.send ", "message_send", "message\uff0esend", "mess\u0430ge.send", "../message.send"],
)
def test_action_look_alikes_are_unknown(world, action_type):
    world.refused("UNKNOWN_ACTION", "unknown_action", action_type=action_type)


@pytest.mark.parametrize("name", ["actor", "run_id", "case_id", "step_item_id", "action_type"])
@pytest.mark.parametrize("value", [True, 0, 1.5, b"o2c-sales", {"id": "o2c-sales"}, ("o2c-sales",)])
def test_odd_types_are_refused_as_input(world, name, value):
    chain_case = "_platform" if name == "case_id" else None
    world.refused("SCHEMA_VIOLATION", "input", chain_case=chain_case, **{name: value})


@pytest.mark.parametrize(
    "mutate",
    [
        str.lower,
        lambda v: v + " ",
        lambda v: v + "\x00",
        lambda v: v + "/..",
        lambda v: "%",
        lambda v: "' OR '1'='1",
        lambda v: v[:-1] + "_",
    ],
)
def test_step_item_id_is_matched_exactly(world, mutate):
    world.refused("STEP_NOT_CLAIMED", "step_claim", step_item_id=mutate(world.step_id))


@pytest.mark.parametrize(
    "case_id",
    [
        "..",
        "../escape",
        "..\\..\\escape",
        "/etc/passwd",
        "C:\\Windows\\x",
        "\\\\server\\share",
        "CON",
        "a:stream",
        "_platform",
        "x" * 100_000,
        "\x00",
    ],
    ids=lambda v: ascii(v[:30]),
)
def test_path_like_case_ids_never_choose_the_evidence_file(world, case_id):
    # refused() asserts that evidence/_platform.jsonl is the only file that changed.
    world.refused("STEP_NOT_CLAIMED", "step_claim", chain_case="_platform", case_id=case_id)


@pytest.mark.parametrize("mutate", [str.lower, lambda v: v + " ", lambda v: "../" + v, lambda v: v + "/../" + v])
def test_variants_of_a_real_case_id_are_another_case(world, mutate):
    world.refused("STEP_NOT_CLAIMED", "step_claim", chain_case="_platform", case_id=mutate(world.case_id))


def test_a_claimed_step_cannot_be_used_for_another_case(world):
    other = world.case("case-2")
    record = world.refused("STEP_NOT_CLAIMED", "step_claim", chain_case=other, case_id=other)
    assert record["step_id"] is None
    assert chain.read("_platform") == []


def test_an_unclaimed_step_is_refused(world):
    case_id = world.case("case-3")
    step = world.step(case_id)
    world.refused("STEP_NOT_CLAIMED", "step_claim", chain_case=case_id, case_id=case_id, step_item_id=step)


def test_expiry_boundary_of_a_real_lease(world):
    world.clock.advance(timedelta(minutes=20))
    world.gateway.precheck_simulation(**world.args())
    world.clock.advance(timedelta(microseconds=1))
    world.refused("STEP_NOT_CLAIMED", "step_claim")


@pytest.mark.parametrize(("offset_hours", "valid"), [(8, True), (-8, True), (8, False), (-8, False)])
def test_expiry_is_compared_as_an_instant_not_as_text(world, offset_hours, valid):
    instant = NOW + timedelta(minutes=1 if valid else -1)
    expires_at = instant.astimezone(timezone(timedelta(hours=offset_hours))).isoformat()
    item = world.adapter.get(world.step_id)
    lease = {**item["lease"], "expires_at": expires_at}
    world.adapter.update(world.step_id, {"lease": lease}, item["version"])
    if valid:
        world.gateway.precheck_simulation(**world.args())
    else:
        world.refused("STEP_NOT_CLAIMED", "step_claim")


@pytest.mark.parametrize("holder", [None, "O2C-SALES", "o2c-sales ", [SALES], {SALES: 1}])
def test_the_lease_holder_is_matched_exactly(world, holder):
    item = world.adapter.get(world.step_id)
    lease = {**item["lease"], "holder": holder}
    world.adapter.update(world.step_id, {"lease": lease}, item["version"])
    world.refused("STEP_NOT_CLAIMED", "step_claim")


def _nested(depth: int) -> list[Any]:
    value: list[Any] = []
    for _ in range(depth):
        value = [value]
    return value


def _cycle() -> list[Any]:
    value: list[Any] = []
    value.append(value)
    return value


@pytest.mark.parametrize(
    "value",
    [_nested(100_000), _cycle(), 10**5000, b"bytes", {"\ud800": 1}, object()],
    ids=["deep", "cycle", "huge-int", "bytes", "surrogate-key", "object"],
)
def test_hostile_payload_values(world, value):
    world.refused("SCHEMA_VIOLATION", "input", payload={**PAYLOAD, "variables": value})


@pytest.mark.parametrize("field", ["template ", "Template", "t\u0435mplate", "template\u200b"])
def test_a_look_alike_key_does_not_satisfy_a_required_field(world, field):
    payload = {k: v for k, v in PAYLOAD.items() if k != "template"}
    world.refused("SCHEMA_VIOLATION", "input", payload={**payload, field: "free_text"})


def test_refusal_stands_on_a_damaged_chain_and_the_chain_is_not_repaired(world):
    path = world.root / TENANT / "evidence" / f"{world.case_id}.jsonl"
    with open(path, "ab") as handle:
        handle.write(b"{truncated")
    before = world.snapshot()
    with pytest.raises(ToolError) as caught:
        world.gateway.simulate_action(**world.args(actor="o2c-credit"))
    assert caught.value.code == "NOT_IN_ROSTER"
    assert world.snapshot() == before
