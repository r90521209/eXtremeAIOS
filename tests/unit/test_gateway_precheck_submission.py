"""``Gateway.precheck_submission`` (XAIOS-61, gateway.md section 3, rules 0 to 8 in order).

Records are written straight into the store (no simulation), so the checks are exercised on their
own; the configuration is the repository's, tracker, evidence and store live in ``tmp_path``.
"""

from __future__ import annotations

import json
import sqlite3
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
OTHER = "o2c-sales-other"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
ACTION = "quote.issue"
RATIONALE = "customer asked for it"


class Tracker:
    def __init__(self, adapter: LocalTrackerAdapter) -> None:
        self.adapter = adapter
        self.failure: Exception | None = None

    def get_item(self, item_id: str) -> dict[str, Any]:
        if self.failure is not None:
            raise self.failure
        return {"item": self.adapter.get(item_id), "comments": []}


class Erp:
    def preview(self, *args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the ERP adapter must not be used")


class Env:
    def __init__(self, data_dir: Path, ticking: clock.FixedClock) -> None:
        self.data_dir = data_dir
        self.clock = ticking
        self.adapter = LocalTrackerAdapter()
        self.tracker = Tracker(self.adapter)
        self.gateway = engine.start(erp=Erp(), tracker=self.tracker)
        self.case_id = self.case("case-1")
        self.step_id = self.step()
        self.count = 0

    def case(self, key: str) -> str:
        return self.adapter.create("case", {"process_id": "o2c", "title": key}, key).item["id"]

    def step(self, key: str = "s", **changes: Any) -> str:
        lease = {"holder": SALES, "run_id": "run-claim", "expires_at": (NOW + timedelta(minutes=90)).isoformat()}
        fields = {"case_id": self.case_id, "process_id": "o2c", "step_id": "quote", "role": "sales",
                  "status": "in_progress", "lease": lease, **changes}
        return self.adapter.create("step", fields, key).item["id"]

    def record(self, *, evidence: bool = True, **changes: Any) -> dict[str, Any]:
        """Write a request straight into the store (``simulated`` or ``rejected`` are the legal starts)."""
        self.count += 1
        record = {
            "action_id": f"A-{self.count}", "tenant_id": TENANT, "case_id": self.case_id,
            "step_item_id": self.step_id, "action_type": ACTION, "actor": SALES, "run_id": "run-sim",
            "state": "simulated", "payload": {"k": 1}, "payload_hash": "h" * 64, "policy_version": "v1",
            "created_at": NOW.isoformat(), **changes,
        }
        stored = self.gateway.store.create(record)
        if evidence and stored["state"] == "simulated":
            self.evidence(stored)
        return stored

    def evidence(self, record: dict[str, Any], *, policy: bool = True, simulation: bool = True) -> None:
        """Write the evidence ``simulate_action`` leaves for a request (XAIOS-109: submit needs it)."""
        for kind, wanted, data in (
            ("policy_evaluation", policy, {"action_type": record["action_type"], "run_id": record["run_id"]}),
            ("simulation", simulation, {"action_type": record["action_type"], "payload_hash": record["payload_hash"],
                                        "state": "simulated", "run_id": record["run_id"]}),
        ):
            if wanted:
                chain.append(record["case_id"], kind, {"type": "agent", "id": record["actor"]}, f"{kind} fixture",
                             data=data, action_id=record["action_id"])

    def move(self, record: dict[str, Any], state: str) -> None:
        """Put a record into any state directly in the database (test setup only)."""
        db = sqlite3.connect(self.data_dir / "gateway" / "actions.sqlite")
        try:
            row = db.execute("SELECT record FROM action_requests WHERE action_id=?", (record["action_id"],))
            body = json.loads(row.fetchone()[0])
            body["state"] = state
            db.execute("UPDATE action_requests SET state=?, record=? WHERE action_id=?",
                       (state, json.dumps(body), record["action_id"]))
            db.commit()
        finally:
            db.close()

    def args(self, record: dict[str, Any] | None = None, **changes: Any) -> dict[str, Any]:
        return {"actor": SALES, "run_id": "run-arg", "action_id": (record or {}).get("action_id", "A-1"),
                "rationale": RATIONALE, **changes}

    def snapshot(self) -> Any:
        db = sqlite3.connect(self.data_dir / "gateway" / "actions.sqlite")
        try:
            return (db.execute("SELECT * FROM action_requests ORDER BY rowid").fetchall(),
                    db.execute("SELECT * FROM state_history ORDER BY seq").fetchall(),
                    chain.read(self.case_id), chain.read("_platform"))
        finally:
            db.close()

    def refused(self, code: str, rule: str | None, record: dict[str, Any] | None = None, *,
                chain_case: str | None = None, **changes: Any) -> list[dict[str, Any]]:
        """Refused with ``code``; the only new evidence is one guard_denial of ``rule`` (none if None)."""
        chain_case = chain_case or self.case_id
        before_chain, before = len(chain.read(chain_case)), self.snapshot()
        with pytest.raises(ToolError) as caught:
            self.gateway.precheck_submission(**self.args(record, **changes))
        assert caught.value.code == code, caught.value
        new = chain.read(chain_case)[before_chain:]
        if rule is None:
            assert self.snapshot() == before
            return new
        assert [r["kind"] for r in new] == ["guard_denial"]
        data = new[0]["data"]
        assert (data["tool"], data["rule"], data["code"]) == ("submit_action", rule, code)
        for key, default in (("actor", SALES), ("run_id", "run-arg")):
            sent = changes.get(key, default)
            assert data[key] == (sent if isinstance(sent, str) and sent.isascii() else data[key])
            assert isinstance(data[key], str)
        assert chain.verify(chain_case).ok
        assert self.snapshot()[:2] == before[:2]  # records and history unchanged
        return new

    def passes(self, record: dict[str, Any], **changes: Any) -> None:
        """The legal call: returns the stored record and writes nothing."""
        before = self.snapshot()
        result = self.gateway.precheck_submission(**self.args(record, **changes))
        assert result == self.gateway.store.get(record["action_id"])
        assert self.snapshot() == before

    def downgrade(self, content: str) -> None:
        (self.data_dir / "gateway" / "autonomy_state.json").write_text(content, encoding="utf-8")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    with clock.use_clock(clock.FixedClock(NOW)) as ticking:
        yield Env(tmp_path / TENANT, ticking)
    context._reset_for_tests()


# --- rule 2 --------------------------------------------------------------------------------
def test_an_unknown_action_is_not_simulated_and_the_denial_is_on_the_platform_chain(env):
    env.record()
    env.refused("NOT_SIMULATED", "exists", action_id="A-NOPE", chain_case="_platform")


# --- rules 3 and 4 -------------------------------------------------------------------------
def test_another_actors_action_is_an_actor_mismatch(env):
    env.refused("ACTOR_MISMATCH", "actor", env.record(), actor=OTHER)
