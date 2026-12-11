"""Fail-closed stub of the action stock.reserve (XAIOS-65): not implemented yet, every call is NOT_IMPLEMENTED."""

from __future__ import annotations

from aios.gateway.actions._stub import make_stub

STUB = True
DERIVED = ['available_qty', 'shortage_qty']
INVARIANTS = ['order_released', 'not_over_reserve']

derive, check_invariants, verify = make_stub("stock.reserve")
