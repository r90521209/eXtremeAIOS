"""Tracker step transitions and step leases (XAIOS-72; tracker-service.md section 2, D35, D37).

Same conventions as ``test_tracker_rules``: a refusal changes nothing in the tracker and leaves
one ``guard_denial`` naming the rule on a valid chain. Configuration is the repository's real
one; gateway action states are a dictionary; facts are placed with the adapter's ``set_facts``.
"""

from __future__ import annotations

import pytest
import yaml
from aios.common.config import load_for_service
from aios.tracker.rules import TrackerRules
from test_tracker_rules import (
    BOSS,
    REPO,
    SALES,
    env,  # noqa: F401 - fixture
)

CONTRACT = yaml.safe_load((REPO / "contracts" / "tracker.tools.yaml").read_text(encoding="utf-8"))
# D42: no agent may move a step to awaiting_approval (the refusal comes before every other check), so
# the tests of the other rules walk the in_progress targets an agent can reach.
# What the inquiry step must have produced; requested_date may be null by its facts schema.
INQUIRY = {"customer_id": "C-1", "items": [{"product_id": "P", "qty": 1}], "requested_date": None, "is_complete": True}


@pytest.fixture(scope="module")
def loaded() -> dict:
    """The configuration, read once: it is read-only and validating it is slow."""
    return {}


@pytest.fixture
def t(env, loaded):  # noqa: F811
    config = loaded.get("config") or loaded.setdefault("config", load_for_service())
    env.actions = {}
    env.config = config
    env.rules = TrackerRules(
        env.adapter,
        roster=config.roster,
        processes=config.processes,
        business_rules=config.tenant["business_rules"],
        action_state=env.actions.__getitem__,
        # D51: the ERP quotation of the case carries the amount the tests put in the case fact
        erp_read=lambda name, args: {"document": {"amount_twd": env.quote_amount}},
    )
    return env


def move(t, item_id, to, actor=SALES, *, version=None, note="備註", run_id="run-arg", **extra):
    version = t.adapter.get(item_id)["version"] if version is None else version
    return t.rules.transition_item(actor, run_id, item_id, to, version, note=note, **extra)["item"]


def leased(t, step_id="inquiry", **fields) -> str:
    item_id = t.step(step_id, **fields)
    t.claim(item_id)
    return item_id


def set_facts(t, facts) -> None:
    t.adapter.set_facts(t.case_id, facts, t.adapter.get(t.case_id)["version"])


def with_actions(t, *states) -> str:
    """A leased inquiry step with its facts recorded and one action per state ('?' = unknown)."""
    ids = [f"act-{number}" for number in range(len(states))]
    t.actions.update({a: state for a, state in zip(ids, states, strict=True) if state != "?"})
    set_facts(t, {"inquiry": INQUIRY})
    return leased(t, action_ids=ids or None)


def changes(t) -> list[dict]:
    return [r for r in t.records(kind="work_item_change") if r["data"]["operation"] == "transition_item"]


# --- rule 9: skip ----------------------------------------------------------------------------
@pytest.mark.parametrize("amount", [1, "threshold"])
def test_skip_a_contract_and_then_create_the_order(t, amount):
    threshold = t.config.tenant["business_rules"]["contract"]["skip_when_amount_twd_lte"]
    t.quote_amount = threshold if amount == "threshold" else amount
    set_facts(t, {"quote": {"id": "Q-1", "amount_twd": t.quote_amount}})
    item_id = t.step("contract")
    item = move(t, item_id, "cancelled", BOSS, outcome="skipped")
    assert (item["status"], item["outcome"], item["lease"]) == ("cancelled", "skipped", None)
    assert (changes(t)[0]["data"]["outcome"], changes(t)[0]["step_id"]) == ("skipped", "contract")
    assert t.create(fields={"step_id": "order"})["created"] is True


# --- rule 10: completion ---------------------------------------------------------------------
@pytest.mark.parametrize(
    "states",
    [
        (), ("verified",), ("verified", "verified"), ("rejected", "verified"), ("denied", "verified"),
        ("expired", "verified"), ("rejected", "denied", "expired", "verified"),
    ],
    ids=str,
)
def test_done(t, states):
    item = move(t, with_actions(t, *states), "done")
    assert (item["status"], item["lease"]) == ("done", None)


@pytest.mark.parametrize(
    "states",
    [
        *[("verified", s) for s in ("simulated", "pending_approval", "approved", "executing", "executed", "failed",
                                    "compensated", "?")],
        ("denied",), ("rejected",), ("expired",), ("rejected", "denied", "expired"),
    ],
    ids=str,
)
def test_not_done_while_actions_are_unverified(t, states):
    item_id = with_actions(t, *states)
    t.refused(lambda: move(t, item_id, "done"), "EXIT_CRITERIA_EVIDENCE_MISSING", "completion")
    assert t.adapter.get(item_id)["status"] == "in_progress"
