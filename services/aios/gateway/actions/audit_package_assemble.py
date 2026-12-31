"""Action ``audit_package.assemble``: the gateway's index of the evidence of steps 1 to 13 (R2R step 14, XAIOS-253).

The agent names only the close run. Everything else is read by the gateway: this run's hook spool is ingested first
(``final=False``), then the evidence chain, the tracker, the gateway's action records and the ERP are judged.

- Completeness (D55, D58): the steps are the ones the process definition puts before this action's step. A step is
  complete when :func:`aios.evidence.completeness.check_step` finds nothing missing and, unless it was skipped and if
  it declares actions, at least one ``verified`` action of a type it declares exists. The percentage is rounded DOWN
  to two places, so only a fully complete set gives 100.
- Journals (D58): every ``posted`` journal of the period and entities of the close run, whichever case wrote it, needs
  its trail: a verified action of the gateway whose ERP reference is that journal (or its batch), with every R3 kind
  of evidence on a chain that verifies. Who wrote what in the ERP row or in case facts is not evidence.
- The index holds the evidence of those steps only, so this action's own records do not change it. Its hash is a
  derived fact (a change after the approval expires the request); the index itself goes to the ERP write through
  :func:`erp_facts` and never through the agent.

A read or ingest that fails is raised, so nothing is simulated or written.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from decimal import ROUND_DOWN, Decimal
from typing import Any

from aios.common.context import get_context
from aios.common.ids import canonical_json
from aios.evidence import chain, completeness, spool
from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import read
from aios.gateway.actions._r2r import close_run

__all__ = ["NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "check_invariants", "derive", "erp_facts", "verify"]

NEEDS_CONTEXT = True  # the case, its process definition, the tracker's steps and the gateway's action records

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"close_run_id": {"type": "string", "minLength": 1, "maxLength": 100}},
    "required": ["close_run_id"],
    "additionalProperties": False,
}
_THIS_ACTION = "audit_package.assemble"
_PARK, _POST, _ADJUST = "journal.park", "journal_batch.post", "adjusting_journal.post"
_VERIFIED = "verified"
_PAGE = 100  # search_documents returns at most this many; a full page may hide more, so it counts as unreadable
_MESSAGES_PER_STEP = 3


def _digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _steps_in_scope(process: Mapping[str, Any]) -> list[tuple[str, Mapping[str, Any]]]:
    """The steps before the step of this action, in process order."""
    steps = process["steps"]
    own = min(cfg["seq"] for cfg in steps.values() if _THIS_ACTION in cfg["actions"])
    return sorted(((sid, cfg) for sid, cfg in steps.items() if cfg["seq"] < own), key=lambda pair: pair[1]["seq"])


def _step_entry(step_id: str, cfg: Mapping[str, Any], records: list[dict[str, Any]], context: Mapping[str, Any]) -> dict[str, Any]:
    case_id = context["case_id"]
    result = completeness.check_step(
        case_id, step_id, tracker=context["step_source"], gateway=context["action_source"],
        processes=context["processes"],
    )
    reasons = [f"{rule} {message}" for rule, message in result.missing[:_MESSAGES_PER_STEP]]
    if not result.complete and not reasons:
        reasons.append("the completeness check does not pass")
    item = context["step_source"].step_item(case_id, step_id)
    skipped = item is not None and item.status == "cancelled" and item.outcome == "skipped"
    verified = []
    if item is not None:
        verified = [
            {"action_id": request.action_id, "action_type": request.action}
            for request in context["action_source"].requests_for_step_item(item.item_id)
            if request.status == _VERIFIED and request.action in cfg["actions"]
        ]
    if not skipped and cfg["actions"] and not verified:
        reasons.append(f"no verified action of {' or '.join(cfg['actions'])}")
    return {
        "step_id": step_id,
        "status": "skipped" if skipped else (item.status if item is not None else "missing"),
        "complete": not reasons,
        "reasons": reasons,
        "actions": verified,
        "evidence": [
            {"record_id": r["record_id"], "kind": r["kind"], "hash": r["hash"]}
            for r in records if r.get("step_id") == step_id
        ],
    }


class _Trails:
    """Which journals the gateway's own records and the evidence chains can account for."""

    def __init__(self, context: Mapping[str, Any]) -> None:
        self._actions: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
        for record in context["requests"]():
            document = ((record.get("execution") or {}).get("erp_refs") or {}).get("document_id")
            if record["state"] == _VERIFIED and document:
                self._actions.setdefault((record["action_type"], document), []).append(record)
        self._chains: dict[str, dict[str, set[str]]] = {}

    def _kinds(self, case_id: str) -> dict[str, set[str]]:
        """Evidence kinds per action on the case's chain; nothing when the chain does not verify or cannot be read."""
        if case_id not in self._chains:
            kinds: dict[str, set[str]] = {}
            try:
                if chain.verify(case_id).ok:
                    for record in chain.read(case_id):
                        if record.get("action_id"):
                            kinds.setdefault(record["action_id"], set()).add(record["kind"])
            except chain.ChainBroken:
                kinds = {}
            self._chains[case_id] = kinds
        return self._chains[case_id]

    def _evidenced(self, action_type: str, document_id: Any) -> str | None:
        """The verified action of the type that wrote the document and has all its evidence."""
        for record in self._actions.get((action_type, document_id), []):
            if set(completeness.ACTION_KINDS) <= self._kinds(record["case_id"]).get(record["action_id"], set()):
                return str(record["action_id"])
        return None

    def of(self, journal: Mapping[str, Any]) -> dict[str, str | None]:
        """The actions a posted journal needs; a ``None`` value is a missing trail."""
        if journal["reverses_journal_id"]:  # parked by the accrual, posted by a batch of the next period
            return {_ADJUST: self._evidenced(_ADJUST, journal["reverses_journal_id"]),
                    _POST: self._evidenced(_POST, journal["batch_id"])}
        if journal["adjustment_type"]:
            return {_ADJUST: self._evidenced(_ADJUST, journal["id"])}
        return {_PARK: self._evidenced(_PARK, journal["id"]), _POST: self._evidenced(_POST, journal["batch_id"])}


