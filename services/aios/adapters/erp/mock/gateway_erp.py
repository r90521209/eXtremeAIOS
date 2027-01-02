"""The mock ERP as the gateway's ERP adapter: ``preview`` of the write operations (gateway.md section 2, step 6).

Only the gateway may use it (like :mod:`aios.adapters.erp.mock.writes`, which it wraps); no MCP
server imports it. A preview runs the real operation inside a transaction that is rolled back, so
the database, including its idempotency table, is left exactly as it was. The idempotency key of a
preview is never recorded.

``create_quotation``, ``create_sales_order``, ``set_order_credit_status``, ``reserve_stock``, ``release_shipment``, ``issue_invoice``, ``apply_payment``, ``close_reconciliation``, ``post_revenue_journal``, ``publish_revenue_report``, ``create_contract``, ``create_production_order`` and ``outbox_send`` are wired, and the P2P writes ``create_purchase_requisition``, ``create_budget_commitment``, ``create_sourcing_event``, ``issue_rfq``, ``award_quote``, ``issue_purchase_order``, ``create_purchase_contract``, ``post_goods_receipt``, ``record_inspection_result``, ``register_supplier_invoice``, ``release_invoice_match``, ``post_supplier_invoice``, ``create_payment_proposal``, ``authorize_payment_proposal``, ``send_bank_payment``, ``close_payment_reconciliation`` and ``outbox_send`` to a supplier; any other ``erp_op`` is a fault (``ValueError``) and the
gateway answers ``INTERNAL_ERROR``. An ERP that refuses the data (:class:`IntegrityRejected`)
becomes :class:`~aios.gateway.simulate.PreviewRejected`; a database that cannot be used becomes
``ERP_UNAVAILABLE``.

The wired compensations (XAIOS-220 and XAIOS-205: the eight R2R ones; XAIOS-266: ``cancel_contract`` and
``cancel_production_order``; XAIOS-269: ``cancel_purchase_contract``; XAIOS-232: ``cancel_quotation``,
``reverse_revenue_journal``, ``withdraw_revenue_report`` and ``reopen_reconciliation``; XAIOS-243:
``cancel_sales_order``, ``set_order_credit_status_hold``, ``release_reservation``, ``issue_credit_note`` and
``reverse_payment_application``; all in :meth:`MockGatewayErp._write`; XAIOS-233, dispatched by
``_P2P_COMPENSATIONS``: ``cancel_purchase_requisition``, ``release_budget_commitment``, ``cancel_sourcing_event``,
``cancel_rfq``, ``revoke_award``, ``cancel_purchase_order``, ``reverse_goods_receipt``, ``reverse_inspection_result``,
``cancel_supplier_invoice``, ``reblock_invoice_match`` and ``reverse_supplier_invoice``; XAIOS-246, same map:
``cancel_payment_proposal``, ``revoke_payment_authorization`` and ``reopen_payment_reconciliation``) get the
references of the original write as their payload; its ``document_id`` is the id each of them undoes.
Any other declared compensation has no function here and is a fault like any unknown ``erp_op``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from contextlib import closing
from datetime import date
from decimal import Decimal
from typing import Any

from aios.adapters.erp.mock import db, read_tools, sim_clock
from aios.adapters.erp.mock.write_framework import (
    DatabaseFailure,
    ErpWriteError,
    IntegrityRejected,
)
from aios.adapters.erp.mock.writes import MockErpWriter
from aios.adapters.erp.mock.writes_r2r import R2rErpWriter
from aios.common.config import load_for_service
from aios.common.errors import ToolError
from aios.gateway.actions._r2r import tenant_list
from aios.gateway.actions.adjusting_journal_post import ADJUSTMENT_ACCOUNTS
from aios.gateway.actions.financial_statements_generate import variance_thresholds
from aios.gateway.simulate import PreviewRejected

__all__ = ["MockGatewayErp"]

_PREVIEW_KEY = "preview"  # required by the write interface; a preview records nothing under it
# XAIOS-233, XAIOS-246: the P2P compensations and the name each one has for the original write's document_id.
_P2P_COMPENSATIONS = {
    "cancel_purchase_requisition": "requisition_id",
    "release_budget_commitment": "commitment_id",
    "cancel_sourcing_event": "sourcing_event_id",
    "cancel_rfq": "rfq_id",
    "revoke_award": "rfq_id",
    "cancel_purchase_order": "po_id",
    "reverse_goods_receipt": "receipt_id",
    "reverse_inspection_result": "inspection_report_id",
    "cancel_supplier_invoice": "invoice_id",
    "reblock_invoice_match": "invoice_id",
    "reverse_supplier_invoice": "ap_item_id",
    "cancel_payment_proposal": "proposal_id",
    "revoke_payment_authorization": "proposal_id",
    "reopen_payment_reconciliation": "reconciliation_id",
}


class MockGatewayErp:
    """Preview of the write operations of the mock ERP."""

    def __init__(self, writer: MockErpWriter | None = None) -> None:
        self._writer = writer or R2rErpWriter()  # the O2C writer plus the P2P (XAIOS-180) and R2R (XAIOS-203) writes

    def preview(
        self, erp_op: str, payload: Mapping[str, Any], derived: Mapping[str, Any], *, case_id: str
    ) -> Mapping[str, Any]:
        try:
            return self._write(erp_op, payload, derived, case_id, _PREVIEW_KEY, preview=True)
        except IntegrityRejected as exc:
            raise PreviewRejected(exc.check, str(exc)) from exc
        except DatabaseFailure as exc:
            raise ToolError("ERP_UNAVAILABLE", "ERP database cannot be used; retry later") from exc
        except ErpWriteError as exc:
            raise ValueError(f"the ERP preview failed: {exc}") from exc

    def execute(
        self, erp_op: str, payload: Mapping[str, Any], derived: Mapping[str, Any], *, case_id: str, idempotency_key: str
    ) -> Mapping[str, Any]:
        """The real write; returns the document references."""
        try:
            result = self._write(erp_op, payload, derived, case_id, idempotency_key, preview=False)
        except DatabaseFailure as exc:
            raise ToolError("ERP_UNAVAILABLE", "ERP database cannot be used; retry later") from exc
        return {"document_type": result["document_type"], "document_id": result["document_id"]}

    def recorded_write(self, erp_op: str, *, idempotency_key: str) -> bool:
        """Whether ``erp_op`` is recorded under the key in the idempotency table; reads only."""
        try:
            with closing(db.connect_readonly()) as connection:
                row = connection.execute(
                    "SELECT operation FROM idempotency WHERE key = ?", (idempotency_key,)
                ).fetchone()
        except sqlite3.Error as exc:
            raise ToolError("ERP_UNAVAILABLE", "ERP database cannot be used; retry later") from exc
        if row is None:
            return False
        if row[0] != erp_op:
            raise ValueError(f"the key {idempotency_key!r} is recorded for {row[0]}, not {erp_op}")
        return True

    def _write(
        self, erp_op: str, payload: Mapping[str, Any], derived: Mapping[str, Any], case_id: str, key: str, *, preview: bool
    ) -> Mapping[str, Any]:
        extra: dict[str, Any] = {"preview": True} if preview else {}
        if erp_op == "create_quotation":
            return self._writer.create_quotation(
                key,
                case_id=case_id,
                customer_id=payload.get("customer_id"),  # type: ignore[arg-type]
                lines=payload.get("lines"),  # type: ignore[arg-type]
                payment_terms=payload.get("payment_terms"),  # type: ignore[arg-type]
                valid_until=payload.get("valid_until"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "create_sales_order":
            return self._writer.create_sales_order(
                key,
                case_id=case_id,
                customer_id=payload.get("customer_id"),  # type: ignore[arg-type]
                source_document_id=payload.get("source_document_id"),  # type: ignore[arg-type]
                lines=payload.get("lines"),  # type: ignore[arg-type]
                payment_terms=payload.get("payment_terms"),  # type: ignore[arg-type]
                requested_date=payload.get("requested_date"),
                **extra,
            )
        if erp_op == "set_order_credit_status":
            # Both release decisions end in "released"; the action's invariants decide which one is allowed.
            return self._writer.set_order_credit_status(
                key,
                case_id=case_id,
                order_id=payload.get("order_id"),  # type: ignore[arg-type]
                credit_status="released",
                **extra,
            )
        if erp_op == "reserve_stock":
            return self._writer.reserve_stock(
                key,
                case_id=case_id,
                order_id=payload.get("order_id"),  # type: ignore[arg-type]
                lines=payload.get("lines"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "release_shipment":
            return self._writer.release_shipment(
                key,
                case_id=case_id,
                order_id=payload.get("order_id"),  # type: ignore[arg-type]
                lines=payload.get("lines"),  # type: ignore[arg-type]
                ship_to=payload.get("ship_to"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "issue_invoice":
            # The amounts are the gateway's derived facts, never the payload (the agent cannot send any).
            return self._writer.issue_invoice(
                key,
                case_id=case_id,
                order_id=payload.get("order_id"),  # type: ignore[arg-type]
                shipment_id=payload.get("shipment_id"),  # type: ignore[arg-type]
                subtotal_twd=Decimal(str(derived["subtotal_twd"])),
                tax_twd=Decimal(str(derived["tax_twd"])),
                total_twd=Decimal(str(derived["amount_twd"])),
                due_date=derived["due_date"],
                **extra,
            )
        if erp_op == "apply_payment":
            return self._writer.apply_payment(
                key,
                case_id=case_id,
                receipt_id=payload.get("receipt_id"),  # type: ignore[arg-type]
                invoice_id=payload.get("invoice_id"),  # type: ignore[arg-type]
                amount_twd=payload.get("amount_twd"),
                **extra,
            )
        if erp_op == "close_reconciliation":
            # The difference is the gateway's derived fact, never the payload.
            return self._writer.close_reconciliation(
                key,
                case_id=case_id,
                order_id=payload.get("order_id"),  # type: ignore[arg-type]
                difference_twd=Decimal(str(derived["open_difference_twd"])),
                **extra,
            )
        if erp_op == "post_revenue_journal":
            # The amount is the gateway's derived fact (invoice amount excluding VAT), never the payload.
            return self._writer.post_revenue_journal(
                key,
                case_id=case_id,
                invoice_id=payload.get("invoice_id"),  # type: ignore[arg-type]
                period=payload.get("period"),  # type: ignore[arg-type]
                amount_twd=Decimal(str(derived["recognized_twd"])),
                **extra,
            )
        if erp_op == "publish_revenue_report":
            # The total is the gateway's derived fact, never the payload.
            return self._writer.publish_revenue_report(
                key,
                case_id=case_id,
                period=payload.get("period"),  # type: ignore[arg-type]
                total_twd=Decimal(str(derived["report_total_twd"])),
                **extra,
            )
        if erp_op == "create_contract":
            # payload["terms"] is only checked by the action; the contract's terms are the quotation's.
            return self._writer.create_contract(
                key,
                case_id=case_id,
                quote_id=payload.get("quote_id"),  # type: ignore[arg-type]
                customer_id=payload.get("customer_id"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "create_production_order":
            # The write computes the shortage itself and refuses lines that differ from it.
            return self._writer.create_production_order(
                key,
                case_id=case_id,
                order_id=payload.get("order_id"),  # type: ignore[arg-type]
                lines=payload.get("lines"),  # type: ignore[arg-type]
                due_date=payload.get("due_date"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "create_purchase_requisition":
            # The estimate is the gateway's derived fact (quantity times ERP price), never the payload.
            return self._writer.create_purchase_requisition(
                key,
                case_id=case_id,
                requester_id=payload.get("requester_id"),  # type: ignore[arg-type]
                cost_center=payload.get("cost_center"),  # type: ignore[arg-type]
                lines=payload.get("lines"),  # type: ignore[arg-type]
                needed_by=payload.get("needed_by"),  # type: ignore[arg-type]
                justification=payload.get("justification"),  # type: ignore[arg-type]
                estimated_amount_twd=derived["estimated_amount_twd"],
                **extra,
            )
        if erp_op == "create_budget_commitment":
            return self._writer.create_budget_commitment(
                key,
                case_id=case_id,
                requisition_id=payload.get("requisition_id"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "create_sourcing_event":
            return self._writer.create_sourcing_event(
                key,
                case_id=case_id,
                requisition_id=payload.get("requisition_id"),  # type: ignore[arg-type]
                supplier_ids=payload.get("supplier_ids"),  # type: ignore[arg-type]
                single_source_justification=payload.get("single_source_justification"),
                **extra,
            )
        if erp_op == "issue_rfq":
            # payload["lines"] is only checked by the action; the RFQ is generated from the requisition.
            return self._writer.issue_rfq(
                key,
                case_id=case_id,
                sourcing_event_id=payload.get("sourcing_event_id"),  # type: ignore[arg-type]
                quote_deadline=payload.get("quote_deadline"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "award_quote":
            return self._writer.award_quote(
                key,
                case_id=case_id,
                rfq_id=payload.get("rfq_id"),  # type: ignore[arg-type]
                quote_id=payload.get("quote_id"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "issue_purchase_order":
            # Lines, prices and payment terms come from the awarded quote inside the write, never from the payload.
            return self._writer.issue_purchase_order(
                key,
                case_id=case_id,
                rfq_id=payload.get("rfq_id"),  # type: ignore[arg-type]
                quote_id=payload.get("quote_id"),  # type: ignore[arg-type]
                delivery_site_id=payload.get("delivery_address"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "create_purchase_contract":
            # payload["terms"] is only checked by the action; the contract's terms are the order's.
            return self._writer.create_purchase_contract(
                key,
                case_id=case_id,
                po_id=payload.get("po_id"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "post_goods_receipt":
            # The received quantities are the delivery note's, taken inside the write, never the payload.
            return self._writer.post_goods_receipt(
                key,
                case_id=case_id,
                po_id=payload.get("po_id"),  # type: ignore[arg-type]
                delivery_note_id=payload.get("delivery_note_id"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "record_inspection_result":
            # The quantities are the inspection report's, taken inside the write, never the payload.
            return self._writer.record_inspection_result(
                key,
                case_id=case_id,
                receipt_id=payload.get("receipt_id"),  # type: ignore[arg-type]
                inspection_report_id=payload.get("inspection_report_id"),  # type: ignore[arg-type]
                decision=payload.get("decision"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "register_supplier_invoice":
            # The amounts are copied from the inbound document inside the write, never the payload.
            return self._writer.register_supplier_invoice(
                key,
                case_id=case_id,
                inbound_document_id=payload.get("inbound_document_id"),  # type: ignore[arg-type]
                po_id=payload.get("po_id"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "release_invoice_match":
            # The variances are the gateway's derived facts; the status says whether the policy needed an approval.
            within = derived["within_tolerance"] is True
            return self._writer.release_invoice_match(
                key,
                case_id=case_id,
                invoice_id=payload.get("invoice_id"),  # type: ignore[arg-type]
                match_result={
                    "status": "matched" if within else "matched_with_approved_variance",
                    "within_tolerance": within,
                    "accepted_qty": float(derived["accepted_qty"]),
                    "qty_variance": float(derived["qty_variance"]),
                    "price_variance_pct": float(derived["price_variance_pct"]),
                    "amount_variance_twd": float(derived["amount_variance_twd"]),
                },
                **extra,
            )
        if erp_op == "post_supplier_invoice":
            # The due date is the gateway's derived fact (invoice date and purchase order terms), never the payload.
            return self._writer.post_supplier_invoice(
                key,
                case_id=case_id,
                invoice_id=payload.get("invoice_id"),  # type: ignore[arg-type]
                due_date=derived["due_date"],
                **extra,
            )
        if erp_op == "create_payment_proposal":
            # Amount and pay date are derived facts; the account is read from the vendor master inside the write.
            return self._writer.create_payment_proposal(
                key,
                case_id=case_id,
                ap_item_id=payload.get("ap_item_id"),  # type: ignore[arg-type]
                amount_twd=derived["proposed_twd"],
                pay_date=derived["pay_date"],
                **extra,
            )
        if erp_op == "authorize_payment_proposal":
            # The approver is added by the gateway from its own action record (execute only), never by the caller.
            return self._writer.authorize_payment_proposal(
                key,
                case_id=case_id,
                proposal_id=payload.get("proposal_id"),  # type: ignore[arg-type]
                authorized_by=derived.get("authorized_by"),
                authorized_role=derived.get("authorized_role"),
                **extra,
            )
        if erp_op == "send_bank_payment":
            return self._writer.send_bank_payment(
                key,
                case_id=case_id,
                proposal_id=payload.get("proposal_id"),  # type: ignore[arg-type]
                **extra,
            )
        if erp_op == "close_payment_reconciliation":
            return self._writer.close_payment_reconciliation(
                key,
                case_id=case_id,
                po_id=payload.get("po_id"),  # type: ignore[arg-type]
                difference_twd=derived["open_difference_twd"],
                bank_debit_twd=derived["bank_debit_twd"],
                **extra,
            )
        if erp_op == "start_close_run":
            return self._writer.start_close_run(  # type: ignore[attr-defined]
                key,
                case_id=case_id,
                period=payload.get("period"),
                entities=payload.get("entities"),
                **extra,
            )
        if erp_op == "record_data_certificate":
            # The checklist statuses and the completeness are the gateway's derived facts, never the payload.
            return self._writer.record_data_certificate(  # type: ignore[attr-defined]
                key,
                case_id=case_id,
                close_run_id=payload.get("close_run_id"),
                checklist=derived["checklist"],
                completeness_pct=derived["completeness_pct"],
                missing_items=derived["missing_items"],
                **extra,
            )
        if erp_op == "park_journal":
            # The amount is the gateway's derived fact; the writer builds the lines from the template and the basis.
            return self._writer.park_journal(  # type: ignore[attr-defined]
                key,
                case_id=case_id,
                close_run_id=payload.get("close_run_id"),
                entity_id=payload.get("entity_id"),
                template_id=payload.get("template_id"),
                basis_document_id=payload.get("basis_document_id"),
                amount_twd=derived["amount_twd"],
                **extra,
            )
        if erp_op == "record_validation_report":
            return self._writer.record_validation_report(  # type: ignore[attr-defined]
                key,
                case_id=case_id,
                close_run_id=payload.get("close_run_id"),
                journal_count=derived["journal_count"],
                warnings=derived["warnings"],
                **extra,
            )
        if erp_op == "close_subledger":
            # Total and control balance are the gateway's derived facts, never the payload.
            return self._writer.close_subledger(  # type: ignore[attr-defined]
                key,
                case_id=case_id,
                close_run_id=payload.get("close_run_id"),
                entity_id=payload.get("entity_id"),
                subledger=payload.get("subledger"),
                total_twd=derived["subledger_total_twd"],
                control_account_balance_twd=derived["control_account_balance_twd"],
                **extra,
            )
        if erp_op == "post_journal_batch":
            return self._writer.post_journal_batch(  # type: ignore[attr-defined]
                key,
                case_id=case_id,
                close_run_id=payload.get("close_run_id"),
                validation_report_id=payload.get("validation_report_id"),
                **extra,
            )
        if erp_op == "record_reconciliation_certificate":
            # Every balance is the gateway's derived fact, never the payload.
            return self._writer.record_reconciliation_certificate(  # type: ignore[attr-defined]
                key,
                case_id=case_id,
                close_run_id=payload.get("close_run_id"),
                entity_id=payload.get("entity_id"),
                account_id=payload.get("account_id"),
                reconciling_item_ids=payload.get("reconciling_item_ids"),
                gl_balance_twd=derived["gl_balance_twd"],
                supporting_balance_twd=derived["supporting_balance_twd"],
                reconciling_items_twd=derived["reconciling_items_twd"],
                unexplained_difference_twd=derived["unexplained_difference_twd"],
                oldest_item_days=derived["oldest_item_days"],
                **extra,
            )
        if erp_op == "post_adjusting_journal":
            return self._post_adjusting_journal(payload, derived, case_id, key, extra)
        if erp_op == "generate_financial_statements":
            # The statements are computed inside the write; the content hash is the gateway's derived fact.
            comparison = payload.get("comparison_period")
            thresholds = None
            if comparison is not None:  # the tenant variance rule, read only when there is a comparison
                thresholds = variance_thresholds(load_for_service().tenant["business_rules"])
            return self._writer.generate_financial_statements(  # type: ignore[attr-defined]
                key,
                case_id=case_id,
                close_run_id=payload.get("close_run_id"),
                comparison_period=comparison,
                variance_explanations=payload.get("variance_explanations"),
                content_hash=derived["content_hash"],
                thresholds=thresholds,
                **extra,
            )
        if erp_op == "discard_statements_version":  # compensation of generate_financial_statements
            return self._writer.discard_statements_version(  # type: ignore[attr-defined]
                key, version_id=payload.get("document_id"), **extra
            )
        if erp_op == "create_disclosure_package":
            # The schedules are computed inside the write; the content hash is the gateway's derived fact.
            return self._writer.create_disclosure_package(  # type: ignore[attr-defined]
                key,
                case_id=case_id,
                statements_version_id=payload.get("statements_version_id"),
                schedule_ids=payload.get("schedule_ids"),
                narrative_sections=payload.get("narrative_sections"),
                content_hash=derived["content_hash"],
                **extra,
            )
        if erp_op == "discard_disclosure_package":  # compensation of create_disclosure_package
            return self._writer.discard_disclosure_package(  # type: ignore[attr-defined]
                key, package_id=payload.get("document_id"), **extra
            )
        if erp_op == "record_statements_signoff":
            # The signer is added by the gateway from its own action record (execute only), never by the caller.
            return self._writer.record_statements_signoff(  # type: ignore[attr-defined]
                key,
                case_id=case_id,
                statements_version_id=payload.get("statements_version_id"),
                disclosure_package_id=payload.get("disclosure_package_id"),
                content_hash=derived["content_hash"],
                thresholds=variance_thresholds(load_for_service().tenant["business_rules"]),
                signed_by=derived.get("signed_by"),
                signed_role=derived.get("signed_role"),
                **extra,
            )
        if erp_op == "publish_financial_report":
            # The hash is the gateway's derived fact; the authorizer comes from the gateway's action record only.
            return self._writer.publish_financial_report(  # type: ignore[attr-defined]
                key,
                case_id=case_id,
                signoff_id=payload.get("signoff_id"),
                audit_package_id=payload.get("audit_package_id"),
                audience=payload.get("audience"),
                content_hash=derived["content_hash"],
                audiences=tenant_list(load_for_service().tenant["business_rules"], "report_audiences"),
                authorized_by=derived.get("authorized_by"),
                authorized_role=derived.get("authorized_role"),
                **extra,
            )
        if erp_op == "lock_period":
            return self._writer.lock_period(  # type: ignore[attr-defined]
                key, case_id=case_id, close_run_id=payload.get("close_run_id"), **extra
            )
        if erp_op == "create_audit_package":
            # The index is composed by the gateway (preview and execute only); it never comes from the payload.
            return self._writer.create_audit_package(  # type: ignore[attr-defined]
                key,
                case_id=case_id,
                close_run_id=payload.get("close_run_id"),
                index_hash=derived["index_hash"],
                evidence_index=derived.get("evidence_index"),
                **extra,
            )
        if erp_op == "discard_audit_package":  # compensation of create_audit_package
            return self._writer.discard_audit_package(  # type: ignore[attr-defined]
                key, package_id=payload.get("document_id"), **extra
            )
        if erp_op == "revoke_statements_signoff":  # compensation of record_statements_signoff
            return self._writer.revoke_statements_signoff(  # type: ignore[attr-defined]
                key, signoff_id=payload.get("document_id"), **extra
            )
        if erp_op == "revoke_reconciliation_certificate":  # compensation of record_reconciliation_certificate
            return self._writer.revoke_reconciliation_certificate(  # type: ignore[attr-defined]
                key, certificate_id=payload.get("document_id"), **extra
            )
        if erp_op == "reverse_adjusting_journal":  # compensation of post_adjusting_journal
            return self._writer.reverse_adjusting_journal(  # type: ignore[attr-defined]
                key, journal_id=payload.get("document_id"), **extra
            )
        if erp_op == "delete_parked_journal":  # compensation of park_journal
            return self._writer.delete_parked_journal(  # type: ignore[attr-defined]
                key, journal_id=payload.get("document_id"), **extra
            )
        if erp_op == "discard_validation_report":  # compensation of record_validation_report
            return self._writer.discard_validation_report(  # type: ignore[attr-defined]
                key, report_id=payload.get("document_id"), **extra
            )
        if erp_op == "reopen_subledger":  # compensation of close_subledger
            return self._writer.reopen_subledger(  # type: ignore[attr-defined]
                key, subledger_close_id=payload.get("document_id"), **extra
            )
        if erp_op == "reverse_journal_batch":  # compensation of post_journal_batch
            return self._writer.reverse_journal_batch(  # type: ignore[attr-defined]
                key, batch_id=payload.get("document_id"), **extra
            )
        if erp_op == "cancel_close_run":  # compensation of start_close_run
            return self._writer.cancel_close_run(  # type: ignore[attr-defined]
                key, close_run_id=payload.get("document_id"), **extra
            )
        if erp_op == "revoke_data_certificate":  # compensation of record_data_certificate
            return self._writer.revoke_data_certificate(  # type: ignore[attr-defined]
                key, certificate_id=payload.get("document_id"), **extra
            )
        if erp_op in _P2P_COMPENSATIONS:
            return getattr(self._writer, erp_op)(
                key, case_id=case_id, **{_P2P_COMPENSATIONS[erp_op]: payload.get("document_id")}, **extra
            )
        if erp_op == "cancel_purchase_contract":  # compensation of create_purchase_contract
            return self._writer.cancel_purchase_contract(  # type: ignore[attr-defined]
                key, contract_id=payload.get("document_id"), **extra
            )
        if erp_op == "cancel_quotation":  # compensation of create_quotation
            return self._writer.cancel_quotation(key, quotation_id=payload.get("document_id"), **extra)  # type: ignore[arg-type]
        if erp_op == "reverse_revenue_journal":  # compensation of post_revenue_journal
            return self._writer.reverse_revenue_journal(
                key, case_id=case_id, entry_no=payload.get("document_id"), **extra  # type: ignore[arg-type]
            )
        if erp_op == "withdraw_revenue_report":  # compensation of publish_revenue_report
            return self._writer.withdraw_revenue_report(
                key, case_id=case_id, report_id=payload.get("document_id"), **extra  # type: ignore[arg-type]
            )
        if erp_op == "reopen_reconciliation":  # compensation of close_reconciliation
            return self._writer.reopen_reconciliation(
                key, case_id=case_id, reconciliation_id=payload.get("document_id"), **extra  # type: ignore[arg-type]
            )
        if erp_op == "cancel_sales_order":  # compensation of create_sales_order
            return self._writer.cancel_sales_order(
                key, case_id=case_id, order_id=payload.get("document_id"), **extra  # type: ignore[arg-type]
            )
        if erp_op == "set_order_credit_status_hold":  # compensation of set_order_credit_status
            return self._writer.set_order_credit_status_hold(
                key, case_id=case_id, order_id=payload.get("document_id"), **extra  # type: ignore[arg-type]
            )
        if erp_op == "release_reservation":  # compensation of reserve_stock
            return self._writer.release_reservation(
                key, case_id=case_id, order_id=payload.get("document_id"), **extra  # type: ignore[arg-type]
            )
        if erp_op == "issue_credit_note":  # compensation of issue_invoice
            return self._writer.issue_credit_note(
                key, case_id=case_id, invoice_id=payload.get("document_id"), **extra  # type: ignore[arg-type]
            )
        if erp_op == "reverse_payment_application":  # compensation of apply_payment
            return self._writer.reverse_payment_application(
                key, case_id=case_id, invoice_id=payload.get("document_id"), **extra  # type: ignore[arg-type]
            )
        if erp_op == "cancel_contract":  # compensation of create_contract
            return self._writer.cancel_contract(key, contract_id=payload.get("document_id"), **extra)  # type: ignore[arg-type]
        if erp_op == "cancel_production_order":  # compensation of create_production_order
            return self._writer.cancel_production_order(
                key, production_order_id=payload.get("document_id"), **extra  # type: ignore[arg-type]
            )
        if erp_op == "outbox_send" and "to_supplier_id" in payload:  # supplier_message.send
            return self._writer.outbox_send_supplier(
                key,
                case_id=case_id,
                to_supplier_id=payload.get("to_supplier_id"),  # type: ignore[arg-type]
                template=payload.get("template"),  # type: ignore[arg-type]
                variables=payload.get("variables"),  # type: ignore[arg-type]
                related_document_id=payload.get("related_document_id"),
                **extra,
            )
        if erp_op == "outbox_send":
            return self._writer.outbox_send(
                key,
                case_id=case_id,
                to_customer_id=payload.get("to_customer_id"),  # type: ignore[arg-type]
                template=payload.get("template"),  # type: ignore[arg-type]
                variables=payload.get("variables"),  # type: ignore[arg-type]
                related_document_id=payload.get("related_document_id"),
                **extra,
            )
        verb = "preview" if preview else "write"
        raise ValueError(f"the mock ERP has no {verb} for {erp_op}")

    def _post_adjusting_journal(
        self, payload: Mapping[str, Any], derived: Mapping[str, Any], case_id: str, key: str, extra: dict[str, Any]
    ) -> Mapping[str, Any]:
        """The accounts come from the gateway action. A preview also carries what the approver has to judge."""
        debit_account, credit_account = ADJUSTMENT_ACCOUNTS[str(payload.get("adjustment_type"))]
        result = self._writer.post_adjusting_journal(  # type: ignore[attr-defined]
            key,
            case_id=case_id,
            close_run_id=payload.get("close_run_id"),
            entity_id=payload.get("entity_id"),
            adjustment_type=payload.get("adjustment_type"),
            basis_document_id=payload.get("basis_document_id"),
            amount_twd=derived["amount_twd"],
            auto_reversal_date=derived["auto_reversal_date"],
            debit_account=debit_account,
            credit_account=credit_account,
            **extra,
        )
        if not extra.get("preview"):
            return result
        shown = ("exceeds_materiality", "shifts_revenue_or_expense_between_periods")
        facts = {"basis_document_id": payload.get("basis_document_id"), "amount_twd": str(derived["amount_twd"]),
                 **{name: derived[name] for name in shown}}
        return {**result, "approval_facts": facts}

    def today(self) -> date:
        """The date of the simulated clock (the system date when the tenant runs a real clock)."""
        return sim_clock.ErpClock().now().date()

    # Read-only access for the action modules; the shapes are those of the ERP read tools.
    def get_customer(self, customer_id: Any) -> dict[str, Any]:
        return read_tools.get_customer(customer_id)

    def get_product(self, product_id: Any) -> dict[str, Any]:
        return read_tools.get_product(product_id)

    def get_stock(self, product_id: Any) -> dict[str, Any]:
        return read_tools.get_stock(product_id)

    def get_price(self, product_id: Any, qty: Any, customer_id: Any = None) -> dict[str, Any]:
        return read_tools.get_price(product_id, qty, customer_id)

    def get_ar_items(self, customer_id: Any = None, invoice_id: Any = None, only_open: Any = None) -> dict[str, Any]:
        return read_tools.get_ar_items(customer_id, invoice_id, only_open)

    def get_ap_items(self, supplier_id: Any = None, invoice_id: Any = None, only_open: Any = None) -> dict[str, Any]:
        return read_tools.get_ap_items(supplier_id, invoice_id, only_open)

    def get_bank_statement_lines(self, since: Any = None, payment_id: Any = None, direction: Any = None) -> dict[str, Any]:
        return read_tools.get_bank_statement_lines(since, payment_id, direction)

    def get_gl_entries(self, period: Any = None, account_id: Any = None, reference_id: Any = None) -> dict[str, Any]:
        return read_tools.get_gl_entries(period, account_id, reference_id)

    def get_bank_receipts(self, customer_id: Any = None, only_unapplied: Any = None, since: Any = None) -> dict[str, Any]:
        return read_tools.get_bank_receipts(customer_id, only_unapplied, since)

    def get_payment_applications(self, invoice_id: Any = None) -> dict[str, Any]:
        return read_tools.get_payment_applications(invoice_id)

    def get_requester(self, requester_id: Any) -> dict[str, Any]:
        return read_tools.get_requester(requester_id)

    def get_material(self, material_id: Any) -> dict[str, Any]:
        return read_tools.get_material(material_id)

    def get_budget(self, cost_center: Any, period: Any = None) -> dict[str, Any]:
        return read_tools.get_budget(cost_center, period)

    def get_supplier(self, supplier_id: Any) -> dict[str, Any]:
        return read_tools.get_supplier(supplier_id)

    def get_company_site(self, site_id: Any) -> dict[str, Any]:
        return read_tools.get_company_site(site_id)

    def get_entities(self) -> dict[str, Any]:
        return read_tools.get_entities()

    def get_period(self, period: Any, entity_id: Any = None) -> dict[str, Any]:
        return read_tools.get_period(period, entity_id)

    def get_posting_status(self, period: Any = None, without_clock: Any = None) -> dict[str, Any]:
        return read_tools.get_posting_status(period, without_clock)

    def get_trial_balance(self, period: Any, entity_id: Any = None, consolidated: Any = None) -> dict[str, Any]:
        return read_tools.get_trial_balance(period, entity_id, consolidated)

    def get_close_checklist(self, close_run_id: Any) -> dict[str, Any]:
        return read_tools.get_close_checklist(close_run_id)

    def get_journal_templates(self, period: Any, entity_id: Any = None) -> dict[str, Any]:
        return read_tools.get_journal_templates(period, entity_id)

    def get_calculation_basis(self, basis_type: Any, period: Any, entity_id: Any) -> dict[str, Any]:
        return read_tools.get_calculation_basis(basis_type, period, entity_id)

    def get_journal(self, journal_id: Any) -> dict[str, Any]:
        return read_tools.get_journal(journal_id)

    def search_journals(
        self, period: Any, entity_id: Any = None, status: Any = None, template_id: Any = None, account_id: Any = None,
        limit: Any = None,
    ) -> dict[str, Any]:
        return read_tools.search_journals(period, entity_id, status, template_id, account_id, limit)

    def get_subledger_summary(self, subledger: Any, period: Any, entity_id: Any) -> dict[str, Any]:
        return read_tools.get_subledger_summary(subledger, period, entity_id)

    def get_account_balance(self, account_id: Any, period: Any, entity_id: Any) -> dict[str, Any]:
        return read_tools.get_account_balance(account_id, period, entity_id)

    def get_reconciliation_support(self, source: Any, period: Any, entity_id: Any) -> dict[str, Any]:
        return read_tools.get_reconciliation_support(source, period, entity_id)

    def get_gl_account(self, account_id: Any) -> dict[str, Any]:
        return read_tools.get_gl_account(account_id)

    def get_account_mapping(self) -> dict[str, Any]:
        return read_tools.get_account_mapping()

    def get_statement_calculation(self, period: Any, entity_id: Any, comparison_period: Any = None) -> dict[str, Any]:
        return read_tools.get_statement_calculation(period, entity_id, comparison_period)

    def get_financial_statements(self, version_id: Any = None, period: Any = None) -> dict[str, Any]:
        return read_tools.get_financial_statements(version_id, period)

    def get_disclosure_schedule(self, schedule: Any, statements_version_id: Any) -> dict[str, Any]:
        return read_tools.get_disclosure_schedule(schedule, statements_version_id)

    def get_posted_journals(self, period: Any, entity_ids: Any) -> dict[str, Any]:
        return read_tools.get_posted_journals(period, entity_ids)

    def get_gl_position(self, period: Any, entity_id: Any) -> dict[str, Any]:
        return read_tools.get_gl_position(period, entity_id)

    def get_signed_content_hash(self, statements_version_id: Any, disclosure_package_id: Any) -> dict[str, Any]:
        return read_tools.get_signed_content_hash(statements_version_id, disclosure_package_id)

    def get_latest_disclosure_package(self, statements_version_id: Any) -> dict[str, Any]:
        return read_tools.get_latest_disclosure_package(statements_version_id)

    def get_document(self, doc_type: Any, doc_id: Any) -> dict[str, Any]:
        return read_tools.get_document(doc_type, doc_id)

    def search_documents(self, doc_type: Any, filters: Any = None, limit: Any = None) -> dict[str, Any]:
        return read_tools.search_documents(doc_type, filters, limit)
