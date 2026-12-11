"""Fail-closed stub of the action payment.apply (XAIOS-65): not implemented yet, every call is NOT_IMPLEMENTED."""

from __future__ import annotations

from aios.gateway.actions._stub import make_stub

STUB = True
DERIVED = ['match_confidence', 'difference_twd']
INVARIANTS = ['receipt_unapplied', 'same_customer', 'not_over_apply']

derive, check_invariants, verify = make_stub("payment.apply")
