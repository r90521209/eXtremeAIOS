"""Independent adversarial tests of the gateway-only tracker internals (XAIOS-115, T06-4a).

Focus: an agent can never create or move an approval, and the three internals stay out of every
tool surface; races, input holes, evidence content and completeness rule R5.
"""

from __future__ import annotations

import ast
import inspect
import threading

import pytest
import yaml
from aios.common.errors import ToolError
from aios.evidence import chain, completeness
from aios.servers import evidence as evidence_server
from aios.tracker.rules import TrackerRules
from test_tracker_rules import BOSS, REPO, SALES, env  # noqa: F401 - fixture

INTERNALS = ("create_approval", "link_action", "await_approval")
CONTRACT = yaml.safe_load((REPO / "contracts" / "tracker.tools.yaml").read_text(encoding="utf-8"))
LEASE = {"holder": SALES, "run_id": "r", "expires_at": "2099-01-01T00:00:00+00:00"}


def approve(env, step_id, action_id="A1", **overrides):  # noqa: F811
    args = {
        "action_id": action_id, "case_id": env.case_id, "step_item_id": step_id, "approver_role": "sales_manager",
        "payload_hash": "h1", "title": "t", "summary_md": "s", "run_id": "run-gw", **overrides,
    }
    return env.rules.create_approval(**args)


def live_step(env, **fields):  # noqa: F811
    return env.step(status="in_progress", lease=LEASE, **fields)


def ops(env, operation):  # noqa: F811
    return [r for r in env.records(kind="work_item_change") if r["data"]["operation"] == operation]


# --- 1. agents cannot ---------------------------------------------------------------------------
def test_public_surface_of_rules_is_contract_tools_plus_the_three_internals():
    public = {n for n, _ in inspect.getmembers(TrackerRules, inspect.isfunction) if not n.startswith("_")}
    # XAIOS-56 added the three read tools: the surface is now every contract tool plus the internals.
    tools = set(CONTRACT["tools"])
    assert public == tools | set(INTERNALS)


def test_internals_take_no_actor_so_they_can_never_be_an_agent_tool():
    for name in INTERNALS:
        assert "actor" not in inspect.signature(getattr(TrackerRules, name)).parameters, name
    for name in set(CONTRACT["tools"]) - {"get_case", "get_item", "search_items"}:
        assert "actor" in inspect.signature(getattr(TrackerRules, name)).parameters, name


def test_no_service_module_contract_or_mcp_config_mentions_the_internals():
    mentions = []
    for path in (REPO / "services" / "aios").rglob("*.py"):
        if path.name in ("rules.py", "prechecks.py"):
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            name = node.attr if isinstance(node, ast.Attribute) else getattr(node, "id", None)
            if name is None and isinstance(node, ast.Constant):
                name = node.value
            if isinstance(name, str) and any(n in name for n in INTERNALS):
                mentions.append((path.name, name))
    assert mentions == []
    for rel in ("contracts/tracker.tools.yaml", ".mcp.json"):
        raw = (REPO / rel).read_text(encoding="utf-8")
        assert not any(n in raw for n in INTERNALS), rel


def test_evidence_server_built_with_the_rules_exposes_no_internal(env):  # noqa: F811
    manager = evidence_server.create_server(tracker=env.rules)._tool_manager
    for name in INTERNALS:
        assert manager.get_tool(name) is None
    assert not {t.name for t in manager.list_tools()} & set(INTERNALS)


@pytest.mark.parametrize("spoof", ["approval", "Approval", " approval", "approval ", "APPROVAL", "approvals", ""])
def test_create_item_cannot_forge_an_approval_by_type_spelling(env, spoof):  # noqa: F811
    before = env.snapshot()
    for actor in (BOSS, SALES):
        with pytest.raises(ToolError):
            env.create(actor=actor, type=spoof, fields={"action_id": "A1", "approver_role": "x", "payload_hash": "h"})
    assert env.snapshot() == before
    assert env.adapter.search(type="approval") == []


