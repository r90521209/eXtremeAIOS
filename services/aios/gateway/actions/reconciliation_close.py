"""Fail-closed stub of the action reconciliation.close (XAIOS-65): not implemented yet, every call is NOT_IMPLEMENTED."""

from __future__ import annotations

from aios.gateway.actions._stub import make_stub

STUB = True
DERIVED = ['open_difference_twd']
INVARIANTS = ['chain_complete']

derive, check_invariants, verify = make_stub("reconciliation.close")