def _documents(erp: Any, doc_type: str, filters: Mapping[str, str]) -> list[dict[str, Any]] | None:
    """Every matching document; ``None`` when there may be more than one read returns."""
    found = read(erp.search_documents(doc_type, dict(filters), _PAGE), "documents")
    return None if found is None or len(found) >= _PAGE else found


def _examine(payload: Mapping[str, Any], erp: Any, context: Mapping[str, Any]) -> dict[str, Any]:
    spool.ingest(get_context().run_id, final=False)
    case_id = context["case_id"]
    pid = context["step_source"].process_id(case_id)
    chain_ok = chain.verify(case_id).ok
    records = chain.read(case_id) if chain_ok else []
    steps = [_step_entry(sid, cfg, records, context) for sid, cfg in _steps_in_scope(context["processes"][pid])]
    complete = sum(1 for step in steps if step["complete"])
    pct = (Decimal(100) * complete / len(steps)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    found: dict[str, Any] = {
        "pct": pct, "steps": steps, "chain_ok": chain_ok, "untraced": None, "items": None, "index": None,
        "run_problem": "", "signoff_problem": "", "index_problem": "",
    }

    run, problem = close_run(erp, payload["close_run_id"], case_id)
    if run is None or problem:
        found["run_problem"] = found["signoff_problem"] = found["index_problem"] = problem
        return found
    period, entities = run["period"], sorted(run["entities"])

    trails = _Trails(context)
    journals = []
    for journal in read(erp.get_posted_journals(period, entities), "journals"):
        trail = trails.of(journal)
        journals.append({
            **{key: journal[key] for key in (
                "id", "case_id", "entity_id", "period", "amount_twd", "lines", "basis_document_id",
                "supporting_document_id", "batch_id", "adjustment_type", "reverses_journal_id", "content_hash")},
            "trail": trail,
        })
    found["untraced"] = [j["id"] for j in journals if None in j["trail"].values()]

    signoffs = _documents(erp, "statements_signoff", {"case_id": case_id, "close_run_id": run["id"], "status": "active"})
    if not signoffs:
        found["signoff_problem"] = "the ERP holds no active sign-off of the statements for this close run"
    reconciliations = _documents(erp, "reconciliation_certificate", {"close_run_id": run["id"], "status": "active"})
    if reconciliations is None:
        found["index_problem"] = "the reconciliations of the close run cannot all be read"
    elif not signoffs:
        found["index_problem"] = "there is no sign-off to index"
    elif not chain_ok:
        found["index_problem"] = "the evidence chain of the case does not verify"
    if found["index_problem"]:
        return found

    balances = []
    for entity in entities:
        balance = erp.get_trial_balance(period, entity)
        read(balance, "lines")  # raises on a read error
        balances.append({"entity_id": entity, **balance})
    step_ids = {step["step_id"] for step in steps}
    approvals = [
        {"record_id": r["record_id"], "step_id": r["step_id"], "action_id": r.get("action_id"),
         **{k: v for k, v in chain.full_data(r).items() if k in (
             "decision", "decided_by", "decider_role", "decided_at", "gate_mode", "policy_version")}}
        for r in records if r["kind"] == "approval" and r.get("step_id") in step_ids
    ]
    found["index"] = {
        "case_id": case_id,
        "close_run_id": run["id"],
        "period": period,
        "entities": entities,
        "evidence_completeness_pct": str(pct),
        "steps": steps,
        "trial_balances": balances,
        "journals": journals,
        "reconciliations": reconciliations,
        "approvals": approvals,
        "signoff": signoffs[0],
    }
    found["items"] = (sum(len(step["evidence"]) for step in steps) + len(balances) + len(journals)
                      + len(reconciliations) + len(approvals) + 1)
    return found


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any]
) -> dict[str, Any]:
    found = _examine(payload, erp, context)
    return {
        "evidence_completeness_pct": found["pct"],
        "journals_without_trail": None if found["untraced"] is None else len(found["untraced"]),
        "chain_valid": found["chain_ok"],
        "items_indexed": found["items"],
        "index_hash": None if found["index"] is None else _digest(found["index"]),
    }


