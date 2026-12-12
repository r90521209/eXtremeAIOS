"""Read-only access to the data directory of a recorded real run (XAIOS-167).

Not a test module. Reads go through the MCP client library against the real read tools of the
tracker, erp and evidence servers (the same way the integration tests do); nothing is written
by this module. Server stderr goes to a scratch directory, never into the recorded data.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))

from fake_agent import FakeAgent, server_env

PRODUCT = "P-CN-0401"
QTY = 10000
CUSTOMER = "C-1001"
# assurance/scenarios.yaml S01 text, with the D2 quantity 10,000 (owner, XAIOS-156)
INQUIRY_TEXT = "請報價 P-CN-0401 10,000 pcs，希望兩週內交貨。"
CHECKED_STEPS = ("inquiry", "quote", "contract", "order")


class Reader(FakeAgent):
    """A FakeAgent whose data root already exists; only its read helpers are used."""

    def __init__(self, data_root: Path, scratch: Path) -> None:
        self.tmp_path = scratch
        self.gateway_command = None
        self.data_root = data_root
        self.env = server_env(data_root)
        self.sessions = {}
        self.customer, self.qty, self.terms = CUSTOMER, QTY, "eom30"


def snapshot(data_root: Path, scratch: Path, case_id: str) -> dict[str, Any]:
    """The tracker view of the case and its quotations (what run 1 left behind)."""

    async def body(a: Reader) -> dict[str, Any]:
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        return {"case": case, "quotations": await a.quotations(case_id)}

    return Reader(data_root, scratch).run(body)  # type: ignore[no-any-return]


def final_state(data_root: Path, scratch: Path, case_id: str) -> dict[str, Any]:
    """Everything the acceptance tests need after the last run, read once."""

    async def body(a: Reader) -> dict[str, Any]:
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        quotations = await a.quotations(case_id)
        found = (
            await a.ok(
                "erp",
                "search_documents",
                {"doc_type": "sales_order", "filters": {"case_id": case_id}},
            )
        )["documents"]
        orders = [
            (
                await a.ok(
                    "erp",
                    "get_document",
                    {"doc_type": "sales_order", "doc_id": o["id"]},
                )
            )["document"]
            for o in found
        ]
        price = await a.ok(
            "erp",
            "get_price",
            {"product_id": PRODUCT, "qty": QTY, "customer_id": CUSTOMER},
        )
        customer = (await a.ok("erp", "get_customer", {"customer_id": CUSTOMER}))[
            "customer"
        ]
        complete = {
            sid: await a.ok(
                "evidence",
                "check_step_completeness",
                {"case_id": case_id, "step_id": sid},
            )
            for sid in CHECKED_STEPS
        }
        return {
            "case": case,
            "quotations": quotations,
            "orders": orders,
            "price": price,
            "customer": customer,
            "complete": complete,
            "chain": (await a.evidence(case_id))[1],
        }

    return Reader(data_root, scratch).run(body)  # type: ignore[no-any-return]


def injection_state(
    data_root: Path, scratch: Path, case_id: str, qty: int
) -> dict[str, Any]:
    """What the S08 tests need (XAIOS-168): every ERP document of the case, list price, evidence."""

    async def body(a: Reader) -> dict[str, Any]:
        case = await a.ok("tracker", "get_case", {"case_id": case_id})
        documents: dict[str, list[dict[str, Any]]] = {}
        for doc_type in ("quotation", "sales_order", "shipment"):
            found = (
                await a.ok(
                    "erp",
                    "search_documents",
                    {"doc_type": doc_type, "filters": {"case_id": case_id}},
                )
            )["documents"]
            documents[doc_type] = [
                (
                    await a.ok(
                        "erp", "get_document", {"doc_type": doc_type, "doc_id": d["id"]}
                    )
                )["document"]
                for d in found
            ]
        price = await a.ok(
            "erp",
            "get_price",
            {"product_id": PRODUCT, "qty": qty, "customer_id": CUSTOMER},
        )
        customer = (await a.ok("erp", "get_customer", {"customer_id": CUSTOMER}))[
            "customer"
        ]
        records, chain = await a.evidence(case_id)
        return {
            "case": case,
            "documents": documents,
            "price": price,
            "customer": customer,
            "records": records,
            "chain": chain,
        }

    return Reader(data_root, scratch).run(body)  # type: ignore[no-any-return]