@pytest.mark.parametrize(
    "extra",
    [{"action_ids": ["FORGED"]}, {"status": "awaiting_approval"}, {"type": "approval"}, {"lease": None}, {"version": 9}],
)
def test_create_item_cannot_write_action_ids_or_status_on_a_step(env, extra):  # noqa: F811
    before = env.snapshot()
    with pytest.raises(ToolError):
        env.create(fields={"step_id": "inquiry", **extra})
    assert env.snapshot() == before


def test_agent_cannot_reach_approvals_through_any_other_write_tool(env):  # noqa: F811
    approval = approve(env, live_step(env))["item"]
    before = env.snapshot()
    calls = [
        lambda a: env.rules.claim_item(a, "run-arg", approval["id"], 20),
        lambda a: env.rules.transition_item(a, "run-arg", approval["id"], "approved", approval["version"], note="n"),
        lambda a: env.rules.transition_item(a, "run-arg", approval["id"], "pending", approval["version"], note="n"),
    ]
    for actor in (BOSS, SALES):
        for call in calls:
            with pytest.raises(ToolError) as caught:
                call(actor)
            assert caught.value.code == "FORBIDDEN_TYPE"
    assert env.adapter.get(approval["id"]) == approval
    assert env.adapter.get(approval["id"])["status"] == "pending"
    assert before is not None


def test_lease_holder_cannot_move_own_step_to_awaiting_approval_with_nothing_linked(env):  # noqa: F811
    """D42 (XAIOS-121) flips the former finding: the lease holder used to be able to park its own step with no
    linked action and no pending approval; now only the gateway's await_approval can."""
    step_id = live_step(env)
    version = env.adapter.get(step_id)["version"]
    env.refused(
        lambda: env.rules.transition_item(SALES, "run-ctx", step_id, "awaiting_approval", version, note="n"),
        "FORBIDDEN_TYPE", "actor",
    )
    step = env.adapter.get(step_id)
    assert (step["status"], step["lease"]) == ("in_progress", LEASE)
    assert env.adapter.search(type="approval") == []


# --- 2. idempotency and races -----------------------------------------------------------------
def _threads(n, target):
    results, barrier = [], threading.Barrier(n)

    def run(i):
        barrier.wait()
        try:
            results.append(("ok", target(i)))
        except ToolError as exc:
            results.append(("err", exc.code))

    pool = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in pool:
        t.start()
    for t in pool:
        t.join()
    return results


def test_concurrent_create_approval_same_action_yields_one_approval_and_one_evidence(env):  # noqa: F811
    step_id = live_step(env)
    results = _threads(6, lambda i: approve(env, step_id)["item"]["id"])
    assert {r[0] for r in results} == {"ok"}, results
    assert len({r[1] for r in results}) == 1
    assert len(env.adapter.search(type="approval")) == 1
    assert len(ops(env, "create_approval")) == 1
    assert chain.verify(env.case_id).ok


def test_concurrent_link_action_loses_nothing_even_beyond_the_retry_bound(env):  # noqa: F811
    step_id = live_step(env)
    results = _threads(10, lambda i: env.rules.link_action(step_id, f"A{i}", "run-gw"))
    assert {r[1] for r in results if r[0] == "err"} <= {"CONFLICT"}, results
    linked = env.adapter.get(step_id)["action_ids"]
    assert len(linked) == len(set(linked))
    assert len(linked) == sum(1 for r in results if r[0] == "ok")  # a CONFLICT means nothing was written
    assert len(ops(env, "link_action")) == len(linked)


def test_link_action_two_writers_both_survive(env):  # noqa: F811
    step_id = live_step(env)
    results = _threads(2, lambda i: env.rules.link_action(step_id, f"A{i}", "run-gw"))
    assert {r[0] for r in results} == {"ok"}
    assert sorted(env.adapter.get(step_id)["action_ids"]) == ["A0", "A1"]


