"""Action ``message.send``: the recipient is always the customer master's contact, never the agent's text."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import yaml

from aios.common.context import REPO_ROOT, get_context
from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import read, unwrap

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "to_customer_id": {"type": "string", "minLength": 1},
        "template": {"type": "string", "minLength": 1},
        "variables": {"type": "object"},
        "related_document_id": {"type": ["string", "null"]},
    },
    "required": ["to_customer_id", "template", "variables", "related_document_id"],
    "additionalProperties": False,
}


def _templates() -> set[str]:
    path = REPO_ROOT / "config" / "tenants" / get_context().tenant / "messages" / "templates.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return {*(data.get("templates") or {}), "free_text"}


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    """``recipient_matches_customer_contact``: the customer exists and its master has a contact email."""
    customer = read(erp.get_customer(payload["to_customer_id"]), "customer")
    email = unwrap(customer.get("contact_email")) if customer is not None else None
    return {"recipient_matches_customer_contact": isinstance(email, str) and bool(email.strip())}


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    registered = derived.get("recipient_matches_customer_contact") is True
    known = payload["template"] in _templates()
    return [
        InvariantResult(
            "recipient_is_registered_contact",
            registered,
            "" if registered else "the customer does not exist or has no contact email in the master data",
        ),
        InvariantResult("template_exists", known, "" if known else "the template is not a tenant message template"),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    document = read(erp.get_document("outbox_message", erp_refs.get("document_id")), "document")
    if document is None:
        return VerificationResult(False, "the message is not in the ERP outbox")
    if document.get("status") != "sent":
        return VerificationResult(False, f"the message status is {document.get('status')!r}, not sent")
    return VerificationResult(True)
