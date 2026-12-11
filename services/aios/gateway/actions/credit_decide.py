"""Fail-closed stub of the action credit.decide (XAIOS-65): not implemented yet, every call is NOT_IMPLEMENTED."""

from __future__ import annotations

from aios.gateway.actions._stub import make_stub

STUB = True
DERIVED = ['exposure_twd', 'limit_twd', 'overdue_amount_twd', 'overdue_days_max']
INVARIANTS = ['release_within_limit', 'rationale_present']

derive, check_invariants, verify = make_stub("credit.decide")