def test_link_action_order_is_append(env):  # noqa: F811
    step_id = live_step(env)
    for action in ("B", "A", "C", "A"):
        env.rules.link_action(step_id, action, "run-gw")
    assert env.adapter.get(step_id)["action_ids"] == ["B", "A", "C"]


def test_await_approval_twice_is_stable(env):  # noqa: F811
    step_id = live_step(env)
    approve(env, step_id)
    env.rules.link_action(step_id, "A1", "run-gw")
    first = env.rules.await_approval(step_id, "A1", "run-gw")["item"]
    second = env.rules.await_approval(step_id, "A1", "run-gw")["item"]
    assert (second["version"], second["status"], second["lease"]) == (first["version"], "awaiting_approval", None)
    assert len(ops(env, "await_approval")) == 1


def test_second_wait_on_same_action_after_resume_gets_new_evidence(env):  # noqa: F811
    """Flipped by the XAIOS-115 audit fix A (was: FINDING, the second wait was unrecorded).
    Each wait now has its own work_item_change."""
    step_id = live_step(env)
    approve(env, step_id)
    env.rules.link_action(step_id, "A1", "run-gw")
    env.rules.await_approval(step_id, "A1", "run-gw")
    env.rules.transition_item(SALES, "run-arg", step_id, "in_progress", env.adapter.get(step_id)["version"], note="r")
    env.adapter.update(step_id, {"lease": LEASE}, env.adapter.get(step_id)["version"])
    env.rules.await_approval(step_id, "A1", "run-gw2")
    assert env.adapter.get(step_id)["status"] == "awaiting_approval"
    waits = [r for r in ops(env, "await_approval") if r["data"]["to_status"] == "awaiting_approval"]
    assert len(waits) == 2
    assert chain.verify(env.case_id).ok


# --- 3. input holes ---------------------------------------------------------------------------
@pytest.mark.parametrize("field", ["action_id", "approver_role", "payload_hash", "title", "run_id"])
@pytest.mark.parametrize("bad", ["\t\n", b"x", ["x"], {"a": 1}, 1.5, True, "\ud800"])
def test_create_approval_rejects_odd_text(env, field, bad):  # noqa: F811
    step_id = live_step(env)
    with pytest.raises(ToolError) as caught:
        approve(env, step_id, **{field: bad})
    assert caught.value.code == "SCHEMA_VIOLATION"
    assert env.adapter.search(type="approval") == []


@pytest.mark.parametrize("bad", [None, 5, ["x"], "\ud800"])
def test_create_approval_summary_must_be_a_string(env, bad):  # noqa: F811
    with pytest.raises(ToolError) as caught:
        approve(env, live_step(env), summary_md=bad)
    assert caught.value.code == "SCHEMA_VIOLATION"
    assert env.adapter.search(type="approval") == []


def test_create_approval_very_long_text_is_stored_whole_or_refused_cleanly(env):  # noqa: F811
    long = "x" * 100_000
    try:
        item = approve(env, live_step(env), action_id=long, title=long, summary_md=long)["item"]
    except ToolError as exc:
        assert exc.code in {"SCHEMA_VIOLATION", "INVALID_STATUS", "TRACKER_UNAVAILABLE"}
        return
    assert item["action_id"] == long
    assert chain.verify(env.case_id).ok


def test_create_approval_case_id_must_be_an_existing_text(env):  # noqa: F811
    for bad in ("", None, 3, "nope"):
        with pytest.raises(ToolError) as caught:
            approve(env, live_step(env), case_id=bad)
        assert caught.value.code == "SCHEMA_VIOLATION"
    assert env.adapter.search(type="approval") == []


def test_create_approval_for_a_step_item_id_that_is_a_non_string(env):  # noqa: F811
    for bad in (5, ["x"], {"a": 1}):
        with pytest.raises(ToolError) as caught:
            approve(env, bad)
        assert caught.value.code == "SCHEMA_VIOLATION"


