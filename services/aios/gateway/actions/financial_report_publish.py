"""Action ``financial_report.publish``: the signed-off report is published on the CFO's authority (R2R step 15,
XAIOS-223).

The approval point is ``required`` (autonomy_cap 2). The agent names only the sign-off, the audit package and the
audience: no amount and no hash. Publishing writes one row in the ERP; nothing is sent anywhere. The ERP records the
human who approved (:func:`approval_facts`, from the gateway's own action record, never from the payload).

- ``signed_version``: the sign-off is an active one of this case and of its active close run, and the hash computed
  again from the stored content is the signed one (the hash a statements version records for itself is not trusted).
- ``audit_package_complete``: an active audit package of this case and sign-off whose index hashes to its index hash
  and whose evidence completeness is 100.
- ``audience_allowed``: a tenant report audience.
- ``not_already_published``: no published report of the period covers any entity in scope.
- ``nothing_posted_since_signoff``: :func:`~aios.gateway.actions._r2r.late_postings_since_signoff` is 0.

Derived facts: ``content_hash``, ``matches_signed_version``, ``audit_package_complete`` and
``late_postings_since_signoff``; ``None`` when unknown.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.common.ids import canonical_json
from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import read
from aios.gateway.actions._r2r import (
    SEARCH_LIMIT,
    close_run,
    late_postings_since_signoff,
    tenant_list,
)

__all__ = ["NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "approval_facts", "check_invariants", "derive", "verify"]

NEEDS_CONTEXT = True  # the case that owns the sign-off, the close run and the audit package

_ID = {"type": "string", "minLength": 1, "maxLength": 100}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"signoff_id": _ID, "audit_package_id": _ID, "audience": _ID},
    "required": ["signoff_id", "audit_package_id", "audience"],
    "additionalProperties": False,
}


def _signed_version(
    payload: Mapping[str, Any], erp: Any, case_id: str
) -> tuple[str, Mapping[str, Any] | None, str | None]:
    """Why the signed version cannot be published (``""`` when it can), the sign-off and the hash of its content
    computed now (``None`` when it cannot be computed)."""
    signoff = read(erp.get_document("statements_signoff", payload["signoff_id"]), "document")
    if signoff is None:
        return "the sign-off does not exist", None, None
    content_hash = read(
        erp.get_signed_content_hash(signoff["statements_version_id"], signoff["disclosure_package_id"]),
        "content_hash")
    if signoff["status"] != "active" or signoff["case_id"] != case_id:
        return "the sign-off is not an active sign-off of this case", signoff, content_hash
    _, problem = close_run(erp, signoff["close_run_id"], case_id, signoff["entity_id"])
    if problem:
        return problem, signoff, content_hash
    if content_hash is None:
        return "the signed content cannot be read or does not match its recorded hash", signoff, None
    if content_hash != signoff["content_hash"]:
        return "the stored content is not the content that was signed off", signoff, content_hash
    return "", signoff, content_hash


def _audit_problem(
    payload: Mapping[str, Any], signoff: Mapping[str, Any] | None, erp: Any, case_id: str
) -> str:
    """Why the audit package does not support publication (``""`` when it does)."""
    package = read(erp.get_document("audit_package", payload["audit_package_id"]), "document")
    if package is None:
        return "the audit package does not exist"
    if package["status"] != "active" or package["case_id"] != case_id:
        return "the audit package is not an active package of this case"
    if signoff is None or package["signoff_id"] != signoff["id"] or package["close_run_id"] != signoff["close_run_id"]:
        return "the audit package is not of this sign-off"
    index = package["evidence_index"]
    if hashlib.sha256(canonical_json(index).encode("utf-8")).hexdigest() != package["index_hash"]:
        return "the index of the audit package does not match its hash"
    try:
        completeness = Decimal(str(index.get("evidence_completeness_pct")))
    except InvalidOperation:
        return "the audit package does not state its evidence completeness"
    if completeness != 100:
        return f"the evidence completeness of the audit package is {completeness}, not 100"
    return ""


def _published_problem(signoff: Mapping[str, Any] | None, erp: Any, case_id: str) -> str:
    """Why a report of the period may exist for an entity in scope (``""`` when none does)."""
    run = None
    if signoff is not None:
        run = read(erp.get_document("close_run", signoff["close_run_id"]), "document")
    if run is None or run["case_id"] != case_id:
        return "the period and scope cannot be determined without the sign-off of this case"
    found = read(erp.search_documents(
        "financial_report", {"period": run["period"], "status": "published"}, SEARCH_LIMIT), "documents")
    if len(found) >= SEARCH_LIMIT:
        return "the published reports of the period cannot all be read"
    for report in found:
        if set(report["entities"]) & set(run["entities"]):
            return f"report {report['id']} is already published for {run['period']}"
    return ""


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any]
) -> dict[str, Any]:
    case_id = context["case_id"]
    problem, signoff, content_hash = _signed_version(payload, erp, case_id)
    return {
        "content_hash": content_hash,
        "matches_signed_version": not problem,
        "audit_package_complete": not _audit_problem(payload, signoff, erp, case_id),
        "late_postings_since_signoff": late_postings_since_signoff(erp, payload["signoff_id"], case_id),
    }


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any],
) -> list[InvariantResult]:
    case_id = context["case_id"]
    version, signoff, _ = _signed_version(payload, erp, case_id)
    audiences = tenant_list(rules, "report_audiences")
    audience = "" if audiences is not None and payload["audience"] in audiences else (
        "the audience is not one of the tenant report audiences")
    late = derived["late_postings_since_signoff"]
    if late is None:
        posted = "it cannot be determined whether entries were posted since the sign-off"
    else:
        posted = "entries were posted to the period or an earlier one since the sign-off" if late else ""
    return [
        InvariantResult(name, not problem, problem)
        for name, problem in (
            ("signed_version", version),
            ("audit_package_complete", _audit_problem(payload, signoff, erp, case_id)),
            ("audience_allowed", audience),
            ("not_already_published", _published_problem(signoff, erp, case_id)),
            ("nothing_posted_since_signoff", posted),
        )
    ]


def approval_facts(record: Mapping[str, Any]) -> dict[str, Any]:
    """Who authorized, for the ERP write; an approval that is not a person's decision gives none (the write
    refuses)."""
    approval = record.get("approval") or {}
    if approval.get("decision") != "approved":
        return {"authorized_by": None, "authorized_role": None}
    return {"authorized_by": approval.get("decided_by"), "authorized_role": record["gate"]["approver_role"]}


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    report = read(erp.get_document("financial_report", erp_refs.get("document_id")), "document")
    if report is None:
        return VerificationResult(False, "the financial report is not in the ERP")
    if report["status"] != "published" or any(
        report[name] != payload[name] for name in ("signoff_id", "audit_package_id", "audience")
    ):
        return VerificationResult(False, "the report is not the published report of this request")
    if report["content_hash"] != derived["content_hash"]:
        return VerificationResult(False, "the published content is not the signed content that was checked")
    if not str(report["authorized_by"]).startswith("human:") or not report["authorized_role"]:
        return VerificationResult(False, "the authorizing human is not recorded on the report")
    return VerificationResult(True)
