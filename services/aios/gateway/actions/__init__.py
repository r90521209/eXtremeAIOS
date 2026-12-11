"""aios.gateway.actions package (layout: docs/specs/services-overview.md section 2).

One module per action, ``aios.gateway.actions.<action type with "." as "_">``, exporting the pure
functions of docs/specs/gateway.md section 6 (``verify`` is used from execution on)::

    derive(payload, erp, rules) -> dict
    check_invariants(payload, derived, erp, rules) -> list[InvariantResult | mapping]
    verify(payload, derived, erp_refs, erp) -> VerificationResult | mapping   # read-back after the write

``derive`` returns exactly the fields ``actions.yaml`` declares under ``derived``.
``check_invariants`` reports each declared invariant once; a result is an
:class:`InvariantResult` or a mapping with ``id``, ``passed`` (a real boolean) and optionally
``detail``. A module may raise ``ToolError`` with ``ERP_UNAVAILABLE``, ``TIMEOUT`` or
``TRACKER_UNAVAILABLE``; anything else is an ``INTERNAL_ERROR`` of the call.
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["InvariantResult", "VerificationResult"]


@dataclass(frozen=True)
class InvariantResult:
    """The outcome of one invariant check; ``detail`` is a sentence a person can read."""

    id: str
    passed: bool
    detail: str = ""


@dataclass(frozen=True)
class VerificationResult:
    """The outcome of the read-back after an ERP write; ``detail`` says what differed."""

    passed: bool
    detail: str = ""