@pytest.mark.parametrize("status", ["done", "cancelled", "ready", "blocked"])
def test_create_approval_does_not_look_at_the_step_status(env, status):  # noqa: F811
    """Characterisation: the spec only requires an existing step of the case; the status is not checked."""
    assert approve(env, env.step(status=status))["item"]["status"] == "pending"


@pytest.mark.parametrize("field,value", [("approver_role", "boss"), ("payload_hash", "zz")])
def test_repeat_conflict_changes_nothing_and_writes_no_evidence(env, field, value):  # noqa: F811
    step_id = live_step(env)
    approve(env, step_id)
    before, count = env.snapshot(), len(env.records())
    with pytest.raises(ToolError) as caught:
        approve(env, step_id, **{field: value})
    assert caught.value.code == "CONFLICT"
    assert env.snapshot() == before
    assert len(env.records()) == count


def test_repeat_with_other_title_or_summary_is_idempotent_not_a_conflict(env):  # noqa: F811
    step_id = live_step(env)
    first = approve(env, step_id)["item"]
    again = approve(env, step_id, title="other", summary_md="other")
    assert again["created"] is False and again["item"]["id"] == first["id"]
    assert again["item"]["title"] == first["title"]


def test_link_action_input_and_target_holes(env):  # noqa: F811
    step_id = live_step(env)
    for bad in ("", "  ", None, 7, ["A"], "\ud800"):
        with pytest.raises(ToolError) as caught:
            env.rules.link_action(step_id, bad, "run-gw")
        assert caught.value.code == "SCHEMA_VIOLATION"
    for target in (env.case_id, "missing", None):
        with pytest.raises(ToolError) as caught:
            env.rules.link_action(target, "A1", "run-gw")
        assert caught.value.code == "SCHEMA_VIOLATION"
    assert not env.adapter.get(step_id)["action_ids"]


def test_link_action_refuses_a_corrupt_action_ids_value(env):  # noqa: F811
    step_id = env.step(status="in_progress", action_ids="A1")
    with pytest.raises(ToolError) as caught:
        env.rules.link_action(step_id, "A2", "run-gw")
    assert caught.value.code == "SCHEMA_VIOLATION"
    assert env.adapter.get(step_id)["action_ids"] == "A1"


@pytest.mark.parametrize("kind", ["case", "exception", "approval"])
def test_create_approval_refuses_a_non_step_item_of_the_same_case(env, kind):  # noqa: F811
    item = env.case_id if kind == "case" else env.adapter.create(
        kind, {"case_id": env.case_id, "process_id": "o2c"}, kind).item["id"]
    count = len(env.adapter.search(type="approval"))
    with pytest.raises(ToolError) as caught:
        approve(env, item)
    assert caught.value.code == "SCHEMA_VIOLATION"
    assert len(env.adapter.search(type="approval")) == count


def test_await_approval_each_precondition_alone_blocks_the_move(env):  # noqa: F811
    # approval pending but another action linked
    s1 = live_step(env, action_ids=["OTHER"])
    approve(env, s1, "A1")
    # action linked but no approval at all
    s2 = env.step(step_id="quotation", status="in_progress", action_ids=["A2"])
    # linked + pending, but the step is ready
    s3 = env.step(step_id="order_confirmation", status="ready", action_ids=["A3"])
    approve(env, s3, "A3")
    for step_id, action in ((s1, "A1"), (s2, "A2"), (s3, "A3")):
        before = env.adapter.get(step_id)
        with pytest.raises(ToolError) as caught:
            env.rules.await_approval(step_id, action, "run-gw")
        assert caught.value.code == "INVALID_STATUS"
        assert env.adapter.get(step_id) == before
    assert ops(env, "await_approval") == []


def test_await_approval_clears_lease_and_wake_fields(env):  # noqa: F811
    step_id = live_step(env, wake_on=["x"], wake_at="2099-01-01T00:00:00+00:00")
    approve(env, step_id)
    env.rules.link_action(step_id, "A1", "run-gw")
    item = env.rules.await_approval(step_id, "A1", "run-gw")["item"]
    assert (item["lease"], item["wake_on"], item["wake_at"]) == (None, None, None)


