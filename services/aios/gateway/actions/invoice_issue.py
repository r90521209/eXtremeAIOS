"""Fail-closed stub of the action invoice.issue (XAIOS-65): not implemented yet, every call is NOT_IMPLEMENTED."""

from __future__ import annotations

from aios.gateway.actions._stub import make_stub

STUB = True
DERIVED = ['amount_twd', 'tax_twd', 'due_date']
INVARIANTS = ['shipment_released', 'amounts_computed_by_gateway']

derive, check_invariants, verify = make_stub("invoice.issue")
