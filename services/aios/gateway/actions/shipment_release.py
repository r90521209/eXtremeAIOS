"""Fail-closed stub of the action shipment.release (XAIOS-65): not implemented yet, every call is NOT_IMPLEMENTED."""

from __future__ import annotations

from aios.gateway.actions._stub import make_stub

STUB = True
DERIVED = ['credit_status', 'reserved_qty']
INVARIANTS = ['stock_reserved', 'ship_to_is_customer_address', 'partial_policy']

derive, check_invariants, verify = make_stub("shipment.release")
