"""Fail-closed stub of the action revenue.recognize (XAIOS-65): not implemented yet, every call is NOT_IMPLEMENTED."""

from __future__ import annotations

from aios.gateway.actions._stub import make_stub

STUB = True
DERIVED = ['recognized_twd', 'trigger_met']
INVARIANTS = ['trigger_met', 'not_already_recognized', 'amount_ex_vat', 'period_open']

derive, check_invariants, verify = make_stub("revenue.recognize")
