"""Action ``close_data.certify``: the data checklist of a close run, judged by the gateway (R2R step data_collection).

The required items come from the tenant's close checklist (``close.checklist`` of the business rules), never from the
agent. Each item is judged ``obtained``, ``missing`` or ``not_applicable``. ``not_applicable`` is decided only by two
fixed rules, never by what the agent says:

- ``fx_rates``: every entity of the close run (ERP ``entities``) reports in TWD;
- ``subsidiary_packages``: the case fact ``close.is_group`` is false (a missing fact does not count as false) AND the
  close run recorded in the ERP covers exactly one entity. Agents can patch case facts, the close run is written by
  the gateway at ``close.initiate``, so the fact alone never decides.

Both rules use the entities of the ERP close run, not the case.

Every other item is ``obtained`` when the ERP holds it (``get_close_checklist``) and ``missing`` otherwise, also an
item the ERP does not know. Derived facts (the approval gate reads ``completeness_pct``):

- ``checklist``: every item of the tenant checklist with its status (the data certificate lists them all);
- ``completeness_pct``: obtained items divided by applicable items times 100; ``None`` when nothing is applicable,
  which the approval point counts as met;
- ``missing_items``: the names of the missing items;
- ``bank_statements_complete``, ``subsidiary_packages_received``, ``fx_rates_loaded``: the item is satisfied (obtained
  or not applicable); false when the tenant checklist does not list it.

When the close run does not exist every derived value is ``None``.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read

__all__ = ["NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

NEEDS_CONTEXT = True  # derive reads close.is_group from the case facts given in ``context``

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"close_run_id": {"type": "string", "minLength": 1}},
    "required": ["close_run_id"],
    "additionalProperties": False,
}

_NONE: dict[str, Any] = {
    "checklist": None,
    "completeness_pct": None,
    "missing_items": None,
    "bank_statements_complete": None,
    "subsidiary_packages_received": None,
    "fx_rates_loaded": None,
}
_SATISFIED = ("obtained", "not_applicable")


def _tenant_items(rules: Mapping[str, Any]) -> list[str]:
    items = (rules.get("close") or {}).get("checklist")
    return [item for item in items if isinstance(item, str)] if isinstance(items, list) else []


def _is_group(context: Mapping[str, Any] | None) -> Any:
    facts = (context or {}).get("case_facts") or {}
    close = facts.get("close") if isinstance(facts, Mapping) else None
    return close.get("is_group") if isinstance(close, Mapping) else None


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    held = erp.get_close_checklist(payload["close_run_id"])
    items = read(held, "items")
    if items is None:
        return dict(_NONE)
    in_scope = set(read(held, "entities"))
    currencies = {e["currency"] for e in read(erp.get_entities(), "entities") if e["id"] in in_scope}
    all_twd = bool(in_scope) and currencies == {"TWD"}
    obtained = {entry["item"]: entry["obtained"] is True for entry in items}
    checklist = []
    for item in _tenant_items(rules):
        single = _is_group(context) is False and len(in_scope) == 1  # the case fact alone is not trusted
        if (item == "fx_rates" and all_twd) or (item == "subsidiary_packages" and single):
            status = "not_applicable"
        else:
            status = "obtained" if obtained.get(item) else "missing"
        checklist.append({"item": item, "status": status})
    applicable = [entry for entry in checklist if entry["status"] != "not_applicable"]
    got = sum(1 for entry in applicable if entry["status"] == "obtained")
    status_of = {entry["item"]: entry["status"] for entry in checklist}

    def satisfied(item: str) -> bool:
        return status_of.get(item) in _SATISFIED

    return {
        "checklist": checklist,
        "completeness_pct": money(Decimal(got) * 100 / len(applicable)) if applicable else None,
        "missing_items": [entry["item"] for entry in checklist if entry["status"] == "missing"],
        "bank_statements_complete": satisfied("bank_statements_through_period_end"),
        "subsidiary_packages_received": satisfied("subsidiary_packages"),
        "fx_rates_loaded": satisfied("fx_rates"),
    }


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> list[InvariantResult]:
    run = read(erp.get_document("close_run", payload["close_run_id"]), "document")
    if run is None:
        active, detail = False, "the close run does not exist"
    elif run.get("status") != "active":
        active, detail = False, f"the close run status is {run.get('status')!r}, not active"
    else:
        active, detail = True, ""
    tenant = _tenant_items(rules)
    listed = [entry["item"] for entry in derived.get("checklist") or []]
    from_tenant = bool(tenant) and listed == tenant
    return [
        InvariantResult("close_run_active", active, detail),
        InvariantResult(
            "checklist_from_tenant",
            from_tenant,
            "" if from_tenant else "the checklist could not be taken from the tenant's close checklist",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    certificate = read(erp.get_document("data_certificate", erp_refs.get("document_id")), "document")
    if certificate is None:
        return VerificationResult(False, "the data certificate is not in the ERP")
    if certificate.get("close_run_id") != payload["close_run_id"]:
        return VerificationResult(False, "the data certificate belongs to another close run")
    if certificate.get("items") != derived.get("checklist"):
        return VerificationResult(False, "the data certificate does not list each checklist item with its status")
    expected = derived.get("completeness_pct")
    if expected is None or money(number(certificate["completeness_pct"])) != money(number(expected)):
        return VerificationResult(False, "the completeness of the data certificate differs from the derived completeness")
    return VerificationResult(True)
