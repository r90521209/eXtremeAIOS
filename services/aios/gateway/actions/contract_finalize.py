"""Fail-closed stub of the action contract.finalize (XAIOS-65): not implemented yet, every call is NOT_IMPLEMENTED."""

from __future__ import annotations

from aios.gateway.actions._stub import make_stub

STUB = True
DERIVED = ['deviates_from_quote']
INVARIANTS = ['quote_accepted', 'terms_match_quote']

derive, check_invariants, verify = make_stub("contract.finalize")
