"""Shared helper of the fail-closed stub action modules (XAIOS-65).

A stub stands in for an action that is in the catalog but has no implementation yet. Every
function raises ``ToolError("NOT_IMPLEMENTED", ...)``, so ``simulate_action`` fails before any
action request, evidence record or ERP call exists. A stub module is::

    from aios.gateway.actions._stub import make_stub

    STUB = True
    DERIVED = [...]      # the derived field names actions.yaml declares for the action
    INVARIANTS = [...]   # the invariant ids actions.yaml declares for the action
    derive, check_invariants, verify = make_stub("<action type>")
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, NoReturn

from aios.common.errors import ToolError

__all__ = ["make_stub"]


def make_stub(action_type: str) -> tuple[Callable[..., NoReturn], Callable[..., NoReturn], Callable[..., NoReturn]]:
    """Return ``(derive, check_invariants, verify)`` that all fail with NOT_IMPLEMENTED."""

    def _fail(*args: Any, **kwargs: Any) -> NoReturn:
        raise ToolError(
            "NOT_IMPLEMENTED",
            f"The action '{action_type}' is not implemented yet, so nothing was done. Open an exception work item.",
        )

    def derive(payload: Any, erp: Any, rules: Any) -> NoReturn:
        _fail()

    def check_invariants(payload: Any, derived: Any, erp: Any, rules: Any) -> NoReturn:
        _fail()

    def verify(payload: Any, derived: Any, erp_refs: Any, erp: Any) -> NoReturn:
        _fail()

    return derive, check_invariants, verify
