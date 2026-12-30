"""Demo command-line tool: ``python -m aios.tools.demo <command>`` (docs/specs/mock-erp.md section 7).

Commands: ``reset``, ``seed-period`` (R2R, XAIOS-203: loads the fixed dataset of one period after a reset), ``new-case``, ``advance``, ``customer-input accept-quote``, ``customer-input confirm-receipt``, ``customer-input customer-payment``, ``customer-input sign-contract``, ``customer-input complete-production``, ``show``. All but ``reset``
are thin wrappers over ``record_customer_input`` (the only door for customer-side input, D31) and the
simulated clock; ``show`` uses a read-only connection. The ``--quotation`` rule of ``accept-quote`` is
checked here before anything is written (D38).

``reset`` rebuilds the mock ERP database from the seed data and, with ``clock: simulated``, sets the
simulated clock to ``clock_start`` of the ERP adapter config (docs/specs/mock-erp.md section 5; without
``clock_start`` the reset is refused before anything is changed). The tenant comes only from the
run context (``AIOS_TENANT``); there is no ``--tenant`` option.

``--data-dir DIR`` (before the command) names the data root and sets ``AIOS_DATA_DIR`` for this
process, so a human can act on a recorded real run without setting ``AIOS_*`` variables in the
shell. When ``AIOS_TENANT`` is unset it then defaults to the demo tenant (as the launcher does).

Exit codes: 0 success, 1 the command failed (nothing changed), 2 usage error,
4 invalid run context or storage configuration. Errors are one line on stderr.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import uuid
from collections.abc import Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from aios.adapters.erp.mock import db, read_tools, sim_clock
from aios.adapters.erp.mock.customer_input import record_customer_input
from aios.adapters.erp.mock.db import StorageConfigError, database_path
from aios.adapters.erp.mock.seed import SeedError, reset, seed_period
from aios.common.context import ContextError

__all__ = ["main"]

DEFAULT_TENANT = "demo-tw-mfg"
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_ENVIRONMENT = 4


def _clock_start() -> datetime | None:
    """``clock_start`` of the adapter config as an aware UTC time; None when the clock is real."""
    if sim_clock.clock_mode() == "real":
        return None
    try:
        raw = db.adapter_config()["world_simulation"]["clock_start"]
    except (KeyError, TypeError) as exc:
        raise SeedError(
            "world_simulation.clock_start is missing in the ERP adapter config"
        ) from exc
    try:
        start = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw))
    except ValueError as exc:
        raise SeedError(f"world_simulation.clock_start is not a time: {raw!r}") from exc
    return start.replace(tzinfo=UTC) if start.tzinfo is None else start.astimezone(UTC)


def _fail(message: str) -> int:
    print(f"error: {message}", file=sys.stderr)
    return EXIT_FAILED


def _transaction_id(given: str | None) -> str:
    return given if given is not None else f"demo-{uuid.uuid4().hex}"


def _record(
    input_type: str, fields: dict[str, str], source: dict[str, str]
) -> dict[str, object]:
    return record_customer_input(input_type, fields, source)


def _cmd_new_case(args: argparse.Namespace) -> int:
    source = {
        "type": "initial_inquiry",
        "entered_by": args.operator,
        "transaction_id": _transaction_id(args.transaction_id),
    }
    result = _record(
        "inquiry", {"customer_id": args.customer, "text": args.text}, source
    )
    if "error" in result:
        return _fail(_error_text(result))
    print(result["case_id"])
    return EXIT_OK


def _error_text(result: dict[str, object]) -> str:
    error = result["error"]
    assert isinstance(error, dict)
    return " ".join(str(error["message"]).split())


def _cmd_advance(args: argparse.Namespace) -> int:
    days, hours = args.days or 0.0, args.hours or 0.0
    if args.days is None and args.hours is None:
        print("error: give --days and/or --hours", file=sys.stderr)
        return EXIT_USAGE
    if days < 0 or hours < 0 or days + hours <= 0:
        print(
            "error: --days and --hours must not be negative and must move the time forward",
            file=sys.stderr,
        )
        return EXIT_USAGE
    new_time = sim_clock.advance(days=days, hours=hours)
    print(f"simulated time: {new_time.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}")
    return EXIT_OK


def _issued_quotations(case_id: str) -> list[str]:
    with closing(db.connect_readonly()) as con:
        rows = con.execute(
            "SELECT id FROM quotations WHERE case_id = ? AND status = 'issued' ORDER BY id",
            (case_id,),
        ).fetchall()
    return [row[0] for row in rows]


def _prior_quotation(transaction_id: str | None) -> tuple[str, str] | None:
    """(quotation, case) an earlier accept-quote with this transaction_id recorded, or None.

    Raises ValueError if the stored idempotency record is damaged.
    """
    if transaction_id is None:
        return None
    with closing(db.connect_readonly()) as con:
        row = con.execute(
            "SELECT result FROM idempotency WHERE key = ? AND operation = 'record_customer_input'",
            (f"customer_input:{transaction_id}",),
        ).fetchone()
    if row is None:
        return None
    try:
        result = json.loads(row[0]).get("result", {})
        related = result.get("related_document_id")
        case = result.get("case_id")
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(
            f"idempotency record of transaction id {transaction_id!r} is damaged"
        ) from exc
    if not isinstance(related, str):
        return None
    return related, case if isinstance(case, str) else ""


def _cmd_accept_quote(args: argparse.Namespace) -> int:
    issued = _issued_quotations(args.case)  # checked before any write
    try:
        found = _prior_quotation(args.transaction_id)
    except ValueError as exc:
        return _fail(str(exc))
    if found is not None:
        prior, prior_case = found
        if prior_case != args.case:
            return _fail(
                f"transaction id {args.transaction_id!r} was already used for case {prior_case!r}, "
                f"not {args.case!r}"
            )
        # A resend: the quotation is no longer issued. record_customer_input answers it from its own
        # idempotency record (or rejects the same id with other content); nothing new is written.
        if args.quotation is not None and args.quotation != prior:
            return _fail(
                f"transaction id {args.transaction_id!r} already accepted quotation {prior!r}, "
                f"not {args.quotation!r}"
            )
        quotation = prior
    elif args.quotation is not None:
        if args.quotation not in issued:
            return _fail(
                f"quotation {args.quotation!r} is not an issued quotation of case {args.case!r}"
            )
        quotation = args.quotation
    elif not issued:
        return _fail(f"case {args.case!r} has no issued quotation")
    elif len(issued) > 1:
        return _fail(
            f"case {args.case!r} has several issued quotations, give --quotation: {', '.join(issued)}"
        )
    else:
        quotation = issued[0]
    source = {
        "type": "demo_operator",
        "entered_by": args.operator,
        "transaction_id": _transaction_id(args.transaction_id),
    }
    result = _record("accept_quote", {"quotation_id": quotation}, source)
    if "error" in result:
        return _fail(_error_text(result))
    print(f"{result['event_type']} recorded for {quotation} (case {args.case})")
    return EXIT_OK


def _cmd_confirm_receipt(args: argparse.Namespace) -> int:
    source = {
        "type": "demo_operator",
        "entered_by": args.operator,
        "transaction_id": _transaction_id(args.transaction_id),
    }
    result = _record("confirm_receipt", {"shipment_id": args.shipment}, source)
    if "error" in result:
        return _fail(_error_text(result))
    print(f"{result['event_type']} recorded for {args.shipment} (case {result['case_id']})")
    return EXIT_OK


def _cmd_customer_payment(args: argparse.Namespace) -> int:
    source = {
        "type": "demo_operator",
        "entered_by": "demo-operator",
        "transaction_id": _transaction_id(args.transaction_id),
    }
    fields = {"customer_id": args.customer, "amount_twd": args.amount, "reference": args.reference}
    result = _record("customer_payment", fields, source)
    if "error" in result:
        return _fail(_error_text(result))
    print(f"{result['event_type']} recorded for {args.customer} (case {result['case_id']}, receipt {result['related_document_id']})")
    return EXIT_OK


def _cmd_sign_contract(args: argparse.Namespace) -> int:
    source = {
        "type": "demo_operator",
        "entered_by": args.operator,
        "transaction_id": _transaction_id(args.transaction_id),
    }
    result = _record("customer_contract_signature", {"case_id": args.case, "contract_id": args.contract}, source)
    if "error" in result:
        return _fail(_error_text(result))
    print(f"{result['event_type']} recorded for {args.contract} (case {args.case})")
    return EXIT_OK


def _cmd_complete_production(args: argparse.Namespace) -> int:
    source = {
        "type": "demo_operator",
        "entered_by": args.operator,
        "transaction_id": _transaction_id(args.transaction_id),
    }
    fields = {"case_id": args.case, "production_order_id": args.production_order}
    result = _record("production_completion", fields, source)
    if "error" in result:
        return _fail(_error_text(result))
    print(f"{result['event_type']} recorded for {args.production_order} (case {args.case})")
    return EXIT_OK


_DOCUMENT_TABLES = ("quotations", "sales_orders", "gl_entries", "outbox")


def _cmd_show(args: argparse.Namespace) -> int:
    with closing(db.connect_readonly()) as con:
        con.row_factory = sqlite3.Row
        documents = {
            table: [
                # outbox columns of P2P suppliers are left out while empty (O2C output is unchanged)
                {k: v for k, v in dict(r).items() if not (v is None and k in ("supplier_id", "attachment"))}
                for r in con.execute(
                    f"SELECT * FROM {table} WHERE case_id = ?", (args.case,)
                )
            ]
            for table in _DOCUMENT_TABLES
        }
        events = read_tools.case_events(con, args.case)
    if not events and not any(documents.values()):
        return _fail(f"case {args.case!r} does not exist")
    print(
        json.dumps(
            {"case_id": args.case, "documents": documents, "events": events},
            ensure_ascii=False,
            indent=2,
        )
    )
    return EXIT_OK


def _cmd_reset(_args: argparse.Namespace) -> int:
    start = (
        _clock_start()
    )  # checked first: a missing clock_start must leave the database unchanged
    # Note: reset() commits before the clock is initialized, so the two are not atomic; if
    # initialize fails the database is rebuilt without a clock row and reset must be run again.
    counts = reset()
    if start is not None:
        sim_clock.initialize(start)
    summary = " ".join(f"{table}={count}" for table, count in counts.items())
    print(f"reset ok: {database_path()} {summary}")
    return EXIT_OK


def _cmd_seed_period(args: argparse.Namespace) -> int:
    counts = seed_period(args.period)
    if not counts:
        print(f"seed-period ok: the dataset of {args.period} is already loaded")
        return EXIT_OK
    print(f"seed-period ok: {args.period} " + " ".join(f"{table}={count}" for table, count in counts.items()))
    return EXIT_OK


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m aios.tools.demo", description="Demo tool."
    )
    parser.add_argument("--data-dir", help="data root of the services (sets AIOS_DATA_DIR)")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser(
        "reset", help="clear the mock ERP and load the seed data"
    ).set_defaults(run=_cmd_reset)

    seed = sub.add_parser(
        "seed-period",
        help="load the fixed dataset of a period close (opening balances, transactions, calculation bases)",
    )
    seed.add_argument("--period", required=True, help="the period of the seed dataset, e.g. 2026-10")
    seed.set_defaults(run=_cmd_seed_period)

    new_case = sub.add_parser(
        "new-case", help="record an initial inquiry and print the new case id"
    )
    new_case.add_argument("--customer", required=True)
    new_case.add_argument("--text", required=True)
    new_case.add_argument("--operator", default="demo-operator")
    new_case.add_argument("--transaction-id")
    new_case.set_defaults(run=_cmd_new_case)

    advance = sub.add_parser("advance", help="advance the simulated clock")
    advance.add_argument("--days", type=float)
    advance.add_argument("--hours", type=float)
    advance.set_defaults(run=_cmd_advance)

    customer_input = sub.add_parser(
        "customer-input", help="record a customer-side input"
    )
    kinds = customer_input.add_subparsers(dest="kind", required=True)
    accept = kinds.add_parser(
        "accept-quote", help="the customer accepts an issued quotation"
    )
    accept.add_argument("--case", required=True)
    accept.add_argument("--operator", required=True)
    accept.add_argument("--quotation")
    accept.add_argument("--transaction-id")
    accept.set_defaults(run=_cmd_accept_quote)

    receipt = kinds.add_parser(
        "confirm-receipt", help="the customer confirms receipt of a released shipment"
    )
    receipt.add_argument("--shipment", required=True)
    receipt.add_argument("--operator", required=True)
    receipt.add_argument("--transaction-id")
    receipt.set_defaults(run=_cmd_confirm_receipt)

    payment = kinds.add_parser(
        "customer-payment", help="a customer's bank receipt for an invoice (the invoice number is the reference)"
    )
    payment.add_argument("--customer", required=True)
    payment.add_argument("--amount", required=True)
    payment.add_argument("--reference", required=True)
    payment.add_argument("--transaction-id")
    payment.set_defaults(run=_cmd_customer_payment)

    signature = kinds.add_parser(
        "sign-contract", help="the customer signs a sales contract that was sent for signature"
    )
    signature.add_argument("--case", required=True)
    signature.add_argument("--contract", required=True)
    signature.add_argument("--operator", required=True)
    signature.add_argument("--transaction-id")
    signature.set_defaults(run=_cmd_sign_contract)

    completion = kinds.add_parser(
        "complete-production", help="the plant completes a released work order"
    )
    completion.add_argument("--case", required=True)
    completion.add_argument("--production-order", required=True)
    completion.add_argument("--operator", required=True)
    completion.add_argument("--transaction-id")
    completion.set_defaults(run=_cmd_complete_production)

    show = sub.add_parser(
        "show", help="print the ERP documents and events of a case (read-only)"
    )
    show.add_argument("case")
    show.set_defaults(run=_cmd_show)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)  # exits 2 on a usage error
    if args.data_dir:
        os.environ["AIOS_DATA_DIR"] = str(Path(args.data_dir).resolve())
        os.environ.setdefault("AIOS_TENANT", DEFAULT_TENANT)
    try:
        return int(args.run(args))
    except (ContextError, StorageConfigError) as exc:
        print(f"environment error: {exc}", file=sys.stderr)
        return EXIT_ENVIRONMENT
    except (SeedError, sim_clock.ClockError) as exc:
        print(f"{args.command} failed: {exc}", file=sys.stderr)
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