def erp_facts(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any]
) -> dict[str, Any]:
    """What the ERP write and its preview get besides the derived facts: the index itself."""
    return {"evidence_index": _examine(payload, erp, context)["index"]}


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any],
) -> list[InvariantResult]:
    found = _examine(payload, erp, context)
    if found["untraced"] is None:
        trail = f"the posted journals cannot be determined: {found['run_problem']}"
    elif found["untraced"]:
        trail = f"posted journals without a complete evidence trail: {', '.join(found['untraced'])}"
    else:
        trail = ""
    # Reported with a passing result too: a person who has to approve sees which steps are incomplete and why.
    incomplete = "; ".join(
        f"step {step['step_id']}: {', '.join(step['reasons'])}" for step in found["steps"] if not step["complete"])
    index = found["index_problem"]
    return [
        InvariantResult("signed_off", not found["signoff_problem"], found["signoff_problem"]),
        InvariantResult("index_by_gateway", not index, index or (incomplete and f"incomplete: {incomplete}")),
        InvariantResult("chains_valid", found["chain_ok"],
                        "" if found["chain_ok"] else "the evidence chain of the case does not verify"),
        InvariantResult("journals_have_trail", not trail, trail),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    stored = read(erp.get_document("audit_package", erp_refs.get("document_id")), "document")
    if stored is None:
        return VerificationResult(False, "the audit package is not in the ERP")
    if stored["status"] != "active" or stored["close_run_id"] != payload["close_run_id"]:
        return VerificationResult(False, "the package is not an active package of the close run")
    index = stored["evidence_index"]
    if stored["index_hash"] != derived["index_hash"] or _digest(index) != derived["index_hash"]:
        return VerificationResult(False, "the stored index is not the index that was checked")
    posted = read(erp.get_posted_journals(index["period"], index["entities"]), "journals")
    if {j["id"] for j in posted} != {j["id"] for j in index["journals"]}:
        return VerificationResult(False, "the index does not hold exactly the posted journals of the period")
    active = _documents(erp, "reconciliation_certificate", {"close_run_id": stored["close_run_id"], "status": "active"})
    if active is None or {d["id"] for d in active} != {d["id"] for d in index["reconciliations"]}:
        return VerificationResult(False, "the index does not hold exactly the active reconciliations")
    signoff = read(erp.get_document("statements_signoff", index["signoff"]["id"]), "document")
    if signoff is None or signoff["status"] != "active":
        return VerificationResult(False, "the sign-off of the index is not active")
    return VerificationResult(True)
