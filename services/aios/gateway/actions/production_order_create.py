"""Fail-closed stub of the action production_order.create (XAIOS-65): not implemented yet, every call is NOT_IMPLEMENTED."""

from __future__ import annotations

from aios.gateway.actions._stub import make_stub

STUB = True
DERIVED = ['estimated_cost_twd', 'shortage_qty']
INVARIANTS = ['quantity_equals_shortage', 'no_duplicate_production']

derive, check_invariants, verify = make_stub("production_order.create")
