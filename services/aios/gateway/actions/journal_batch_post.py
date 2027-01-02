"""Action ``journal_batch.post``: the validated batch of the close run to the ledger, all or nothing (R2R step 6).

The batch is every parked journal of the run and every parked reversal of its period and entities
(:func:`aios.gateway.actions._r2r.parked`). Separation of duties from ``journal.park`` and
``adjusting_journal.post`` is declared in the action catalog and checked by the gateway at submit, not here. A parked
reversal was produced in the case of an earlier period, so :func:`produced_elsewhere` names the journals whose
producer the gateway must also look up in its own action records (XAIOS-335).

- ``validated_unchanged``: the report is active, of this run, and covers exactly the parked journals, each with its
  current content hash;
- ``validation_current``: the report is of this run, active and without errors. Its warnings are accepted: a report
  exists only when ``journal_batch.validate`` passed its approval gate;
- ``subledgers_closed``: every tenant subledger of every entity of the run is closed for the period, by this run (a
  close left behind by a cancelled run does not count);
- ``period_closing``: the run is active, belongs to the requesting case, and every entity's period is closing under it;
- ``atomic``: there is something to post and every journal balances; the ERP write posts the batch in one transaction
  and checks its integrity again.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from aios.gateway.actions import InvariantResult, VerificationResult
from aios.gateway.actions._common import money, number, read
from aios.gateway.actions._r2r import (
    SEARCH_LIMIT,
    close_run,
    line_total,
    parked,
    tenant_list,
)

__all__ = ["NEEDS_CONTEXT", "PAYLOAD_SCHEMA", "check_invariants", "derive", "produced_elsewhere", "verify"]

NEEDS_CONTEXT = True  # the case id: the close run must belong to the requesting case

_TEXT = {"type": "string", "minLength": 1}
PAYLOAD_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"close_run_id": _TEXT, "validation_report_id": _TEXT},
    "required": ["close_run_id", "validation_report_id"],
    "additionalProperties": False,
}


def _batch(payload: Mapping[str, Any], erp: Any) -> tuple[Mapping[str, Any] | None, list[dict[str, Any]] | None]:
    run = read(erp.get_document("close_run", payload["close_run_id"]), "document")
    return run, parked(erp, run) if run is not None else None


def produced_elsewhere(payload: Mapping[str, Any], erp: Any) -> list[tuple[str, str]] | None:
    """The documents of the batch that another action produced, as ``(action type, document id)``: for each reversal,
    the journal it reverses, posted by ``adjusting_journal.post``. ``None`` when the batch cannot be read completely."""
    _, journals = _batch(payload, erp)
    if journals is None:
        return None
    return [("adjusting_journal.post", j["reverses_journal_id"]) for j in journals if j["reverses_journal_id"]]


def derive(
    payload: Mapping[str, Any], erp: Any, rules: Mapping[str, Any], *, context: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    _, journals = _batch(payload, erp)
    if journals is None:
        return {"batch_amount_twd": None, "journal_count": None, "contains_manual": None, "touches_sensitive_account": None}
    sensitive = tenant_list(rules, "sensitive_accounts")
    touches = None
    if sensitive is not None:
        touches = any(line["account_id"] in sensitive for journal in journals for line in journal["lines"])
    return {
        "batch_amount_twd": money(sum((number(j["amount_twd"]) for j in journals), Decimal(0))),
        "journal_count": len(journals),
        "contains_manual": any(j["template_id"] is None for j in journals),
        "touches_sensitive_account": touches,
    }


def _open_subledgers(run: Mapping[str, Any], erp: Any, rules: Mapping[str, Any]) -> str:
    subledgers = tenant_list(rules, "subledgers")
    if not subledgers:
        return "the tenant subledgers are not configured"
    still_open = []
    for entity in run["entities"]:
        for name in subledgers:
            summary = erp.get_subledger_summary(name, run["period"], entity)
            if read(summary, "status") != "closed" or summary["close_run_id"] != run["id"]:
                still_open.append(f"{entity}/{name}")
    return f"these subledgers are not closed under this run: {', '.join(still_open)}" if still_open else ""


def check_invariants(
    payload: Mapping[str, Any],
    derived: Mapping[str, Any],
    erp: Any,
    rules: Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
) -> list[InvariantResult]:
    run, period_problem = close_run(erp, payload["close_run_id"], (context or {}).get("case_id"))
    _, journals = _batch(payload, erp)
    report = read(erp.get_document("validation_report", payload["validation_report_id"]), "document")

    current = ""
    if report is None or run is None or report["close_run_id"] != run["id"]:
        current = "there is no validation report of this close run with this id"
    elif report["status"] != "active":
        current = f"the validation report is {report['status']}"
    elif report["errors"]:
        current = "the validation report has errors"

    unchanged = current
    if not unchanged and report is not None:
        covered = {entry["journal_id"]: entry["content_hash"] for entry in report["journals"]}
        if journals is None or covered != {j["id"]: j["content_hash"] for j in journals}:
            unchanged = "the parked journals changed since the validation report; validate the batch again"

    subledgers = _open_subledgers(run, erp, rules) if run is not None else "the close run does not exist"
    if not period_problem and run is not None:
        for entity in run["entities"]:
            periods = read(erp.get_period(run["period"], entity), "periods")
            if not periods or periods[0]["status"] != "closing" or periods[0]["close_run_id"] != run["id"]:
                period_problem = f"the period {run['period']} of {entity} is not closing under this run"

    complete = bool(journals) and all(
        line_total(j["lines"], "debit") == line_total(j["lines"], "credit") == number(j["amount_twd"]) for j in journals or []
    )
    return [
        InvariantResult("validated_unchanged", not unchanged, unchanged),
        InvariantResult("validation_current", not current, current),
        InvariantResult("subledgers_closed", not subledgers, subledgers),
        InvariantResult("period_closing", not period_problem, period_problem),
        InvariantResult("atomic", complete, "" if complete else "there is no complete, balanced batch to post"),
    ]


def _reversal_in_ledger(journal: Mapping[str, Any], entries: list[Mapping[str, Any]]) -> bool:
    """Whether the ledger holds a posted reversal exactly, line by line.

    The batch compensation returns a reversal to parked, so it can be posted more than once: posting ``n`` is the
    entry ``<id>`` (``<id>-n`` from the second on) and its compensation is ``REV-<id>`` (``REV-<id>-n``). Every posting
    but the last must have exactly its compensation, the last has none, and no other line may carry the reference.
    """
    compensated = len({entry["entry_no"] for entry in entries if entry["entry_no"].startswith("REV-")})
    expected: Counter[tuple[Any, ...]] = Counter()
    for posting in range(1, compensated + 2):
        entry_no = journal["id"] if posting == 1 else f"{journal['id']}-{posting}"
        for line in journal["lines"]:
            debit, credit = number(line["debit"]), number(line["credit"])
            expected[entry_no, journal["period"], line["account_id"], debit, credit] += 1
            if posting <= compensated:
                expected[f"REV-{entry_no}", journal["period"], line["account_id"], credit, debit] += 1
    return expected == Counter(
        (e["entry_no"], e["period"], e["account_id"], number(e["debit"]), number(e["credit"])) for e in entries)


def verify(payload: Mapping[str, Any], derived: Mapping[str, Any], erp_refs: Mapping[str, Any], erp: Any) -> VerificationResult:
    run = read(erp.get_document("close_run", payload["close_run_id"]), "document")
    if run is None:
        return VerificationResult(False, "the close run is not in the ERP")
    posted = read(erp.search_journals(run["period"], status="posted", limit=SEARCH_LIMIT), "journals")
    batch = [j for j in posted if j["batch_id"] == erp_refs.get("document_id")]
    if len(batch) != derived["journal_count"]:
        return VerificationResult(False, f"{len(batch)} journals of the batch are posted, not {derived['journal_count']}")
    for journal in batch:
        entries = read(erp.get_gl_entries(reference_id=journal["id"]), "entries")
        amount = money(number(journal["amount_twd"]))
        if journal["reverses_journal_id"]:
            differs = not _reversal_in_ledger(journal, entries)
        else:
            differs = money(line_total(entries, "debit")) != amount or money(line_total(entries, "credit")) != amount
        if differs:
            return VerificationResult(False, f"the ledger entries of {journal['id']} differ from the journal")
    for entity in run["entities"]:
        if read(erp.get_trial_balance(run["period"], entity), "balanced") is not True:
            return VerificationResult(False, f"the trial balance of {entity} is not balanced")
    return VerificationResult(True)
