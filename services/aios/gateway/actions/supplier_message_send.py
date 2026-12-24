"""Action ``supplier_message.send``: the recipient is the vendor master's contact, the values are ERP values.

The variables must be exactly those the tenant's supplier template declares. For ``rfq_request`` and
``rfq_regret`` each value is compared with the ERP (contact name, RFQ id, deadline), so no free text reaches a
supplier through them. A request needs an open RFQ; a regret needs an awarded one and a losing supplier.
``purchase_order`` (XAIOS-182) is checked the same way against the purchase order: it must be an issued order of
this very supplier, and the contact name and promised date are those of the vendor master and the order.
``remittance_advice`` (XAIOS-185) goes only to the supplier of a bank payment the bank has confirmed
(``related_document_id``); the contact name, the supplier's invoice number, the paid amount and the confirmation
date are compared with the ERP. No variable carries a bank account.
``free_text`` goes to a person (tenant approval policy). Any other supplier template is refused (default deny).
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import InvalidOperation
from typing import Any

import yaml

from aios.common.context import REPO_ROOT, get_context
from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import number, read, unwrap
from aios.gateway.actions.supplier_payment_propose import ap_item

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "to_supplier_id": {"type": "string", "minLength": 1},
        "template": {"type": "string", "minLength": 1},
        "variables": {"type": "object"},
        "related_document_id": {"type": ["string", "null"]},
    },
    "required": ["to_supplier_id", "template", "variables", "related_document_id"],
    "additionalProperties": False,
}

_RFQ_TEMPLATES = ("rfq_request", "rfq_regret")


def _templates() -> Mapping[str, Any]:
    path = REPO_ROOT / "config" / "tenants" / get_context().tenant / "messages" / "templates.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data.get("supplier_templates") or {}


def _supplier(payload: Mapping[str, Any], erp: Any) -> Mapping[str, Any] | None:
    return read(erp.get_supplier(payload["to_supplier_id"]), "supplier")


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """``recipient_matches_supplier_contact``: the supplier exists and its master has a contact email."""
    supplier = _supplier(payload, erp)
    email = None if supplier is None else unwrap(supplier["contact_email"])
    return {"recipient_matches_supplier_contact": isinstance(email, str) and bool(email.strip())}


def _purchase_order_problem(payload: Mapping[str, Any], erp: Any) -> str:
    """The values of a ``purchase_order`` message are those of an issued order of this supplier."""
    variables, related = payload["variables"], payload["related_document_id"]
    order = None if related is None else read(erp.get_document("purchase_order", related), "document")
    if order is None or variables["po_id"] != order["id"]:
        return "related_document_id and po_id must both be the id of the purchase order"
    if order["status"] != "issued":
        return "purchase_order needs an issued purchase order"
    if order["supplier_id"] != payload["to_supplier_id"]:
        return "a purchase order goes only to its own supplier"
    supplier = _supplier(payload, erp)
    if supplier is None or variables["contact_name"] != unwrap(supplier["contact_name"]):
        return "contact_name must be the contact name of the vendor master"
    if variables["promised_date"] != order["promised_date"]:
        return "promised_date must be the promised date of the purchase order"
    return ""


def _remittance_problem(payload: Mapping[str, Any], erp: Any) -> str:
    """The values of a ``remittance_advice`` are those of a confirmed payment to this supplier."""
    variables, related = payload["variables"], payload["related_document_id"]
    payment = None if related is None else read(erp.get_document("bank_payment", related), "document")
    if payment is None:
        return "related_document_id must be the id of the bank payment"
    if payment["status"] != "confirmed":
        return "remittance_advice is sent only after the bank confirmed the payment"
    proposal = read(erp.get_document("payment_proposal", payment["proposal_id"]), "document")
    if proposal is None or proposal["supplier_id"] != payload["to_supplier_id"]:
        return "a remittance advice goes only to the paid supplier"
    item = ap_item(proposal["ap_item_id"], erp)
    invoice = None if item is None else read(erp.get_document("supplier_invoice", item["invoice_id"]), "document")
    supplier = _supplier(payload, erp)
    if supplier is None or variables["contact_name"] != unwrap(supplier["contact_name"]):
        return "contact_name must be the contact name of the vendor master"
    if invoice is None or variables["supplier_invoice_no"] != invoice["invoice_no"]:
        return "supplier_invoice_no must be the invoice number of the paid invoice"
    try:
        paid = number(variables["paid_twd"]) == number(payment["amount_twd"])
    except InvalidOperation:
        paid = False
    if not paid:
        return "paid_twd must be the amount of the bank payment"
    if variables["paid_date"] != str(payment["confirmed_at"])[:10]:
        return "paid_date must be the date the bank confirmed the payment"
    return ""


def _template_problem(payload: Mapping[str, Any], erp: Any) -> str:
    """Why the template and its variables are not acceptable; empty when they are."""
    name, variables = payload["template"], payload["variables"]
    template = _templates().get(name)
    if template is None:
        return "the template is not a tenant supplier message template"
    declared = set(template["variables"])
    if set(variables) != declared or not all(isinstance(v, str) and v.strip() for v in variables.values()):
        return f"the variables of {name} must be exactly these non-empty strings: {', '.join(sorted(declared))}"
    if name == "free_text":
        return ""
    if name == "purchase_order":
        return _purchase_order_problem(payload, erp)
    if name == "remittance_advice":
        return _remittance_problem(payload, erp)
    if name not in _RFQ_TEMPLATES:
        return f"{name} cannot be sent yet: its values cannot be checked against the ERP"
    related = payload["related_document_id"]
    rfq = None if related is None else read(erp.get_document("rfq", related), "document")
    if rfq is None or variables["rfq_id"] != rfq["id"]:
        return "related_document_id and rfq_id must both be the id of the RFQ"
    supplier = _supplier(payload, erp)
    if supplier is None or variables["contact_name"] != unwrap(supplier["contact_name"]):
        return "contact_name must be the contact name of the vendor master"
    if "quote_deadline" in declared and variables["quote_deadline"] != rfq["quote_deadline"]:
        return "quote_deadline must be the deadline of the RFQ"
    if name == "rfq_request" and rfq["status"] != "sent":
        return "rfq_request needs an RFQ that is still open"
    if name == "rfq_regret":
        if rfq["status"] != "awarded":
            return "rfq_regret needs an awarded RFQ"
        awarded = read(erp.get_document("supplier_quote", rfq["awarded_quote_id"]), "document")
        if awarded is None or awarded["supplier_id"] == payload["to_supplier_id"]:
            return "rfq_regret goes only to a supplier that lost an awarded RFQ"
    return ""


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    registered = derived.get("recipient_matches_supplier_contact") is True
    problem = _template_problem(payload, erp)
    return [
        InvariantResult(
            "recipient_is_registered_contact",
            registered,
            "" if registered else "the supplier does not exist or has no contact email in the master data",
        ),
        InvariantResult("template_exists", not problem, problem),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    document = read(erp.get_document("outbox_message", erp_refs.get("document_id")), "document")
    if document is None:
        return VerificationResult(False, "the message is not in the ERP outbox")
    if document.get("status") != "sent" or document.get("supplier_id") != payload["to_supplier_id"]:
        return VerificationResult(False, "the message is not recorded as sent to the supplier")
    return VerificationResult(True)
