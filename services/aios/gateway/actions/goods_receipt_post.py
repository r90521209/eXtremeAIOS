"""Action ``goods_receipt.post``: the received quantities are the delivery note's, never the payload (XAIOS-183).

The payload names only the purchase order and the delivery note. The ERP write copies the quantities from the note.

Derived facts (the approval gate reads ``short_qty`` and ``over_qty``):

- ``received_qty``: the quantity on the delivery note;
- ``open_po_qty``: the quantity of the purchase order that is still open;
- ``short_qty``: how much of the open quantity this delivery leaves undelivered (0 when it covers it);
- ``over_qty``: how much this delivery exceeds the open quantity (0 when it does not).

A value that cannot be computed is ``None``; a missing fact counts as met in the gate, so a delivery that cannot
be assessed needs the procurement manager. The invariant ``not_over_receive`` is looser than ``over_qty``: the
delivery may exceed the open quantity by up to ``rules.receiving.over_delivery_tolerance_pct``.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import number, period_open, read

__all__ = ["PAYLOAD_SCHEMA", "check_invariants", "derive", "verify"]

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"po_id": _TEXT, "delivery_note_id": _TEXT},
    "required": ["po_id", "delivery_note_id"],
    "additionalProperties": False,
}

_NONE = {"received_qty": None, "open_po_qty": None, "short_qty": None, "over_qty": None}


def _documents(payload: Mapping[str, Any], erp: Any) -> tuple[Any, Any]:
    order = read(erp.get_document("purchase_order", payload["po_id"]), "document")
    note = read(erp.get_document("delivery_note", payload["delivery_note_id"]), "document")
    return order, note


def _received(note: Mapping[str, Any]) -> Decimal:
    return sum((number(line["qty"]) for line in note["lines"]), Decimal(0))


def derive(payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> dict[str, Any]:
    order, note = _documents(payload, erp)
    if order is None or note is None:
        return dict(_NONE)
    try:
        received, open_qty = _received(note), number(order["open_qty"])
    except (InvalidOperation, KeyError, TypeError, ValueError):
        return dict(_NONE)
    return {
        "received_qty": received,
        "open_po_qty": open_qty,
        "short_qty": max(open_qty - received, Decimal(0)),
        "over_qty": max(received - open_qty, Decimal(0)),
    }


def check_invariants(
    payload: Mapping[str, Any], derived: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]
) -> list[InvariantResult]:
    order, note = _documents(payload, erp)
    matches = order is not None and note is not None and (
        note["po_id"] == order["id"] and note["supplier_id"] == order["supplier_id"]
    )
    on_order = matches and {line["material_id"] for line in note["lines"]} <= {line["material_id"] for line in order["lines"]}
    received, open_qty = derived.get("received_qty"), derived.get("open_po_qty")
    if received is None or open_qty is None:
        within, within_detail = False, "the received or the open quantity cannot be determined"
    else:
        limit = number(open_qty) * (1 + number(rules["receiving"]["over_delivery_tolerance_pct"]) / 100)
        within = number(received) <= limit
        within_detail = "" if within else "the delivery exceeds the open order quantity by more than the tolerance"
    receipts = (
        read(erp.search_documents("goods_receipt", {"delivery_note_id": payload["delivery_note_id"]}), "documents")
        if note is not None
        else []
    )
    # The receipt is dated by the ERP clock (without a clock row, by the delivery), so that month takes the journal.
    open_ok, open_detail = period_open(erp, without_clock=None if note is None else note.get("delivered_at"))
    return [
        InvariantResult("period_open", open_ok, open_detail),
        InvariantResult(
            "delivery_note_for_po",
            bool(matches),
            "" if matches else "the delivery note does not reference this purchase order and its supplier",
        ),
        InvariantResult(
            "quantities_from_delivery_note",
            bool(on_order),
            "" if on_order else "the delivery note quantities cannot be taken: a line is not on the purchase order",
        ),
        InvariantResult("not_over_receive", within, within_detail),
        InvariantResult(
            "not_already_received",
            not receipts,
            "" if not receipts else "the delivery note has a goods receipt already",
        ),
    ]


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    receipt = read(erp.get_document("goods_receipt", erp_refs.get("document_id")), "document")
    if receipt is None:
        return VerificationResult(False, "the goods receipt is not in the ERP")
    _, note = _documents(payload, erp)
    if note is None or receipt["delivery_note_id"] != note["id"] or receipt["po_id"] != payload["po_id"]:
        return VerificationResult(False, "the goods receipt does not reference the delivery note and the order")
    received = derived.get("received_qty")
    if received is None or sum((number(line["qty"]) for line in receipt["lines"]), Decimal(0)) != number(received):
        return VerificationResult(False, "the received quantity differs from the delivery note")
    for line in receipt["lines"]:
        material = read(erp.get_material(line["material_id"]), "material")
        if material is None or number(material["stock"]["in_inspection"]) < number(line["qty"]):
            return VerificationResult(False, f"the stock in quality inspection of {line['material_id']} did not increase")
    return VerificationResult(True)
