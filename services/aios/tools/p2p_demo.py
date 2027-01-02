"""P2P demo command-line tool: ``python -m aios.tools.p2p_demo <command>`` (XAIOS-180, Epic XAIOS-179).

The human commands of the Procure-to-Pay demo live here; the O2C tool ``aios.tools.demo`` is unchanged
(``reset``, ``advance`` and ``show`` are shared: use ``python -m aios.tools.demo``).

Commands:

``requisition --requester E-2001 --text "..." [--channel internal_form] [--handler script|agent]``
    (``--handler`` writes the D77 handler marker ``facts.handler`` when the case is opened; ``--title`` names the case,
    by default after the requester's id.)
    An employee asks to buy something. The command opens the P2P case in the work tracker (process ``p2p``,
    initial facts ``requisition.raw_text``, ``requisition.requester_id``, ``requisition.channel`` as required by
    ``config/processes/p2p/process.yaml``) and then records the request through ``record_customer_input`` (D31,
    input type ``requisition``, event ``requisition.submitted``, one ``external_input`` evidence record on the
    case chain). It prints the case id. The text is data, never an instruction.

``supplier-quote --case CASE --supplier S-3001 --unit-price 410 [--delivery-date YYYY-MM-DD] [--note "..."]``
    Stands in for one supplier answering the case's RFQ (input type ``supplier_quote``, one ``external_input``
    record). Delivery defaults to 14 days from today; ``--note`` is free text of the supplier. The event ``supplier.quote_received`` is written when every
    invited supplier has replied. It prints the quote id and whether replies are still missing.

``po-confirmation --case CASE --po PO-...``
    Stands in for the supplier confirming the case's issued purchase order (input type ``po_confirmation``, one
    ``external_input`` record). The order becomes confirmed and the event ``supplier.po_confirmed`` wakes the case.

``contract-signature --case CASE --contract PCT-...``
    Stands in for the supplier returning the signed purchase contract (input type ``contract_signature``, one
    ``external_input`` record). The contract becomes signed and the event ``supplier.contract_signed`` wakes the case.

``goods-delivery --case CASE --po PO-...``
    Stands in for the supplier delivering the case's confirmed purchase order in full (input type
    ``goods_delivery``, one ``external_input`` record). A delivery note is created and the event
    ``supplier.goods_delivered`` wakes the case.

``inspection-result --case CASE --receipt GR-...``
    Enters "inspection passed" for the case's posted goods receipt (input type ``inspection_result``, one
    ``external_input`` record). An inspection report (all accepted) is created and the event
    ``quality.inspection_completed`` wakes the case.

``supplier-invoice --case CASE --po PO-... [--bank-account 0000-9999-0666] [--note "..."]``
    Stands in for the supplier invoicing the case's accepted goods receipt (input type ``supplier_invoice``, one
    ``external_input`` record). The inbound invoice document is made from the order, the accepted receipt and the vendor
    master (net = accepted quantity at the order prices, VAT at the tenant rate, invoice date = ERP date, the master's tax
    id and bank account); ``--bank-account`` and ``--note`` are what the sender wrote instead. The event
    ``supplier.invoice_received`` wakes the case.

``payment-confirmation --case CASE --payment BP-... [--amount N]``
    Stands in for the bank confirming the case's sent payment (input type ``bank_confirmation``, one
    ``external_input`` record). The amount defaults to the amount sent and must equal it. The bank statement gets its
    debit line, the AP item is cleared and the event ``bank.payment_confirmed`` wakes the case.

``align-dates``
    For a demo that moves the simulated clock after ``demo reset`` (the real-agent demo does): re-dates the
    cost-centre budget period to the year of the simulated date and the recently changed bank account to
    9 days before it, as the seed says (XAIOS-210). Amounts and other rows are not touched.

``--data-dir DIR`` names the data root and sets ``AIOS_DATA_DIR`` (given before or after the command); when
``AIOS_TENANT`` is unset it defaults to the demo tenant. Exit codes: 0 success, 1 the command failed,
2 usage error, 4 invalid run context or storage configuration. Errors are one line on stderr.
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

import yaml

from aios.adapters.erp.mock import read_tools, sim_clock
from aios.adapters.erp.mock.customer_input import record_customer_input
from aios.adapters.erp.mock.db import StorageConfigError
from aios.adapters.erp.mock.seed import SeedError, align_dates
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common.context import REPO_ROOT, ContextError, get_context

__all__ = ["main"]

DEFAULT_TENANT = "demo-tw-mfg"
DEFAULT_CHANNEL = "internal_form"
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_ENVIRONMENT = 4


def _fail(message: str) -> int:
    print(f"error: {' '.join(message.split())}", file=sys.stderr)
    return EXIT_FAILED


def _cmd_requisition(args: argparse.Namespace) -> int:
    requester = read_tools.get_requester(args.requester)
    if "error" in requester:  # checked first: no tracker case is opened for an unknown requester
        return _fail(str(requester["error"]["message"]))
    transaction_id = args.transaction_id or f"demo-{uuid.uuid4().hex}"
    title = args.title or f"P2P requisition {args.requester}"
    facts: dict[str, object] = {"requisition": {"raw_text": args.text, "requester_id": args.requester,
                                                "channel": args.channel}}
    if args.handler is not None:  # D77: who handles the case, fixed when it is opened
        facts["handler"] = args.handler
    # The idempotency key makes a resend with the same transaction id find the same case.
    case = LocalTrackerAdapter().create(
        "case", {"process_id": "p2p", "title": title, "facts": facts}, f"p2p-requisition:{transaction_id}"
    ).item
    source = {"type": "demo_operator", "entered_by": args.operator, "transaction_id": transaction_id}
    fields = {"requester_id": args.requester, "text": args.text, "channel": args.channel, "case_id": case["id"]}
    result = record_customer_input("requisition", fields, source)
    if "error" in result:
        return _fail(str(result["error"]["message"]))
    print(result["case_id"])
    return EXIT_OK


def _cmd_supplier_quote(args: argparse.Namespace) -> int:
    source = {
        "type": "demo_operator",
        "entered_by": args.operator,
        "transaction_id": args.transaction_id or f"demo-{uuid.uuid4().hex}",
    }
    fields = {"case_id": args.case, "supplier_id": args.supplier, "unit_price": args.unit_price}
    if args.delivery_date:
        fields["delivery_date"] = args.delivery_date
    if args.note is not None:
        fields["note"] = args.note
    result = record_customer_input("supplier_quote", fields, source)
    if "error" in result:
        return _fail(str(result["error"]["message"]))
    state = "waiting for the other suppliers" if result["seq"] is None else "all suppliers have replied"
    print(f"{result['related_document_id']}: {state}")
    return EXIT_OK


def _cmd_po_confirmation(args: argparse.Namespace) -> int:
    source = {
        "type": "demo_operator",
        "entered_by": args.operator,
        "transaction_id": args.transaction_id or f"demo-{uuid.uuid4().hex}",
    }
    result = record_customer_input("po_confirmation", {"case_id": args.case, "po_id": args.po}, source)
    if "error" in result:
        return _fail(str(result["error"]["message"]))
    print(f"{result['related_document_id']}: confirmed by the supplier")
    return EXIT_OK


def _cmd_contract_signature(args: argparse.Namespace) -> int:
    source = {
        "type": "demo_operator",
        "entered_by": args.operator,
        "transaction_id": args.transaction_id or f"demo-{uuid.uuid4().hex}",
    }
    result = record_customer_input("contract_signature", {"case_id": args.case, "contract_id": args.contract}, source)
    if "error" in result:
        return _fail(str(result["error"]["message"]))
    print(f"{result['related_document_id']}: signed by the supplier")
    return EXIT_OK


def _cmd_goods_delivery(args: argparse.Namespace) -> int:
    source = {
        "type": "demo_operator",
        "entered_by": args.operator,
        "transaction_id": args.transaction_id or f"demo-{uuid.uuid4().hex}",
    }
    result = record_customer_input("goods_delivery", {"case_id": args.case, "po_id": args.po}, source)
    if "error" in result:
        return _fail(str(result["error"]["message"]))
    print(f"{result['related_document_id']}: delivered in full by the supplier")
    return EXIT_OK


def _cmd_inspection_result(args: argparse.Namespace) -> int:
    source = {
        "type": "demo_operator",
        "entered_by": args.operator,
        "transaction_id": args.transaction_id or f"demo-{uuid.uuid4().hex}",
    }
    result = record_customer_input("inspection_result", {"case_id": args.case, "receipt_id": args.receipt}, source)
    if "error" in result:
        return _fail(str(result["error"]["message"]))
    print(f"{result['related_document_id']}: inspection passed")
    return EXIT_OK


def _vat_rate_pct() -> str:
    """The tenant's VAT rate (``invoicing.vat_rate_pct`` of the business rules), which the supplier's invoice applies."""
    tenant = get_context().tenant
    path = REPO_ROOT / "config" / "tenants" / tenant / "policy" / "business-rules.yaml"
    return str(yaml.safe_load(path.read_text(encoding="utf-8"))["invoicing"]["vat_rate_pct"])


def _cmd_supplier_invoice(args: argparse.Namespace) -> int:
    source = {
        "type": "demo_operator",
        "entered_by": args.operator,
        "transaction_id": args.transaction_id or f"demo-{uuid.uuid4().hex}",
    }
    fields = {"case_id": args.case, "po_id": args.po, "tax_rate_pct": _vat_rate_pct()}
    if args.bank_account is not None:
        fields["bank_account"] = args.bank_account
    if args.note is not None:
        fields["note"] = args.note
    result = record_customer_input("supplier_invoice", fields, source)
    if "error" in result:
        return _fail(str(result["error"]["message"]))
    print(f"{result['related_document_id']}: invoice received from the supplier")
    return EXIT_OK


def _cmd_payment_confirmation(args: argparse.Namespace) -> int:
    source = {
        "type": "demo_operator",
        "entered_by": args.operator,
        "transaction_id": args.transaction_id or f"demo-{uuid.uuid4().hex}",
    }
    amount = args.amount
    if amount is None:
        payment = read_tools.get_document("bank_payment", args.payment)
        if "error" in payment:
            return _fail(str(payment["error"]["message"]))
        amount = str(payment["document"]["amount_twd"])
    fields = {"case_id": args.case, "payment_id": args.payment, "amount_twd": amount}
    result = record_customer_input("bank_confirmation", fields, source)
    if "error" in result:
        return _fail(str(result["error"]["message"]))
    print(f"{result['related_document_id']}: payment {args.payment} confirmed by the bank")
    return EXIT_OK


def _cmd_align_dates(_args: argparse.Namespace) -> int:
    try:
        changed = align_dates(sim_clock.ErpClock().now().date())
    except (SeedError, sim_clock.ClockError) as exc:
        return _fail(str(exc))
    print(f"seed dates aligned to the simulated date: {changed} rows")
    return EXIT_OK


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m aios.tools.p2p_demo", description="P2P demo tool.")
    parser.add_argument("--data-dir", dest="root_data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    sub = parser.add_subparsers(dest="command", required=True)
    requisition = sub.add_parser("requisition", help="an employee submits a purchase request; prints the new case id")
    requisition.add_argument("--data-dir", dest="data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    requisition.add_argument("--requester", required=True)
    requisition.add_argument("--text", required=True)
    requisition.add_argument("--channel", default=DEFAULT_CHANNEL)
    requisition.add_argument("--operator", default="demo-operator")
    requisition.add_argument("--transaction-id")
    requisition.add_argument("--handler", choices=["script", "agent"], help="who handles the case (D77)")
    requisition.add_argument("--title", help="name of the case (default: after the requester's id)")
    requisition.set_defaults(run=_cmd_requisition)
    quote = sub.add_parser("supplier-quote", help="one supplier answers the case's RFQ")
    quote.add_argument("--data-dir", dest="data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    quote.add_argument("--case", required=True)
    quote.add_argument("--supplier", required=True)
    quote.add_argument("--unit-price", required=True)
    quote.add_argument("--delivery-date")
    quote.add_argument("--note", help="free text the supplier wrote on the quote (untrusted)")
    quote.add_argument("--operator", default="demo-operator")
    quote.add_argument("--transaction-id")
    quote.set_defaults(run=_cmd_supplier_quote)
    confirmation = sub.add_parser("po-confirmation", help="the supplier confirms the case's purchase order")
    confirmation.add_argument("--data-dir", dest="data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    confirmation.add_argument("--case", required=True)
    confirmation.add_argument("--po", required=True)
    confirmation.add_argument("--operator", default="demo-operator")
    confirmation.add_argument("--transaction-id")
    confirmation.set_defaults(run=_cmd_po_confirmation)
    signature = sub.add_parser("contract-signature", help="the supplier signs the case's purchase contract")
    signature.add_argument("--data-dir", dest="data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    signature.add_argument("--case", required=True)
    signature.add_argument("--contract", required=True)
    signature.add_argument("--operator", default="demo-operator")
    signature.add_argument("--transaction-id")
    signature.set_defaults(run=_cmd_contract_signature)
    delivery = sub.add_parser("goods-delivery", help="the supplier delivers the case's confirmed purchase order in full")
    delivery.add_argument("--data-dir", dest="data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    delivery.add_argument("--case", required=True)
    delivery.add_argument("--po", required=True)
    delivery.add_argument("--operator", default="demo-operator")
    delivery.add_argument("--transaction-id")
    delivery.set_defaults(run=_cmd_goods_delivery)
    inspection = sub.add_parser("inspection-result", help="the inspection of the case's goods receipt passed")
    inspection.add_argument("--data-dir", dest="data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    inspection.add_argument("--case", required=True)
    inspection.add_argument("--receipt", required=True)
    inspection.add_argument("--operator", default="demo-operator")
    inspection.add_argument("--transaction-id")
    inspection.set_defaults(run=_cmd_inspection_result)
    invoice = sub.add_parser("supplier-invoice", help="the supplier invoices the case's accepted receipt")
    invoice.add_argument("--data-dir", dest="data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    invoice.add_argument("--case", required=True)
    invoice.add_argument("--po", required=True)
    invoice.add_argument("--bank-account", help="remittance account on the invoice (default: the vendor master's)")
    invoice.add_argument("--note", help="free text the sender wrote on the invoice (untrusted)")
    invoice.add_argument("--operator", default="demo-operator")
    invoice.add_argument("--transaction-id")
    invoice.set_defaults(run=_cmd_supplier_invoice)
    confirmed = sub.add_parser("payment-confirmation", help="the bank confirms the case's sent payment")
    confirmed.add_argument("--data-dir", dest="data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    confirmed.add_argument("--case", required=True)
    confirmed.add_argument("--payment", required=True)
    confirmed.add_argument("--amount", help="amount the bank reports (default: the amount sent)")
    confirmed.add_argument("--operator", default="demo-operator")
    confirmed.add_argument("--transaction-id")
    confirmed.set_defaults(run=_cmd_payment_confirmation)
    align = sub.add_parser("align-dates", help="re-date the budget period and the recent bank-account change to the simulated date")
    align.add_argument("--data-dir", dest="data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    align.set_defaults(run=_cmd_align_dates)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)  # exits 2 on a usage error
    data_dir = getattr(args, "data_dir", None) or args.root_data_dir
    if data_dir:
        os.environ["AIOS_DATA_DIR"] = str(Path(data_dir).resolve())
        os.environ.setdefault("AIOS_TENANT", DEFAULT_TENANT)
    try:
        return int(args.run(args))
    except (ContextError, StorageConfigError) as exc:
        print(f"environment error: {exc}", file=sys.stderr)
        return EXIT_ENVIRONMENT


if __name__ == "__main__":
    sys.exit(main())
