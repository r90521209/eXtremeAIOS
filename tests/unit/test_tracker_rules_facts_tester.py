"""Independent tests for XAIOS-89, derived from the spec's Gherkin (not from the implementation).

Covers rules 1, 7, 12, 13, 14 and W for patch_case_facts, add_comment, set_case_status, plus
merge-patch semantics (D35), closing, case transitions, evidence dedupe, note order, required
text and evidence-write failure. Data lives in ``tmp_path``.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.config import load_for_service
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.tracker.rules import TrackerRules

TENANT = "demo-tw-mfg"
BOSS, SALES = "o2c-orchestrator", "o2c-sales"
NOW = datetime(2026, 1, 1, tzinfo=UTC)
OK_PATCH = {"quote": {"id": "q1"}}


@dataclass
class Env:
    adapter: LocalTrackerAdapter
    rules: TrackerRules
    steps: list[str]
    case_id: str = ""

    def version(self) -> int:
        return self.adapter.get(self.case_id)["version"]

    def patch(self, patch=None, actor=BOSS, version=None):
        return self.rules.patch_case_facts(
            actor, "run-arg", self.case_id, OK_PATCH if patch is None else patch,
            self.version() if version is None else version,
        )

    def status(self, to, actor=BOSS, version=None, note="a note"):
        return self.rules.set_case_status(
            actor, "run-arg", self.case_id, to, self.version() if version is None else version, note
        )

    def comment(self, actor=BOSS, body="hello", item_id=None):
        return self.rules.add_comment(actor, "run-arg", self.case_id if item_id is None else item_id, body)

    def add_step(self, step_id, status="done", **fields):
        return self.adapter.create(
            "step",
            {"case_id": self.case_id, "process_id": "o2c", "step_id": step_id, "role": "sales",
             "status": status, **fields},
            f"direct-{step_id}",
        ).item

    def all_steps(self):
        return [self.add_step(step_id) for step_id in self.steps]

    def snapshot(self):
        items = self.adapter.search()
        return items, {item["id"]: self.adapter.get_comments(item["id"]) for item in items}

    def records(self, case_id=None, kind=None):
        records = chain.read(self.case_id if case_id is None else case_id)
        return [r for r in records if kind is None or r["kind"] == kind]

    def refused(self, call, code, rule, tool, *, chain_case=None):
        chain_case = self.case_id if chain_case is None else chain_case
        before, count = self.snapshot(), len(self.records(chain_case))
        with pytest.raises(ToolError) as caught:
            call()
        assert caught.value.code == code, caught.value
        assert self.snapshot() == before  # tickets, facts, versions and comments unchanged
        new = self.records(chain_case)[count:]
        assert [r["kind"] for r in new] == ["guard_denial"]
        assert new[0]["data"]["tool"] == tool
        assert (new[0]["data"]["rule"], new[0]["data"]["code"]) == (rule, code)
        assert {"actor", "run_id"} <= set(new[0]["data"])
        assert chain.verify(chain_case).ok


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_RUN_ID", "run-ctx")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    config = load_for_service()
    with clock.use_clock(clock.FixedClock(NOW)):
        adapter = LocalTrackerAdapter()
        rules = TrackerRules(adapter, roster=config.roster, processes=config.processes)
        state = Env(adapter, rules, list(config.processes["o2c"]["steps"]))
        state.case_id = adapter.create("case", {"process_id": "o2c", "title": "c"}, "case-1").item["id"]
        yield state
    context._reset_for_tests()


# --- Scenario Outline: violation rejected with evidence -----------------------------------------
@pytest.mark.parametrize("actor", ["stranger", "human:builder"])
def test_row1_not_in_roster_patch(env, actor):
    env.refused(lambda: env.patch(actor=actor), "NOT_IN_ROSTER", "identity", "patch_case_facts")


@pytest.mark.parametrize("actor", ["stranger", "human:builder"])
def test_row1_not_in_roster_comment(env, actor):
    env.refused(lambda: env.comment(actor=actor), "NOT_IN_ROSTER", "identity", "add_comment")


@pytest.mark.parametrize("actor", ["stranger", "human:builder"])
def test_row1_not_in_roster_status(env, actor):
    env.refused(lambda: env.status("on_hold", actor=actor), "NOT_IN_ROSTER", "identity", "set_case_status")


@pytest.mark.parametrize("to", ["open", "no_such_status", "reopened"])
def test_row7_status_outside_contract_transitions(env, to):
    env.refused(lambda: env.status(to), "INVALID_TRANSITION", "transition", "set_case_status")


def test_row12_stale_patch(env):
    env.patch({"quote": {"id": "first"}})
    stale = env.version() - 1
    env.refused(lambda: env.patch(version=stale), "CONFLICT", "optimistic_lock", "patch_case_facts")


def test_row12_stale_status(env):
    env.patch()
    stale = env.version() - 1
    env.refused(lambda: env.status("on_hold", version=stale), "CONFLICT", "optimistic_lock", "set_case_status")


@pytest.mark.parametrize(
    "patch",
    [
        {"quote": {"amount_twd": "not a number"}},
        {"unknown_group": {"x": 1}},
        {"inquiry": {"requested_date": "2026-13-45"}},
    ],
)
def test_row13_facts_not_matching_schema(env, patch):
    env.refused(lambda: env.patch(patch), "SCHEMA_VIOLATION", "facts_schema", "patch_case_facts")


@pytest.mark.parametrize(
    "what", ["missing_step", "not_done", "cancelled_not_skipped", "pending_approval", "open_exception"]
)
def test_row14_open_items_block_closing(env, what):
    steps = env.all_steps()
    first = steps[0]
    version = env.adapter.get(first["id"])["version"]
    if what == "missing_step":
        env.adapter.update(first["id"], {"step_id": "ghost"}, version)
    elif what == "not_done":
        env.adapter.transition(first["id"], "in_progress", version)
    elif what == "cancelled_not_skipped":
        env.adapter.transition(first["id"], "cancelled", version, {"outcome": "rejected"})
    elif what == "pending_approval":
        env.adapter.create("approval", {"case_id": env.case_id, "process_id": "o2c"}, "ap")
    else:
        env.adapter.create("exception", {"case_id": env.case_id, "process_id": "o2c"}, "ex")
    env.refused(lambda: env.status("closed"), "OPEN_ITEMS_REMAIN", "close", "set_case_status")
    assert env.adapter.get(env.case_id)["status"] == "open"


@pytest.mark.parametrize("actor", ["p2p-orchestrator", "p2p-sourcing", "assurance-verifier"])
def test_rowW_foreign_writer_patch(env, actor):
    env.refused(lambda: env.patch(actor=actor), "FORBIDDEN_TYPE", "writer", "patch_case_facts")


@pytest.mark.parametrize("actor", ["p2p-orchestrator", "p2p-sourcing", "assurance-verifier"])
def test_rowW_foreign_writer_comment(env, actor):
    env.refused(lambda: env.comment(actor=actor), "FORBIDDEN_TYPE", "writer", "add_comment")


@pytest.mark.parametrize("actor", [SALES, "p2p-orchestrator", "assurance-verifier"])
def test_rowW_non_orchestrator_status(env, actor):
    env.refused(lambda: env.status("on_hold", actor=actor), "FORBIDDEN_TYPE", "writer", "set_case_status")


# --- C4: input errors, case unidentified -> _platform --------------------------------------------
@pytest.mark.parametrize("case_id", ["missing", "", None, 5])
def test_unidentified_case_goes_to_platform_chain(env, case_id):
    env.refused(
        lambda: env.rules.patch_case_facts(BOSS, "r", case_id, {}, 1),
        "SCHEMA_VIOLATION", "input", "patch_case_facts", chain_case="_platform",
    )
    env.refused(
        lambda: env.rules.set_case_status(BOSS, "r", case_id, "on_hold", 1, "n"),
        "SCHEMA_VIOLATION", "input", "set_case_status", chain_case="_platform",
    )


def test_case_id_pointing_at_a_non_case(env):
    step = env.add_step("inquiry")
    with pytest.raises(ToolError) as caught:
        env.rules.patch_case_facts(BOSS, "r", step["id"], {}, 1)
    assert caught.value.code == "SCHEMA_VIOLATION"
    with pytest.raises(ToolError) as caught:
        env.rules.set_case_status(BOSS, "r", step["id"], "on_hold", 1, "n")
    assert caught.value.code == "SCHEMA_VIOLATION"


@pytest.mark.parametrize("patch", [[], "x", 3, None])
def test_non_object_patch_is_a_schema_violation(env, patch):
    env.refused(
        lambda: env.rules.patch_case_facts(BOSS, "r", env.case_id, patch, env.version()),
        "SCHEMA_VIOLATION", "input", "patch_case_facts",
    )


@pytest.mark.parametrize("version", ["1", None, 1.5, True])
def test_non_integer_expected_version(env, version):
    env.refused(
        lambda: env.rules.patch_case_facts(BOSS, "r", env.case_id, OK_PATCH, version),
        "SCHEMA_VIOLATION", "input", "patch_case_facts",
    )


# --- Scenario: fact merge --------------------------------------------------------------------
def test_merge_patch_keeps_unmentioned_and_replaces_arrays(env):
    env.patch({"inquiry": {"channel": "mail", "items": [{"product_id": "a", "qty": 1}, {"product_id": "b", "qty": 2}]}})
    case = env.patch({"inquiry": {"items": [{"product_id": "c", "qty": 3}]}, "quote": {"id": "q1"}})["case"]
    assert case["facts"] == {
        "inquiry": {"channel": "mail", "items": [{"product_id": "c", "qty": 3}]},
        "quote": {"id": "q1"},
    }
    assert case["version"] == env.version()
    env.patch({"quote": {"amount_twd": 5}})  # returned version directly usable
    assert env.adapter.get(env.case_id)["facts"]["quote"] == {"id": "q1", "amount_twd": 5}


def test_nullable_field_given_null_is_stored_as_null(env):
    env.patch({"inquiry": {"requested_date": "2026-03-01"}})
    facts = env.patch({"inquiry": {"requested_date": None}})["case"]["facts"]
    assert "requested_date" in facts["inquiry"]
    assert facts["inquiry"]["requested_date"] is None


def test_non_nullable_field_given_null_is_deleted(env):
    env.patch({"inquiry": {"channel": "mail"}, "quote": {"id": "q1"}})
    facts = env.patch({"inquiry": {"channel": None}})["case"]["facts"]
    assert "channel" not in facts["inquiry"]
    assert facts["quote"] == {"id": "q1"}
    assert "channel" not in env.adapter.get(env.case_id)["facts"]["inquiry"]


def test_invalid_date_format_leaves_facts_and_version(env):
    env.patch({"inquiry": {"requested_date": "2026-03-01"}})
    version, facts = env.version(), env.adapter.get(env.case_id)["facts"]
    env.refused(
        lambda: env.patch({"inquiry": {"requested_date": "2026-02-30"}}),
        "SCHEMA_VIOLATION", "facts_schema", "patch_case_facts",
    )
    assert (env.version(), env.adapter.get(env.case_id)["facts"]) == (version, facts)


# --- Scenario: same-process writers ------------------------------------------------------------
@pytest.mark.parametrize("actor", [BOSS, SALES])
def test_same_process_agents_patch_and_comment(env, actor):
    env.patch({"quote": {"id": f"by-{actor}"}}, actor=actor)
    result = env.comment(actor=actor, body="hi")
    [comment] = env.adapter.get_comments(env.case_id)
    assert (comment["id"], comment["author"], comment["body"]) == (result["comment_id"], actor, "hi")


# --- Scenario: closing ---------------------------------------------------------------------------
def test_close_succeeds(env):
    steps = env.all_steps()
    env.adapter.transition(steps[0]["id"], "cancelled", env.adapter.get(steps[0]["id"])["version"],
                           {"outcome": "skipped"})
    env.adapter.create("approval", {"case_id": env.case_id, "process_id": "o2c", "status": "approved"}, "ap")
    env.adapter.create("exception", {"case_id": env.case_id, "process_id": "o2c", "status": "resolved"}, "ex")
    assert env.status("closed")["case"]["status"] == "closed"
    assert env.adapter.get(env.case_id)["status"] == "closed"


# --- Scenario Outline: other / disallowed transitions ----------------------------------------------
@pytest.mark.parametrize(
    ("start", "to"), [("open", "on_hold"), ("on_hold", "open"), ("open", "cancelled"), ("on_hold", "cancelled")]
)
def test_allowed_transitions_with_open_items(env, start, to):
    env.add_step("inquiry", "in_progress")
    if start != "open":
        env.adapter.transition(env.case_id, start, env.version())
    assert env.status(to)["case"]["status"] == to


@pytest.mark.parametrize(("start", "to"), [("on_hold", "closed"), ("closed", "open"), ("cancelled", "open")])
def test_disallowed_transitions(env, start, to):
    env.all_steps()  # even with nothing open, on_hold -> closed is not in the table
    env.adapter.transition(env.case_id, start, env.version())
    env.refused(lambda: env.status(to), "INVALID_TRANSITION", "transition", "set_case_status")


# --- Scenario: one evidence record per write ------------------------------------------------------
def test_two_of_each_write_have_their_own_work_item_change(env):
    step = env.add_step("inquiry", "in_progress")
    env.patch({"quote": {"id": "a"}})
    env.patch({"quote": {"id": "b"}})
    env.status("on_hold")
    env.status("open")
    first = env.comment(body="one")["comment_id"]
    second = env.comment(body="two", item_id=step["id"])["comment_id"]
    changes = env.records(kind="work_item_change")
    assert [r["data"]["operation"] for r in changes] == (
        ["patch_case_facts"] * 2 + ["set_case_status"] * 2 + ["add_comment"] * 2
    )
    assert [r["data"]["to_status"] for r in changes[2:4]] == ["on_hold", "open"]
    assert [r["data"]["comment_id"] for r in changes[4:]] == [first, second]
    assert changes[5]["step_id"] == "inquiry"
    assert all("outcome" in r["data"] for r in changes)
    assert chain.verify(env.case_id).ok


def test_two_comments_on_the_same_item_are_both_recorded(env):
    env.comment(body="one")
    env.comment(body="two")
    assert len(env.records(kind="work_item_change")) == 2


# --- Scenario: note and returned version ------------------------------------------------------------
def test_status_writes_item_then_evidence_then_note_and_returns_reread_version(env, monkeypatch):
    order: list[str] = []
    real_append, real_comment, real_transition = chain._append_missing, env.adapter.comment, env.adapter.transition
    monkeypatch.setattr(env.adapter, "transition", lambda *a, **k: (order.append("write"), real_transition(*a, **k))[1])
    monkeypatch.setattr(chain, "_append_missing", lambda *a, **k: (order.append("evidence"), real_append(*a, **k))[1])
    monkeypatch.setattr(env.adapter, "comment", lambda *a, **k: (order.append("note"), real_comment(*a, **k))[1])
    start = env.version()
    case = env.status("on_hold", note="why")["case"]
    assert order == ["write", "evidence", "note"]
    assert case["version"] == env.version() == start + 2  # the note bumps the version
    assert [c["body"] for c in env.adapter.get_comments(env.case_id)] == ["why"]


# --- Scenario Outline: required text ----------------------------------------------------------------
@pytest.mark.parametrize("note", [None, "", "   "])
def test_note_required(env, note):
    env.refused(lambda: env.status("on_hold", note=note), "SCHEMA_VIOLATION", "input", "set_case_status")


@pytest.mark.parametrize("body", [None, "", "   "])
def test_body_md_required(env, body):
    env.refused(lambda: env.comment(body=body), "SCHEMA_VIOLATION", "input", "add_comment")


# --- Scenario Outline: evidence write failure -------------------------------------------------------
@pytest.mark.parametrize("tool", ["patch_case_facts", "add_comment", "set_case_status"])
def test_evidence_write_failure(env, monkeypatch, tool):
    def fail(*args, **kwargs):
        raise OSError("disk full")

    start = env.version()
    monkeypatch.setattr(chain, "_append_missing", fail)
    call = {
        "patch_case_facts": lambda: env.patch(),
        "add_comment": lambda: env.comment(body="kept"),
        "set_case_status": lambda: env.status("on_hold", note="no note please"),
    }[tool]
    with pytest.raises(ToolError) as caught:
        call()
    assert caught.value.code == "INTERNAL_ERROR"  # an error, never a success
    case = env.adapter.get(env.case_id)
    comments = [c["body"] for c in env.adapter.get_comments(env.case_id)]
    if tool == "patch_case_facts":
        assert (case["facts"], case["version"]) == (OK_PATCH, start + 1)  # not rolled back
        assert comments == []
    elif tool == "add_comment":
        assert comments == ["kept"]
    else:
        assert case["status"] == "on_hold"  # not rolled back
        assert comments == []  # no note


@pytest.mark.parametrize("tool", ["patch_case_facts", "add_comment", "set_case_status"])
def test_denial_stands_when_denial_evidence_cannot_be_written(env, monkeypatch, tool):
    def fail(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(chain, "append", fail)
    before = env.snapshot()
    call = {
        "patch_case_facts": lambda: env.patch(actor="stranger"),
        "add_comment": lambda: env.comment(actor="stranger"),
        "set_case_status": lambda: env.status("on_hold", actor="stranger"),
    }[tool]
    with pytest.raises(ToolError) as caught:
        call()
    assert caught.value.code == "NOT_IN_ROSTER"
    assert env.snapshot() == before


# --- C5: no tenant parameter ---------------------------------------------------------------------------
@pytest.mark.parametrize("tool", ["patch_case_facts", "add_comment", "set_case_status"])
def test_no_tenant_parameter(env, tool):
    import inspect

    assert "tenant" not in "".join(inspect.signature(getattr(env.rules, tool)).parameters)
