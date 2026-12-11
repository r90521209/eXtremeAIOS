"""Fail-closed stub of the action report.publish (XAIOS-65): not implemented yet, every call is NOT_IMPLEMENTED."""

from __future__ import annotations

from aios.gateway.actions._stub import make_stub

STUB = True
DERIVED = ['report_total_twd', 'gl_total_twd']
INVARIANTS = ['ties_to_gl']

derive, check_invariants, verify = make_stub("report.publish")
