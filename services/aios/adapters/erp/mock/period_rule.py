"""Whether an accounting period takes postings (XAIOS-337, D82). CONTROL CHAIN.

The one copy of the rule for O2C and P2P postings: each of their ledger writes (the bank confirmation included) asks
it inside its own transaction before its first write, and the gateway reads the same answer (``get_posting_status``)
for its ``period_open`` invariant. The R2R postings and ``late-posting`` use their own, stricter checks; R2R reversals
share :func:`period_status`. Only reads; it runs on the caller's connection.

These documents carry no company: their ledger rows take the default of ``gl_entries.entity_id``. A tenant whose
parent company is another one is refused every such posting, because its parent's periods would not be the ones the
rows land in.

``locked`` takes none; ``open`` and ``closing`` do (a posting during the close is caught by the sign-off's ledger
position, scenario R15). A period the table does not hold takes postings unless the same company has a LATER locked
period (Q1 A). Anything that cannot be told is a refusal, never an open period.
"""

from __future__ import annotations

import re
import sqlite3

__all__ = ["LEDGER_ENTITY", "ledger_posting_refusal", "period_status", "posting_refusal"]

LEDGER_ENTITY = "E-TW01"  # the default of gl_entries.entity_id (schema.sql)
_PERIOD = re.compile(r"[0-9]{4}-(0[1-9]|1[0-2])")


def ledger_posting_refusal(connection: sqlite3.Connection, period: str) -> str | None:
    """Why ``period`` takes no O2C or P2P posting; ``None`` when it does."""
    # The parent company (role ``parent``, as close.initiate finds it) must be the one and the one the rows take.
    parents = [row[0] for row in connection.execute("SELECT id FROM main.entities WHERE role = 'parent'")]
    if parents != [LEDGER_ENTITY]:
        return f"the parent company is not exactly {LEDGER_ENTITY!r}, so the period cannot be checked"
    return posting_refusal(connection, period, LEDGER_ENTITY)


def period_status(connection: sqlite3.Connection, period: str, entity: str) -> str | None:
    """The status of the period of the company; ``None`` when the table does not hold it."""
    row = connection.execute(
        "SELECT status FROM main.periods WHERE period = ? AND entity_id = ?", (period, entity)
    ).fetchone()
    return None if row is None else str(row[0])


def posting_refusal(connection: sqlite3.Connection, period: str, entity: str) -> str | None:
    """Why ``period`` of ``entity`` takes no postings; ``None`` when it does."""
    if not _PERIOD.fullmatch(period):  # the comparison with later periods needs the one spelling
        return f"{period!r} of entity {entity!r} is not a period like 2026-10"
    status = period_status(connection, period, entity)
    if status in ("open", "closing"):
        return None
    if status is not None:
        return f"period {period} of entity {entity!r} is {status}"
    later = connection.execute(
        "SELECT MIN(period) FROM main.periods WHERE entity_id = ? AND status = 'locked' AND period > ?",
        (entity, period),
    ).fetchone()[0]
    if later is None:
        return None
    return f"period {period} of entity {entity!r} counts as locked: the later period {later} is locked"
