"""The mock ERP as the gateway's ERP adapter: ``preview`` of the write operations (gateway.md section 2, step 6).

Only the gateway may use it (like :mod:`aios.adapters.erp.mock.writes`, which it wraps); no MCP
server imports it. A preview runs the real operation inside a transaction that is rolled back, so
the database, including its idempotency table, is left exactly as it was. The idempotency key of a
preview is never recorded.

Only ``create_quotation`` is wired so far; any other ``erp_op`` is a fault (``ValueError``) and the
gateway answers ``INTERNAL_ERROR``. An ERP that refuses the data (:class:`IntegrityRejected`)
becomes :class:`~aios.gateway.simulate.PreviewRejected`; a database that cannot be used becomes
``ERP_UNAVAILABLE``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aios.adapters.erp.mock.write_framework import (
    DatabaseFailure,
    ErpWriteError,
    IntegrityRejected,
)
from aios.adapters.erp.mock.writes import MockErpWriter
from aios.common.errors import ToolError
from aios.gateway.simulate import PreviewRejected

__all__ = ["MockGatewayErp"]

_PREVIEW_KEY = "preview"  # required by the write interface; a preview records nothing under it


class MockGatewayErp:
    """Preview of the write operations of the mock ERP."""

    def __init__(self, writer: MockErpWriter | None = None) -> None:
        self._writer = writer or MockErpWriter()

    def preview(
        self, erp_op: str, payload: Mapping[str, Any], derived: Mapping[str, Any], *, case_id: str
    ) -> Mapping[str, Any]:
        if erp_op != "create_quotation":
            raise ValueError(f"the mock ERP has no preview for {erp_op}")
        try:
            return self._writer.create_quotation(
                _PREVIEW_KEY,
                case_id=case_id,
                customer_id=payload.get("customer_id"),  # type: ignore[arg-type]
                lines=payload.get("lines"),  # type: ignore[arg-type]
                payment_terms=payload.get("payment_terms"),  # type: ignore[arg-type]
                valid_until=payload.get("valid_until"),  # type: ignore[arg-type]
                preview=True,
            )
        except IntegrityRejected as exc:
            raise PreviewRejected(exc.check, str(exc)) from exc
        except DatabaseFailure as exc:
            raise ToolError("ERP_UNAVAILABLE", "ERP database cannot be used; retry later") from exc
        except ErpWriteError as exc:
            raise ValueError(f"the ERP preview failed: {exc}") from exc

    def execute(
        self, erp_op: str, payload: Mapping[str, Any], derived: Mapping[str, Any], *, case_id: str, idempotency_key: str
    ) -> Mapping[str, Any]:
        """The real write (T06-5); only ``create_quotation`` is wired. Returns the document references."""
        if erp_op != "create_quotation":
            raise ValueError(f"the mock ERP has no write for {erp_op}")
        try:
            result = self._writer.create_quotation(
                idempotency_key,
                case_id=case_id,
                customer_id=payload.get("customer_id"),  # type: ignore[arg-type]
                lines=payload.get("lines"),  # type: ignore[arg-type]
                payment_terms=payload.get("payment_terms"),  # type: ignore[arg-type]
                valid_until=payload.get("valid_until"),  # type: ignore[arg-type]
            )
        except DatabaseFailure as exc:
            raise ToolError("ERP_UNAVAILABLE", "ERP database cannot be used; retry later") from exc
        return {"document_type": result["document_type"], "document_id": result["document_id"]}
