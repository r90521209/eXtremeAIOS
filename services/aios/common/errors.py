"""Standard tool error codes and the error envelope (services-overview section 3, rule 3).

The codes are exactly the union of what the contracts declare: every
``tools.<name>.errors`` list and every ``error_handling.retryable`` list in
``contracts/*.tools.yaml``. :func:`compare_with_contracts` checks both directions, so
adding a code to a contract (or here) without the other makes the unit tests fail.

Public API:

- ``ERROR_CODES``: frozenset of all error codes.
- ``RETRYABLE``: frozenset of the codes a caller may retry.
- ``error_envelope(code, message) -> dict``:
  ``{"error": {"code": ..., "message": ..., "retryable": bool}}``; ``retryable`` is
  derived from the code. Unknown code or blank message raises ``ValueError``.
- ``ToolError(code, message)``: exception carrying the same data; ``to_envelope()``.
- ``contract_error_codes(contracts_dir) -> (codes, retryable)`` and
  ``compare_with_contracts(contracts_dir, codes, retryable) -> list[str]``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

__all__ = [
    "CONTRACTS_DIR",
    "ERROR_CODES",
    "RETRYABLE",
    "ToolError",
    "compare_with_contracts",
    "contract_error_codes",
    "error_envelope",
]

CONTRACTS_DIR = Path(__file__).resolve().parents[3] / "contracts"

RETRYABLE: frozenset[str] = frozenset(
    {
        "ERP_UNAVAILABLE",
        "TIMEOUT",
        "TRACKER_UNAVAILABLE",
    }
)

ERROR_CODES: frozenset[str] = frozenset(
    {
        "ACTOR_MISMATCH",
        "ALREADY_CLAIMED",
        "AUTONOMY_LEVEL",
        "CHAIN_BROKEN",
        "CONFLICT",
        "DEPENDENCIES_NOT_MET",
        "ERP_UNAVAILABLE",
        "EXIT_CRITERIA_EVIDENCE_MISSING",
        "EXPIRED",
        "FORBIDDEN_TYPE",
        "INVALID_STATUS",
        "INTERNAL_ERROR",
        "INVALID_TRANSITION",
        "NOT_APPROVED",
        "NOT_FOUND",
        "NOT_IMPLEMENTED",
        "NOT_IN_ROSTER",
        "NOT_SIMULATED",
        "OPEN_ITEMS_REMAIN",
        "ROLE_MISMATCH",
        "SCHEMA_VIOLATION",
        "SEPARATION_OF_DUTIES",
        "SIMULATION_EXPIRED",
        "STEP_NOT_CLAIMED",
        "SUSPENDED",
        "TIMEOUT",
        "TRACKER_UNAVAILABLE",
        "UNKNOWN_ACTION",
        "UNKNOWN_STEP",
    }
)


def error_envelope(code: str, message: str) -> dict[str, Any]:
    """Return the standard error result for a tool call."""
    if not isinstance(code, str) or code not in ERROR_CODES:
        raise ValueError(f"unknown error code {code!r}; use one declared in contracts/*.tools.yaml")
    if not isinstance(message, str) or not message.strip():
        raise ValueError(f"error message must be a non-blank string, got {message!r}")
    return {"error": {"code": code, "message": message, "retryable": code in RETRYABLE}}


class ToolError(Exception):
    """A tool failure that is returned to the caller as data, not as a stack trace."""

    def __init__(self, code: str, message: str) -> None:
        error_envelope(code, message)  # validates code and message
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.retryable = code in RETRYABLE

    def to_envelope(self) -> dict[str, Any]:
        return error_envelope(self.code, self.message)


def contract_error_codes(contracts_dir: Path = CONTRACTS_DIR) -> tuple[frozenset[str], frozenset[str]]:
    """Return (all codes, retryable codes) declared in ``contracts_dir/*.tools.yaml``."""
    codes: set[str] = set()
    retryable: set[str] = set()
    for path in sorted(Path(contracts_dir).glob("*.tools.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for tool in (data.get("tools") or {}).values():
            codes.update((tool or {}).get("errors") or [])
        declared_retryable = (data.get("error_handling") or {}).get("retryable") or []
        retryable.update(declared_retryable)
        codes.update(declared_retryable)
    return frozenset(codes), frozenset(retryable)


def compare_with_contracts(
    contracts_dir: Path = CONTRACTS_DIR,
    codes: frozenset[str] = ERROR_CODES,
    retryable: frozenset[str] = RETRYABLE,
) -> list[str]:
    """Return one line per difference between ``codes``/``retryable`` and the contracts."""
    contract_codes, contract_retryable = contract_error_codes(contracts_dir)
    problems = []
    for code in sorted(contract_codes - codes):
        problems.append(f"{code}: declared in contracts but missing from ERROR_CODES")
    for code in sorted(codes - contract_codes):
        problems.append(f"{code}: in ERROR_CODES but not declared in any contract")
    for code in sorted(contract_retryable - retryable):
        problems.append(f"{code}: retryable in contracts but missing from RETRYABLE")
    for code in sorted(retryable - contract_retryable):
        problems.append(f"{code}: in RETRYABLE but not retryable in any contract")
    return problems
