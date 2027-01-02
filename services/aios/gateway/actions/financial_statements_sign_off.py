"""Action ``financial_statements.sign_off``: the controller signs the statements and disclosure (R2R step 13, XAIOS-207).

The approval point is ``required`` (autonomy_cap 2). The agent names only the statements version and the disclosure
package; the ERP records the human who approved (:func:`approval_facts`, taken from the gateway's own action record,
never from the payload). Every check reads the ERP, the tracker and the evidence chain itself; step status, case facts
about the figures and what the agent reports are not evidence.

- ``versions_current``: both are the latest active ones of the case's close run, and computing the statements and
  schedules from the books now gives the stored content; the ledger position in scope is still the one the version was
  generated at, so a posting that changes no figure counts too (D60). The version's comparison period must still be
  the one the tenant policy asks for now (XAIOS-323).
- ``independent_review_passed``: the latest ``independent_review`` of step ``financial_statements`` is a pass by a
  verifier of the roster and comes after the execution that generated this version *in the case's chain*. The order of
  the hash-linked chain is used, not times: the ERP clock (simulated) and the evidence clock are not comparable. That
  review must also list this version in ``reviewed`` with the content hash the ERP holds now (XAIOS-323).
- ``no_open_exceptions``, ``variances_explained``: from the tracker and from the recomputed statements.
- ``grni_accrual_agrees``: for every company of the close run, the account the goods received not invoiced are accrued on
  has the amount of the period's calculation basis. The reconciliation comes before the accrual, so it cannot tell (D76).

Derived facts: ``content_hash`` (:func:`aios.adapters.erp.mock.read_tools.signed_content_hash` of the stored content),
``independent_review_passed``, ``open_exceptions`` and ``unexplained_material_variances``; ``None`` when unknown.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aios.adapters.erp.mock.read_tools import (
    disclosure_content,
    disclosure_content_hash,
    statements_content_hash,
)
from aios.evidence import chain
from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read, unwrap
from aios.gateway.actions.adjusting_journal_post import ADJUSTMENT_ACCOUNTS
from aios.gateway.actions.financial_statements_generate import (
    _comparison_problem,
    _compute,
    _explanation_problem,
)

__all__ = ["NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "approval_facts", "check_invariants", "derive", "verify"]

NEEDS_CONTEXT = True  # the case that owns the close run, its exceptions, evidence and the roster

_ID = {"type": "string", "minLength": 1, "maxLength": 100}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"statements_version_id": _ID, "disclosure_package_id": _ID},
    "required": ["statements_version_id", "disclosure_package_id"],
    "additionalProperties": False,
}
_REVIEWED_STEP = "financial_statements"
_REVIEWED_DOCUMENT = "statements_version"  # the document type the generate action's ERP write answers
_GENERATE = "financial_statements.generate"
_GRNI = "goods_received_not_invoiced"


def _package_problem(
    package_id: str, version: Mapping[str, Any], statement_refs: list[dict[str, Any]], erp: Any, case_id: str
) -> str:
    """Why the disclosure package is not the latest, unchanged one of the version (``""`` when it is)."""
    package = read(erp.get_document("disclosure_package", package_id), "document")
    if package is None:
        return "the disclosure package does not exist"
    if package["status"] != "active" or package["case_id"] != case_id:
        return "the disclosure package is not an active package of this case"
    if package["statements_version_id"] != version["version_id"]:
        return "the disclosure package is of another statements version"
    if read(erp.get_latest_disclosure_package(version["version_id"]), "package_id") != package_id:
        return "a newer disclosure package of the statements version exists"
    schedules = []
    for stored in package["schedules"]:
        found = erp.get_disclosure_schedule(stored["schedule"], version["version_id"])
        schedule = read(found, "schedule")
        if schedule is None:
            return f"the schedule {stored['schedule']} cannot be computed from the books"
        schedules.append((schedule, found["references"]))
    content = disclosure_content(
        version_id=version["version_id"], statements_hash=version["content_hash"], period=version["period"],
        entity_id=version["entity_id"], statement_refs=statement_refs, schedules=schedules,
        narrative_sections=[{k: unwrap(v) for k, v in s.items()} for s in package["narrative_sections"]],
    )
    if disclosure_content_hash(content) != package["content_hash"]:
        return "the disclosure computed from the books now differs from the package"
    return ""


def _versions(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], context: Mapping[str, Any]
) -> tuple[str, Mapping[str, Any] | None, dict[str, Any] | None]:
    """Why the two versions cannot be signed (``""`` when they can), the statements version and its content computed
    from the books now (``None`` when it cannot be computed)."""
    answer = erp.get_financial_statements(payload["statements_version_id"])
    version = read(answer, "statements")
    if version is None:
        return "the statements version does not exist", None, None
    if version["status"] != "active" or version["case_id"] != context["case_id"]:
        return "the statements version is not an active version of this case", None, None
    explanations = [{**item, "text": unwrap(item["text"])} for item in version["variance_explanations"]]
    content, _, problem = _compute(
        {"close_run_id": version["close_run_id"], "comparison_period": version["comparison_period"],
         "variance_explanations": explanations},
        erp, rules, context,
    )
    if content is None:
        return problem, version, None
    problem = _comparison_problem(version, rules, context)  # the policy may have changed since the generation
    if problem:
        return problem, version, content
    latest = read(erp.get_financial_statements(period=version["period"]), "statements")
    if latest is None or latest["version_id"] != version["version_id"]:
        return "a newer statements version exists", version, content
    if statements_content_hash(content) != version["content_hash"]:
        return "the statements computed from the books now differ from the version", version, content
    position = read(erp.get_gl_position(version["period"], version["entity_id"]), "position")
    if not version["gl_position"] or position != version["gl_position"]:
        return "the ledger changed since the statements version was generated", version, content
    problem = _package_problem(
        payload["disclosure_package_id"], version, answer["references"], erp, context["case_id"])
    return problem, version, content


def _review_problem(version_id: str, erp: Any, context: Mapping[str, Any]) -> str:
    """Why there is no passing independent review of this statements version (``""`` when there is)."""
    case_id = context["case_id"]
    if not chain.verify(case_id).ok:
        return "the evidence chain of the case does not verify"
    generated: int | None = None
    review: tuple[int, Mapping[str, Any]] | None = None
    for index, record in enumerate(chain.read(case_id, kinds=["execution", "independent_review"])):
        if record["kind"] == "execution":
            data = chain.full_data(record)
            if data.get("action_type") == _GENERATE and (data.get("erp_refs") or {}).get("document_id") == version_id:
                generated = index
        elif record.get("step_id") == _REVIEWED_STEP:
            review = (index, record)
    if generated is None:
        return "the chain does not show the execution that generated the statements version"
    if review is None or review[0] <= generated:
        return "no independent review of the financial statements step follows this version"
    reviewer = context["roster"].get((review[1].get("actor") or {}).get("id")) or {}
    if reviewer.get("kind") != "verifiers":
        return "the latest review is not by a verifier of the roster"
    data = chain.full_data(review[1])  # a long review is stored as a blob
    if data.get("verdict") != "pass":
        return "the latest independent review did not pass"
    version = read(erp.get_financial_statements(version_id), "statements")
    if version is None:
        return "the statements version does not exist"
    wanted = {"document_type": _REVIEWED_DOCUMENT, "document_id": version_id, "content_hash": version["content_hash"]}
    listed = data.get("reviewed")
    if not isinstance(listed, list) or not any(
        isinstance(entry, Mapping) and all(entry.get(key) == value for key, value in wanted.items()) for entry in listed
    ):
        return "the latest independent review does not list this statements version with its current content hash"
    return ""


def _open_exceptions(context: Mapping[str, Any]) -> int:
    return len(context["tracker"].search_items("exception", ["open"], case_id=context["case_id"])["items"])


def _unexplained(content: Mapping[str, Any] | None, erp: Any, context: Mapping[str, Any]) -> int | None:
    """Material variances without an acceptable explanation; ``None`` when the statements cannot be computed."""
    if content is None or content["material_variances"] is None:
        return None
    explained = {
        item["line"] for item in content["variance_explanations"]
        if not _explanation_problem(item, content, erp, context)
    }
    return sum(1 for variance in content["material_variances"] if variance["line"] not in explained)


def _grni_problem(version: Mapping[str, Any] | None, erp: Any) -> str:
    """Why the accrual of goods received but not invoiced is not the one of the period's basis (``""`` when it is).
    A balance or a basis that cannot be read is a problem; a period without such goods has a basis of 0."""
    run = None if version is None else read(erp.get_document("close_run", version["close_run_id"]), "document")
    if run is None or not run["entities"]:
        return "the companies of the close run cannot be read"
    account = ADJUSTMENT_ACCOUNTS[_GRNI][0]
    for entity in run["entities"]:
        balance = read(erp.get_account_balance(account, run["period"], entity), "balance")
        basis = read(erp.get_calculation_basis(_GRNI, run["period"], entity), "amount_twd")
        if balance is None or basis is None:
            missing = f"the balance of {account}" if balance is None else "the goods received not invoiced basis"
            return f"{missing} of {entity} for {run['period']} cannot be read"
        if money(number(balance)) != money(number(basis)):
            return (f"account {account} of {entity} has {balance} through {run['period']}, but the goods received not "
                    f"invoiced basis is {basis}")
    return ""


def _signed_hash(payload: Mapping[str, Any], erp: Any) -> str | None:
    return read(  # type: ignore[no-any-return]
        erp.get_signed_content_hash(payload["statements_version_id"], payload["disclosure_package_id"]),
        "content_hash")


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any]
) -> dict[str, Any]:
    _, _, content = _versions(payload, erp, rules, context)
    return {
        "content_hash": _signed_hash(payload, erp),
        "independent_review_passed": not _review_problem(payload["statements_version_id"], erp, context),
        "open_exceptions": _open_exceptions(context),
        "unexplained_material_variances": _unexplained(content, erp, context),
    }


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any],
) -> list[InvariantResult]:
    versions, version, content = _versions(payload, erp, rules, context)
    if not versions and _signed_hash(payload, erp) is None:
        versions = "the stored content of the two versions cannot be read or does not match its hash"
    review = _review_problem(payload["statements_version_id"], erp, context)
    count = _open_exceptions(context)
    exceptions = f"the case has {count} open exception(s)" if count else ""
    unexplained = _unexplained(content, erp, context)
    if unexplained is None:
        variances = "the material variances cannot be determined from the books"
    else:
        variances = f"{unexplained} material variance(s) are not explained" if unexplained else ""
    return [
        InvariantResult(name, not problem, problem)
        for name, problem in (
            ("versions_current", versions),
            ("independent_review_passed", review),
            ("no_open_exceptions", exceptions),
            ("variances_explained", variances),
            ("grni_accrual_agrees", _grni_problem(version, erp)),
        )
    ]


def approval_facts(record: Mapping[str, Any]) -> dict[str, Any]:
    """Who approved, for the ERP write; an approval that is not a person's decision gives none (the write refuses)."""
    approval = record.get("approval") or {}
    if approval.get("decision") != "approved":
        return {"signed_by": None, "signed_role": None}
    return {"signed_by": approval.get("decided_by"), "signed_role": record["gate"]["approver_role"]}


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    stored = read(erp.get_document("statements_signoff", erp_refs.get("document_id")), "document")
    if stored is None:
        return VerificationResult(False, "the sign-off is not in the ERP")
    if stored["status"] != "active" or any(
        stored[name] != payload[name] for name in ("statements_version_id", "disclosure_package_id")
    ):
        return VerificationResult(False, "the sign-off is not an active sign-off of the two versions")
    if stored["content_hash"] != derived["content_hash"] or _signed_hash(payload, erp) != derived["content_hash"]:
        return VerificationResult(False, "the signed content is not the content that was checked")
    if not str(stored["signed_by"]).startswith("human:") or not stored["signed_role"]:
        return VerificationResult(False, "the signing human is not recorded on the sign-off")
    if not stored["gl_position"]:
        return VerificationResult(False, "the ledger position is not recorded on the sign-off")
    return VerificationResult(True)
