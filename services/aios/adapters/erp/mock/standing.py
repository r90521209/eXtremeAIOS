"""Whether the ledger still holds the posting of a reference (XAIOS-232).

A compensation adds the mirrored lines and removes nothing, so "a line exists" no longer means "posted": the posting
stands while some account of the reference has a net balance. The gateway side has the same rule in
``aios.gateway.actions._common.posting_stands``.
"""

from __future__ import annotations

__all__ = ["standing_posting"]


def standing_posting(reference: str) -> str:
    """SQL that has rows while the posting of ``reference`` stands; ``reference`` is SQL text, never a value."""
    return (
        f"SELECT 1 FROM main.gl_entries g WHERE g.reference_id = {reference} "
        "GROUP BY g.account_id HAVING ROUND(SUM(g.debit) - SUM(g.credit), 2) <> 0"
    )