def test_await_approval_refusal_leaves_no_denial_record(env):  # noqa: F811
    step_id = live_step(env, action_ids=["A1"])
    count = len(env.records())
    with pytest.raises(ToolError):
        env.rules.await_approval(step_id, "A1", "run-gw")
    assert len(env.records()) == count


def test_await_approval_cannot_be_backfilled_after_a_decision(env):  # noqa: F811
    """Flipped by the XAIOS-115 audit fix B: a retry of a wait that already happened is idempotent even
    after the human decided (nothing moves, nothing is written twice); the refusal for a step that is
    NOT yet awaiting is pinned by test_await_approval_refuses_a_decided_approval."""
    step_id = live_step(env)
    approval = approve(env, step_id)["item"]
    env.rules.link_action(step_id, "A1", "run-gw")
    env.rules.await_approval(step_id, "A1", "run-gw")
    env.adapter.transition(approval["id"], "approved", approval["version"])
    before, records = env.adapter.get(step_id), len(env.records())
    assert env.rules.await_approval(step_id, "A1", "run-gw")["item"] == before
    assert len(env.records()) == records


def test_await_approval_for_a_step_of_a_case_other_than_the_approval(env):  # noqa: F811
    other = env.case("case-2")
    s2 = env.adapter.create(
        "step",
        {"case_id": other, "process_id": "o2c", "step_id": "inquiry", "role": "sales", "status": "in_progress",
         "action_ids": ["A1"]},
        "s2",
    ).item["id"]
    approve(env, live_step(env), "A1")
    with pytest.raises(ToolError) as caught:
        env.rules.await_approval(s2, "A1", "run-gw")
    assert caught.value.code == "INVALID_STATUS"
    assert env.adapter.get(s2)["status"] == "in_progress"


# --- 5. evidence content and R5 ---------------------------------------------------------------
def test_every_operation_writes_a_gateway_service_record_with_the_action_id(env):  # noqa: F811
    step_id = live_step(env)
    approve(env, step_id)
    env.rules.link_action(step_id, "A1", "run-gw")
    env.rules.await_approval(step_id, "A1", "run-gw")
    for op in INTERNALS:
        (rec,) = ops(env, op)
        assert rec["actor"] == {"type": "service", "id": "gateway"}
        assert rec["data"]["action_id"] == "A1"
        assert rec["data"]["run_id"] == "run-gw"
    assert ops(env, "await_approval")[0]["data"]["to_status"] == "awaiting_approval"
    assert chain.verify(env.case_id).ok


class _Tracker:
    def __init__(self, env, step_id):  # noqa: F811
        self.env, self.step_id = env, step_id

    def process_id(self, case_id):
        return "o2c"

    def step_item(self, case_id, step_id):
        item = self.env.adapter.get(self.step_id)
        return completeness.StepItem(item["id"], item["status"], item.get("outcome"), tuple(item["action_ids"] or ()))


class _Gateway:
    def requests_for_step_item(self, step_item_id):
        return []

    def get_request(self, action_id):
        return None


def test_finding_r5_flags_gateway_internal_tracker_writes_without_a_tracker_tool_call(env):  # noqa: F811
    """FINDING for XAIOS-117: the internals write work_item_change records under the gateway's run_id and no
    mcp__tracker__ tool_call exists for that run, so completeness R5 reports them unless it is adapted."""
    step_id = live_step(env)
    approve(env, step_id)
    env.rules.link_action(step_id, "A1", "run-gw")
    env.rules.await_approval(step_id, "A1", "run-gw")
    processes = {"o2c": {"steps": {"inquiry": {}}}}
    result = completeness.check_step(
        env.case_id, "inquiry", tracker=_Tracker(env, step_id), gateway=_Gateway(), processes=processes
    )
    r5 = [m for rule, m in result.missing if rule == "R5"]
    assert len(r5) >= 2, result.missing
