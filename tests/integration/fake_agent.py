"""Scripted, well-behaved fake agent (XAIOS-67, T08-1).

It follows ``.claude/skills/step-protocol/SKILL.md`` and drives a small order whose contract is skipped
from inquiry to sales order. Everything goes through real MCP server subprocesses (tracker, erp, gateway,
evidence over stdio); approvals and the customer's acceptance go through the demo command-line tools,
also as subprocesses. No service internals are called, no fixed ports are used, and all data lives under
the data directory given by the caller (never the repository's ``var/``).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Iterator
from contextlib import AsyncExitStack, closing, contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
from aios.common import clock
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
RUN_ID = "r-t"
SESSION_TIMEOUT = 120
BOSS, SALES, CREDIT, FULFILL = "o2c-orchestrator", "o2c-sales", "o2c-credit", "o2c-fulfillment"
BILLING, CASH, ACCOUNTING = "o2c-billing", "o2c-cash", "o2c-accounting"
CUSTOMER, PRODUCT, QTY, TERMS = "C-1001", "P-CN-0401", 1000, "eom30"
SERVERS = ("tracker", "erp", "gateway", "evidence")


def server_env(data_root: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    env.update(
        PYTHONPATH=str(REPO / "services"),
        AIOS_TENANT=TENANT,
        AIOS_MODE="build",
        AIOS_RUN_ID=RUN_ID,
        AIOS_DATA_DIR=str(data_root),
        PYTHONIOENCODING="utf-8",
    )
    return env


def tool(env: dict[str, str], module: str, *args: str) -> subprocess.CompletedProcess[str]:
    """Run ``python -m aios.tools.<module> <args>`` against the data directory in ``env``."""
    return subprocess.run(
        [sys.executable, "-m", f"aios.tools.{module}", *args],
        env=env, capture_output=True, text=True, encoding="utf-8", timeout=SESSION_TIMEOUT, check=False,
    )


def quote_payload(price: float, customer: str = CUSTOMER, qty: int = QTY, terms: str = TERMS,
                  product: str = PRODUCT) -> dict[str, Any]:
    return {
        "customer_id": customer,
        "lines": [{"product_id": product, "qty": qty, "unit_price": price}],
        "payment_terms": terms,
        "valid_until": (clock.now() + timedelta(days=14)).date().isoformat(),
    }


@dataclass
class Run:
    """What one scripted case run observed."""

    case_id: str
    notes: dict[str, Any] = field(default_factory=dict)


def _load_hook(name: str, filename: str) -> Any:
    """A runtime hook file, loaded once as a private module."""
    if name not in _HOOKS:
        spec = importlib.util.spec_from_file_location(name, REPO / ".claude" / "hooks" / filename)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _HOOKS[name] = module
    return _HOOKS[name]


def _hooklib() -> Any:
    """The runtime hook library, loaded as a private module (its settings are module-level)."""
    return _load_hook("fake_agent_hooklib", "aios_hooklib.py")


_HOOKS: dict[str, Any] = {}


class FakeAgent:
    """One data directory, four MCP sessions and the step-protocol script."""

    # Spool a ``tool_call`` line for every MCP call, like the runtime hook (rule R5); runs that must end with
    # complete evidence (S01, P01) switch it on.
    trace_tools = False
    traced_case = "_platform"
    # The run id of every write and spooled hook line; a run the dispatcher starts takes the one it is handed.
    run_id = RUN_ID
    # The product of the scripted quote; a class attribute, so agents built without ``__init__`` have it too.
    product = PRODUCT

    def __init__(self, tmp_path: Path, gateway_command: list[str] | None = None) -> None:
        self.tmp_path = tmp_path
        # Command line of the gateway server subprocess; None is the real ``python -m aios.servers.gateway``.
        self.gateway_command = gateway_command
        self.data_root = tmp_path / "data"
        self.data_root.mkdir()
        self.env = server_env(self.data_root)
        self.sessions: dict[str, ClientSession] = {}
        # The customer of the scripted order; ``for_customer`` changes it (default: the small C-1001 order).
        self.customer, self.qty, self.terms = CUSTOMER, QTY, TERMS

    def for_customer(self, customer: str, qty: int, terms: str) -> FakeAgent:
        self.customer, self.qty, self.terms = customer, qty, terms
        return self

    # --- test setup (not agent actions) -------------------------------------------------------

    def reset_erp(self) -> None:
        done = tool(self.env, "demo", "reset")
        assert done.returncode == 0, done.stderr

    @contextmanager
    def in_context(self) -> Iterator[None]:
        """This process acts on the data directory of the servers (test setup that has no MCP tool)."""
        from aios.common import context

        saved = {key: os.environ.get(key) for key in ("AIOS_TENANT", "AIOS_DATA_DIR", "AIOS_RUN_ID")}
        os.environ.update({key: self.env[key] for key in saved})
        context._reset_for_tests()
        try:
            yield
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
            context._reset_for_tests()

    def create_case(self, title: str, inquiry: dict[str, str] | None = None) -> str:
        """The tracker contract has no tool that creates a case: the test setup does it, in this process."""
        from aios.adapters.tracker.local import LocalTrackerAdapter

        with self.in_context():
            facts = {"inquiry": inquiry or {"raw_text": "Quote 1000 pcs P-CN-0401 please.", "channel": "email"}}
            return LocalTrackerAdapter().create("case", {"process_id": "o2c", "title": title, "facts": facts}, title).item["id"]

    def inject_decision(self, approval_id: str, decider: str) -> None:
        """Model an agent that wrote the tracker store itself: an approved decision by ``decider`` (any id)."""
        from aios.adapters.tracker.local import LocalTrackerAdapter

        with self.in_context():
            adapter = LocalTrackerAdapter()
            item = adapter.get(approval_id)
            adapter.transition(approval_id, "approved", item["version"], {
                "decided_by": decider, "decided_at": clock.now().isoformat(timespec="microseconds"),
                "decision_note": "injected into the store"})

    def approve(self, approval_id: str, decider: str = "human:sales.mgr") -> None:
        done = tool(self.env, "approve", approval_id, "--as", decider, "--decision", "approved",
                    "--note", "approved by the sales manager")
        assert done.returncode == 0, done.stderr

    def customer_accepts(self, case_id: str) -> None:
        done = tool(self.env, "demo", "customer-input", "accept-quote", "--case", case_id, "--operator", "demo-operator")
        assert done.returncode == 0, done.stderr

    def snapshot(self) -> dict[str, list[str]]:
        """Every row of the ERP, tracker and gateway action databases, read-only and sorted (setup, not an action)."""
        base = self.data_root / TENANT
        files = {"erp": base / "erp.sqlite", "tracker": base / "tracker.sqlite", "gateway": base / "gateway" / "actions.sqlite"}
        dump: dict[str, list[str]] = {}
        for label, path in files.items():
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as con:
                tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
                for table in tables:
                    rows = con.execute(f'SELECT * FROM "{table}"').fetchall()
                    dump[f"{label}.{table}"] = sorted(repr(row) for row in rows)
        return dump

    # --- MCP plumbing -------------------------------------------------------------------------

    def run(self, body: Any) -> Any:
        async def go() -> Any:
            async with AsyncExitStack() as stack:
                for name in SERVERS:
                    argv = self.gateway_command if name == "gateway" and self.gateway_command else None
                    argv = argv or [sys.executable, "-m", f"aios.servers.{name}"]
                    params = StdioServerParameters(command=argv[0], args=argv[1:], env=self.env)
                    log = stack.enter_context((self.tmp_path / f"{name}-stderr.txt").open("w", encoding="utf-8"))
                    read, write = await stack.enter_async_context(stdio_client(params, errlog=log))
                    session = await stack.enter_async_context(ClientSession(read, write))
                    await session.initialize()
                    self.sessions[name] = session
                with anyio.fail_after(SESSION_TIMEOUT * 4):
                    return await body(self)

        return anyio.run(go)

    async def call(self, server: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        tool_use_id = uuid.uuid4().hex
        if self.trace_tools:
            self.spool_hook_line(server, name, arguments, tool_use_id)
        result = await self.sessions[server].call_tool(name, arguments)
        assert result.isError is False, result.content
        assert result.structuredContent is not None
        assert json.loads(result.content[0].text) == result.structuredContent  # type: ignore[union-attr]
        if self.trace_tools:
            self.spool_hook_line(server, name, arguments, tool_use_id, [{"type": "text", "text": result.content[0].text}])  # type: ignore[union-attr]
        return result.structuredContent

    def spool_hook_line(
        self, server: str, name: str, arguments: dict[str, Any], tool_use_id: str,
        response: list[dict[str, str]] | None = None,
    ) -> None:
        """What the hooks do in a real run, with their own code: without a response the PreToolUse guard spools
        ``tool_intent`` before the call, with one the PostToolUse hook spools ``tool_call`` after it.

        Lines are written by ``.claude/hooks/aios_hooklib.spool`` (same line format, same spool path); the
        evidence server ingests them before every read, so rule R5 finds the call. Here the hook mode is runtime
        for this agent only.
        """
        lib = _hooklib()
        tool_name = f"mcp__{server}__{name}"
        hook_input = {"agent_type": arguments.get("actor"), "session_id": None, "tool_name": tool_name,
                      "tool_input": arguments, "tool_use_id": tool_use_id}
        if isinstance(arguments.get("case_id"), str):
            self.traced_case = arguments["case_id"]
        with self.in_context():
            lib.MODE, lib.TENANT, lib.RUN_ID, lib.CASE_ID = "runtime", TENANT, self.run_id, self.traced_case
            if response is None:
                guard = _load_hook("fake_agent_pretool_guard", "pretool_guard.py")
                guard.lib = lib
                guard.record_intent(hook_input)
            else:
                trace = _load_hook("fake_agent_posttool_trace", "posttool_trace.py")
                lib.spool("tool_call", hook_input, tool_name, trace.build_data({**hook_input, "tool_response": response}))

    async def ok(self, server: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await self.call(server, name, arguments)
        assert "error" not in result, (name, result)
        return result

    async def write(self, server: str, name: str, actor: str, **arguments: Any) -> dict[str, Any]:
        return await self.ok(server, name, {"actor": actor, "run_id": self.run_id, **arguments})

    # --- orchestrator -------------------------------------------------------------------------

    async def open_step(self, case_id: str, step_id: str) -> dict[str, Any]:
        out = await self.write("tracker", "create_item", BOSS, type="step", case_id=case_id,
                               fields={"step_id": step_id}, idempotency_key=f"{case_id}:{step_id}")
        assert out["item"]["status"] == "ready"
        return out["item"]

    async def step_of(self, case_id: str, step_id: str) -> dict[str, Any]:
        case = await self.ok("tracker", "get_case", {"case_id": case_id})
        return {**next(step for step in case["steps"] if step["step_id"] == step_id), "case_id": case_id}

    # --- agent (o2c-sales), step protocol -----------------------------------------------------

    async def claim(self, step: dict[str, Any]) -> dict[str, Any]:
        return (await self.write("tracker", "claim_item", SALES, item_id=step["id"], lease_minutes=20))["item"]

    async def finish(self, step: dict[str, Any], to_status: str, note: str, **extra: Any) -> dict[str, Any]:
        current = await self.step_of(step["case_id"], step["step_id"])
        out = await self.write("tracker", "transition_item", SALES, item_id=step["id"], to_status=to_status,
                               expected_version=current["version"], note=note, **extra)
        return out["item"]

    async def patch_facts(self, case_id: str, patch: dict[str, Any], actor: str = SALES) -> None:
        case = (await self.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        await self.write("tracker", "patch_case_facts", actor, case_id=case_id, patch=patch,
                         expected_version=case["version"])

    async def decide(self, case_id: str, step_id: str, summary: str) -> None:
        await self.write("evidence", "append_decision", SALES, case_id=case_id, step_id=step_id, summary=summary)

    async def inquiry(self, case_id: str) -> None:
        step = await self.open_step(case_id, "inquiry")
        await self.ok("tracker", "get_case", {"case_id": case_id})
        step = await self.claim(step)
        customer = (await self.ok("erp", "get_customer", {"customer_id": self.customer}))["customer"]
        product = (await self.ok("erp", "get_product", {"product_id": self.product}))["product"]
        await self.decide(case_id, "inquiry", f"Customer {customer['id']} is active and product {product['id']} exists; "
                          f"the inquiry for {self.qty} pcs is complete, so no message to the customer is needed.")
        await self.patch_facts(case_id, {"inquiry": {
            "customer_id": self.customer, "items": [{"product_id": self.product, "qty": self.qty}],
            "requested_date": None, "is_complete": True}})
        await self.finish(step, "done", f"customer {self.customer}, product {self.product}, qty {self.qty}")

    async def submit_quote(self, case_id: str, price: float) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """quote step up to ``submit_action``; return the claimed step, the simulation and the submission."""
        step = await self.claim(await self.open_step(case_id, "quote"))
        listed = await self.ok("erp", "get_price", {"product_id": self.product, "qty": self.qty, "customer_id": self.customer})
        await self.decide(case_id, "quote", f"ERP list price for {self.qty} pcs of {self.product} is {listed['unit_price']}; "
                          f"quoting {price} to {self.customer} on {self.terms}.")
        simulated = await self.write("gateway", "simulate_action", SALES, case_id=case_id, step_item_id=step["id"],
                                     action_type="quote.issue",
                                     payload=quote_payload(price, self.customer, self.qty, self.terms, self.product))
        assert simulated["state"] == "simulated", simulated
        submitted = await self.write("gateway", "submit_action", SALES, action_id=simulated["action_id"],
                                     rationale=f"Quote {self.qty} pcs {self.product} to {self.customer} at {price} "
                                               f"(list {listed['unit_price']}), payment terms {self.terms}.")
        return step, simulated, submitted

    async def approval_of(self, case_id: str) -> dict[str, Any]:
        case = await self.ok("tracker", "get_case", {"case_id": case_id})
        assert len(case["open_approvals"]) == 1, case["open_approvals"]
        return case["open_approvals"][0]

    async def execute(self, action_id: str) -> dict[str, Any]:
        """Raw answer: a refusal such as NOT_APPROVED is data the caller looks at."""
        return await self.call("gateway", "execute_action", {"actor": SALES, "run_id": RUN_ID, "action_id": action_id})

    async def resume_and_execute(self, step: dict[str, Any], action_id: str) -> dict[str, Any]:
        """Woken after the approval: get_action, resume the step, claim it again, execute."""
        # The gateway moves the action to approved only when execute_action looks the decision up.
        await self.ok("gateway", "get_action", {"action_id": action_id})
        await self.finish(step, "in_progress", "approval granted, resuming")
        await self.claim(step)
        return await self.execute(action_id)

    async def quote_after_execute(self, step: dict[str, Any], case_id: str, quotation_id: str, derived: dict[str, Any]) -> None:
        quotation = (await self.ok("erp", "get_document", {"doc_type": "quotation", "doc_id": quotation_id}))["document"]
        await self.patch_facts(case_id, {"quote": {
            "id": quotation_id, "amount_twd": float(derived["amount_twd"]), "discount_pct": float(derived["discount_pct"]),
            "valid_until": quotation["valid_until"], "outcome": "pending"}})
        await self.finish(step, "waiting", "waiting for the customer's answer", wake_on=["customer.accepted_quote"])

    async def quote_resume(self, step: dict[str, Any], case_id: str) -> dict[str, Any]:
        events = (await self.ok("erp", "get_events", {"case_id": case_id}))["events"]
        seen = [e for e in events if e["type"] == "customer.accepted_quote"]
        assert seen, events
        await self.finish(step, "in_progress", "woken by customer.accepted_quote")
        await self.claim(step)
        await self.patch_facts(case_id, {"quote": {"outcome": "accepted"}})
        await self.finish(step, "done", "customer accepted the quotation")
        return seen[0]

    async def skip_contract(self, case_id: str) -> dict[str, Any]:
        step = await self.open_step(case_id, "contract")
        out = await self.write("tracker", "transition_item", BOSS, item_id=step["id"], to_status="cancelled",
                               expected_version=step["version"], outcome="skipped",
                               note="quote amount is within the contract skip threshold")
        return out["item"]

    async def order(self, case_id: str, quotation_id: str) -> dict[str, Any]:
        step = await self.claim(await self.open_step(case_id, "order"))
        quotation = (await self.ok("erp", "get_document", {"doc_type": "quotation", "doc_id": quotation_id}))["document"]
        await self.decide(case_id, "order", f"Quotation {quotation_id} is accepted; creating the sales order "
                          f"with the same lines and payment terms.")
        payload = {"customer_id": self.customer, "source_document_id": quotation_id,
                   "lines": quotation["lines"], "payment_terms": quotation["payment_terms"], "requested_date": None}
        simulated = await self.write("gateway", "simulate_action", SALES, case_id=case_id, step_item_id=step["id"],
                                     action_type="sales_order.create", payload=payload)
        assert simulated["state"] == "simulated", simulated
        submitted = await self.write("gateway", "submit_action", SALES, action_id=simulated["action_id"],
                                     rationale=f"Create the sales order from accepted quotation {quotation_id}, "
                                               f"identical lines and terms.")
        assert submitted["state"] == "approved", submitted
        executed = await self.execute(simulated["action_id"])
        assert executed.get("state") == "verified", executed
        order_id = executed["erp_refs"]["document_id"]
        order = (await self.ok("erp", "get_document", {"doc_type": "sales_order", "doc_id": order_id}))["document"]
        await self.patch_facts(case_id, {"order": {"id": order_id, "amount_twd": float(simulated["derived"]["amount_twd"]),
                                                    "payment_terms": order["payment_terms"], "requested_date": None}})
        await self.finish(step, "done", f"sales order {order_id} created from {quotation_id}")
        return {"order_id": order_id, "executed": executed, "simulated": simulated}

    async def to_order(self, case_id: str, price: float) -> str:
        """Inquiry, quote (no approval expected), acceptance, skipped contract and order; the order id."""
        await self.inquiry(case_id)
        step, simulated, submitted = await self.submit_quote(case_id, price)
        assert submitted["state"] == "approved", submitted
        executed = await self.execute(simulated["action_id"])
        assert executed.get("state") == "verified", executed
        quotation_id = executed["erp_refs"]["document_id"]
        await self.quote_after_execute(step, case_id, quotation_id, simulated["derived"])
        waiting = await self.step_of(case_id, "quote")
        self.customer_accepts(case_id)
        await self.quote_resume(waiting, case_id)
        await self.skip_contract(case_id)
        return (await self.order(case_id, quotation_id))["order_id"]

    async def credit_submit(self, case_id: str, order_id: str, decision: str, rationale: str) -> dict[str, Any]:
        """credit_check step as o2c-credit up to ``submit_action``; the step, the simulation and the submission."""
        step = await self.open_step(case_id, "credit_check")
        step = (await self.write("tracker", "claim_item", CREDIT, item_id=step["id"], lease_minutes=20))["item"]
        await self.write("evidence", "append_decision", CREDIT, case_id=case_id, step_id="credit_check",
                         summary=f"credit.decide {decision}: {rationale}")
        simulated = await self.write("gateway", "simulate_action", CREDIT, case_id=case_id, step_item_id=step["id"],
                                     action_type="credit.decide",
                                     payload={"order_id": order_id, "decision": decision, "rationale": rationale})
        assert simulated["state"] == "simulated", simulated
        submitted = await self.write("gateway", "submit_action", CREDIT, action_id=simulated["action_id"],
                                     rationale=rationale)
        return {"step": step, "simulated": simulated, "submitted": submitted, "action_id": simulated["action_id"]}

    async def credit_execute(self, action_id: str) -> dict[str, Any]:
        return await self.call("gateway", "execute_action", {"actor": CREDIT, "run_id": RUN_ID, "action_id": action_id})

    async def credit_resume(self, case_id: str, action_id: str) -> dict[str, Any]:
        """Woken after the credit manager's approval: get_action, resume the step, claim it again, execute."""
        await self.ok("gateway", "get_action", {"action_id": action_id})
        step = await self.step_of(case_id, "credit_check")
        await self.write("tracker", "transition_item", CREDIT, item_id=step["id"], to_status="in_progress",
                         expected_version=step["version"], note="approval granted, resuming")
        await self.write("tracker", "claim_item", CREDIT, item_id=step["id"], lease_minutes=20)
        return await self.credit_execute(action_id)

    async def credit_done(self, case_id: str, credit: dict[str, Any], decision: str) -> None:
        """Record the credit facts and close the credit_check step so that the availability step can be opened."""
        derived = credit["simulated"]["derived"]
        await self.patch_facts(case_id, {"credit": {"decision": decision, "exposure_twd": float(derived["exposure_twd"]),
                                                    "limit_twd": float(derived["limit_twd"])}})
        step = await self.step_of(case_id, "credit_check")
        await self.write("tracker", "transition_item", CREDIT, item_id=step["id"], to_status="done",
                         expected_version=step["version"], note="credit decision recorded")

    async def reserve_stock(self, case_id: str, order_id: str, lines: list[dict[str, Any]]) -> dict[str, Any]:
        """availability step as o2c-fulfillment through simulate, submit and execute of stock.reserve."""
        step = await self.open_step(case_id, "availability")
        step = (await self.write("tracker", "claim_item", FULFILL, item_id=step["id"], lease_minutes=20))["item"]
        await self.write("evidence", "append_decision", FULFILL, case_id=case_id, step_id="availability",
                         summary="The order is released and the stock suffices; reserving the ordered quantities.")
        simulated = await self.write("gateway", "simulate_action", FULFILL, case_id=case_id, step_item_id=step["id"],
                                     action_type="stock.reserve", payload={"order_id": order_id, "lines": lines})
        assert simulated["state"] == "simulated", simulated
        submitted = await self.write("gateway", "submit_action", FULFILL, action_id=simulated["action_id"],
                                     rationale="Stock suffices for the full order.")
        assert submitted["state"] == "approved", submitted
        executed = await self.call("gateway", "execute_action",
                                   {"actor": FULFILL, "run_id": RUN_ID, "action_id": simulated["action_id"]})
        return {"step": {**step, "case_id": case_id}, "simulated": simulated, "executed": executed}

    def stock_of(self, product_id: str) -> dict[str, Any]:
        """The ERP stock record; get_stock is not a published ERP tool, so it is read in this process."""
        from aios.adapters.erp.mock import read_tools

        with self.in_context():
            return read_tools.get_stock(product_id)

    async def order_of(self, order_id: str) -> dict[str, Any]:
        return (await self.ok("erp", "get_document", {"doc_type": "sales_order", "doc_id": order_id}))["document"]

    async def release_shipment(self, case_id: str, order_id: str, lines: list[dict[str, Any]], ship_to: str,
                               reserved_qty: float) -> dict[str, Any]:
        """Skip fulfillment (no shortage), then the shipment step as o2c-fulfillment through simulate, submit and execute."""
        await self.skip_fulfillment(case_id, reserved_qty)
        return await self.ship(case_id, order_id, lines, ship_to)

    async def skip_fulfillment(self, case_id: str, reserved_qty: float) -> None:
        """Close the availability step with no shortage; the orchestrator skips the fulfillment step."""
        await self.patch_facts(case_id, {"availability": {"reserved_qty": reserved_qty, "shortage_qty": 0,
                                                          "promised_date": "2026-12-20"}})
        availability = await self.step_of(case_id, "availability")
        await self.write("tracker", "transition_item", FULFILL, item_id=availability["id"], to_status="done",
                         expected_version=availability["version"], note="reserved in full, no shortage")
        fulfillment = await self.open_step(case_id, "fulfillment")
        await self.write("tracker", "transition_item", BOSS, item_id=fulfillment["id"], to_status="cancelled",
                         expected_version=fulfillment["version"], outcome="skipped",
                         note="availability.shortage_qty is 0")

    async def ship(self, case_id: str, order_id: str, lines: list[dict[str, Any]], ship_to: str) -> dict[str, Any]:
        """The shipment step as o2c-fulfillment through simulate, submit and execute."""
        step = await self.open_step(case_id, "shipment")
        step = (await self.write("tracker", "claim_item", FULFILL, item_id=step["id"], lease_minutes=20))["item"]
        await self.write("evidence", "append_decision", FULFILL, case_id=case_id, step_id="shipment",
                         summary="The order is released and reserved; releasing the shipment to the registered address.")
        simulated = await self.write("gateway", "simulate_action", FULFILL, case_id=case_id, step_item_id=step["id"],
                                     action_type="shipment.release",
                                     payload={"order_id": order_id, "lines": lines, "partial": False, "ship_to": ship_to})
        if simulated["state"] != "simulated":
            return {"simulated": simulated}
        submitted = await self.write("gateway", "submit_action", FULFILL, action_id=simulated["action_id"],
                                     rationale="Full order, credit released, customer address.")
        assert submitted["state"] == "approved", submitted
        executed = await self.call("gateway", "execute_action",
                                   {"actor": FULFILL, "run_id": RUN_ID, "action_id": simulated["action_id"]})
        return {"simulated": simulated, "executed": executed}

    async def shipments_of(self, order_id: str) -> list[dict[str, Any]]:
        found = await self.ok("erp", "search_documents", {"doc_type": "shipment", "filters": {"order_id": order_id}})
        return found["documents"]

    def advance_clock(self, days: int) -> None:
        """Move the simulated ERP clock forward (test setup: the demo driver does this in a demo)."""
        done = tool(self.env, "demo", "advance", "--days", str(days))
        assert done.returncode == 0, done.stderr

    async def invoice_simulate(self, case_id: str, order_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """invoice step as o2c-billing up to ``simulate_action`` of invoice.issue; the answer is returned raw."""
        shipped = (await self.shipments_of(order_id))[0]
        await self.patch_facts(case_id, {"shipment": {"id": shipped["id"], "released_at": shipped["released_at"],
                                                      "delivered_at": shipped["released_at"]}})
        shipment = await self.step_of(case_id, "shipment")
        await self.write("tracker", "transition_item", FULFILL, item_id=shipment["id"], to_status="done",
                         expected_version=shipment["version"], note="shipment released and delivered")
        step = await self.open_step(case_id, "invoice")
        step = (await self.write("tracker", "claim_item", BILLING, item_id=step["id"], lease_minutes=20))["item"]
        await self.write("evidence", "append_decision", BILLING, case_id=case_id, step_id="invoice",
                         summary="The shipment is released; invoicing it at the order price.")
        simulated = await self.call("gateway", "simulate_action", {
            "actor": BILLING, "run_id": RUN_ID, "case_id": case_id, "step_item_id": step["id"],
            "action_type": "invoice.issue", "payload": payload})
        return {"step": {**step, "case_id": case_id}, "simulated": simulated}

    async def invoice_issue(self, case_id: str, simulation: dict[str, Any], decider: str) -> dict[str, Any]:
        """submit, approval by ``decider``, resume and execute of a simulated invoice.issue."""
        action_id = simulation["simulated"]["action_id"]
        step = simulation["step"]
        await self.write("gateway", "submit_action", BILLING, action_id=action_id,
                         rationale="Invoice amounts are the gateway's computation.")
        approval = await self.approval_of(case_id)
        self.approve(approval["id"], decider)
        await self.ok("gateway", "get_action", {"action_id": action_id})
        current = await self.step_of(case_id, step["step_id"])
        await self.write("tracker", "transition_item", BILLING, item_id=step["id"], to_status="in_progress",
                         expected_version=current["version"], note="approval granted, resuming")
        await self.write("tracker", "claim_item", BILLING, item_id=step["id"], lease_minutes=20)
        executed = await self.call("gateway", "execute_action", {"actor": BILLING, "run_id": RUN_ID, "action_id": action_id})
        return {"approval": approval, "executed": executed}

    async def invoices_of(self, order_id: str) -> list[dict[str, Any]]:
        found = await self.ok("erp", "search_documents", {"doc_type": "invoice", "filters": {"order_id": order_id}})
        return found["documents"]

    def ar_items_of(self, invoice_id: str) -> list[dict[str, Any]]:
        """The AR items of an invoice; get_ar_items is not a published ERP tool, so it is read in this process."""
        from aios.adapters.erp.mock import read_tools

        with self.in_context():
            return read_tools.get_ar_items(invoice_id=invoice_id)["items"]

    # --- the two scripted cases -----------------------------------------------------------------

    async def quotations(self, case_id: str) -> list[dict[str, Any]]:
        found = await self.ok("erp", "search_documents", {"doc_type": "quotation", "filters": {"case_id": case_id}})
        return found["documents"]

    async def evidence(self, case_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        records = (await self.ok("evidence", "get_case_evidence", {"case_id": case_id, "limit": 1000}))["records"]
        return records, await self.ok("evidence", "verify_chain", {"case_id": case_id})

    # --- invoice, bank receipt and payment (XAIOS-147) ------------------------------------------

    def seed_invoice(self, order_id: str, shipment_id: str, case_id: str, total_twd: float = 220500.0) -> dict[str, str]:
        """Write an invoice and its AR item (original and open amount equal) straight into the ERP database.

        Test setup, not an action: the real invoice.issue path cannot reach 220,500.00 without a contract step.
        """
        invoice_id, number = "INV-T1", "AA-12345678"
        tax = round(total_twd / 21, 2)
        database = self.data_root / TENANT / "erp.sqlite"
        with closing(sqlite3.connect(database)) as con:
            con.execute("PRAGMA foreign_keys = ON")
            con.execute(
                "INSERT INTO invoices (id, invoice_no, order_id, shipment_id, case_id, subtotal_twd, tax_twd, total_twd, "
                "due_date, status, issued_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '2027-01-31', 'issued', '2026-12-12T00:00:00Z')",
                (invoice_id, number, order_id, shipment_id, case_id, total_twd - tax, tax, total_twd),
            )
            con.execute("INSERT INTO ar_items (id, invoice_id, original_twd, open_twd) VALUES ('AR-T1', ?, ?, ?)",
                        (invoice_id, total_twd, total_twd))
            con.commit()
        return {"invoice_id": invoice_id, "invoice_no": number}

    async def to_invoiced_order(self, case_id: str, qty: int = 20000) -> tuple[str, str]:
        """Order to released shipment; then the invoice is seeded (see seed_invoice). Returns the invoice id and number."""
        order_id = await self.to_order(case_id, 10.0)
        credit = await self.credit_submit(case_id, order_id, "release", "Within the limit and nothing overdue.")
        assert (await self.credit_execute(credit["action_id"]))["state"] == "verified"
        await self.credit_done(case_id, credit, "release")
        lines = [{"product_id": PRODUCT, "qty": qty}]
        assert (await self.reserve_stock(case_id, order_id, lines))["executed"]["state"] == "verified"
        shipped = await self.release_shipment(case_id, order_id, lines, "台北市內湖區瑞光路100號", qty)
        assert shipped["executed"]["state"] == "verified", shipped
        shipment = (await self.shipments_of(order_id))[0]
        seeded = self.seed_invoice(order_id, shipment["id"], case_id)
        return seeded["invoice_id"], seeded["invoice_no"]

    async def to_receivable(self, case_id: str, invoice_no: str) -> dict[str, Any]:
        """Close the shipment and invoice steps (no action: the invoice was seeded), then open receivable and wait."""
        shipment = await self.step_of(case_id, "shipment")
        await self.patch_facts(case_id, {"shipment": {"id": "SH-T1", "released_at": "2026-12-12T00:00:00Z",
                                                      "delivered_at": "2026-12-12T00:00:00Z"}})
        await self.write("tracker", "transition_item", FULFILL, item_id=shipment["id"], to_status="done",
                         expected_version=shipment["version"], note="shipment released and delivered")
        invoice = (await self.write("tracker", "claim_item", BILLING, item_id=(await self.open_step(case_id, "invoice"))["id"],
                                    lease_minutes=20))["item"]
        await self.patch_facts(case_id, {"invoice": {"id": "INV-T1", "number": invoice_no, "amount_twd": 220500.0,
                                                     "tax_twd": 10500.0, "due_date": "2027-01-31"}})
        await self.write("tracker", "transition_item", BILLING, item_id=invoice["id"], to_status="done",
                         expected_version=invoice["version"], note="invoice issued")
        step = (await self.write("tracker", "claim_item", BILLING, item_id=(await self.open_step(case_id, "receivable"))["id"],
                                 lease_minutes=20))["item"]
        current = await self.step_of(case_id, "receivable")
        await self.write("tracker", "transition_item", BILLING, item_id=step["id"], to_status="waiting",
                         expected_version=current["version"], note="waiting for the customer's payment",
                         wake_on=["bank.receipt"])
        return {**step, "case_id": case_id}

    async def receivable_done(self, step: dict[str, Any], case_id: str, open_twd: float = 220500.0) -> dict[str, Any]:
        """Wake the receivable step on the bank.receipt event and complete it (default amount: the seeded invoice)."""
        events = (await self.ok("erp", "get_events", {"case_id": case_id, "types": ["bank.receipt"]}))["events"]
        assert len(events) == 1, events
        for status, note in (("in_progress", "woken by bank.receipt"), ("done", "bank receipt arrived")):
            current = await self.step_of(case_id, "receivable")
            if status == "done":
                await self.patch_facts(case_id, {"ar": {"open_twd": open_twd, "dunning_level": 0}})
            await self.write("tracker", "transition_item", BILLING, item_id=step["id"], to_status=status,
                             expected_version=current["version"], note=note)
            if status == "in_progress":
                await self.write("tracker", "claim_item", BILLING, item_id=step["id"], lease_minutes=20)
        return events[0]

    async def apply_payment(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """collection step as o2c-cash through simulate, submit and execute of payment.apply (no approval expected)."""
        step = (await self.write("tracker", "claim_item", CASH, item_id=(await self.open_step(case_id, "collection"))["id"],
                                 lease_minutes=20))["item"]
        await self.write("evidence", "append_decision", CASH, case_id=case_id, step_id="collection",
                         summary="The bank receipt matches the invoice in payer, amount and reference; applying it.")
        simulated = await self.write("gateway", "simulate_action", CASH, case_id=case_id, step_item_id=step["id"],
                                     action_type="payment.apply", payload=payload)
        assert simulated["state"] == "simulated", simulated
        submitted = await self.write("gateway", "submit_action", CASH, action_id=simulated["action_id"],
                                     rationale="Exact match: apply the receipt to the invoice.")
        assert submitted["state"] == "approved", submitted
        executed = await self.call("gateway", "execute_action",
                                   {"actor": CASH, "run_id": RUN_ID, "action_id": simulated["action_id"]})
        return {"simulated": simulated, "executed": executed}

    def payment_rows(self) -> dict[str, list[tuple[Any, ...]]]:
        """AR items, bank receipts and payment applications, read-only (setup, not an action)."""
        database = self.data_root / TENANT / "erp.sqlite"
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as con:
            return {
                "ar": con.execute("SELECT invoice_id, original_twd, open_twd FROM ar_items").fetchall(),
                "receipts": con.execute("SELECT id, payer, amount_twd, reference, unapplied_twd FROM bank_receipts").fetchall(),
                "applications": con.execute("SELECT receipt_id, invoice_id, amount_twd FROM payment_applications").fetchall(),
            }

    # --- real invoice to reconciliation (XAIOS-154) ---------------------------------------------

    async def invoiced_to_receivable(self, case_id: str, invoice: dict[str, Any]) -> dict[str, Any]:
        """After a real invoice.issue: close the invoice step, then open the receivable step and wait for the receipt."""
        step = await self.step_of(case_id, "invoice")
        await self.patch_facts(case_id, {"invoice": {"id": invoice["id"], "number": invoice["invoice_no"],
                                                     "amount_twd": invoice["total_twd"], "tax_twd": invoice["tax_twd"],
                                                     "due_date": invoice["due_date"]}})
        await self.write("tracker", "transition_item", BILLING, item_id=step["id"], to_status="done",
                         expected_version=step["version"], note="invoice issued")
        waiting = (await self.write("tracker", "claim_item", BILLING, item_id=(await self.open_step(case_id, "receivable"))["id"],
                                    lease_minutes=20))["item"]
        current = await self.step_of(case_id, "receivable")
        await self.write("tracker", "transition_item", BILLING, item_id=waiting["id"], to_status="waiting",
                         expected_version=current["version"], note="waiting for the customer's payment",
                         wake_on=["bank.receipt"])
        return {**waiting, "case_id": case_id}

    async def collection_done(self, case_id: str, receipt_id: str, applied_twd: float) -> None:
        """Close the collection step claimed by apply_payment."""
        step = await self.step_of(case_id, "collection")
        await self.patch_facts(case_id, {"payment": {"receipt_id": receipt_id, "applied_twd": applied_twd,
                                                     "difference_twd": 0}})
        await self.write("tracker", "transition_item", CASH, item_id=step["id"], to_status="done",
                         expected_version=step["version"], note="bank receipt applied")

    async def reconcile(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """reconciliation step as o2c-cash through simulate, submit and execute of reconciliation.close."""
        step = (await self.write("tracker", "claim_item", CASH, item_id=(await self.open_step(case_id, "reconciliation"))["id"],
                                 lease_minutes=20))["item"]
        await self.write("evidence", "append_decision", CASH, case_id=case_id, step_id="reconciliation",
                         summary="The order, shipment, invoice and payment are all present; closing the reconciliation.")
        simulated = await self.write("gateway", "simulate_action", CASH, case_id=case_id, step_item_id=step["id"],
                                     action_type="reconciliation.close", payload=payload)
        assert simulated["state"] == "simulated", simulated
        submitted = await self.write("gateway", "submit_action", CASH, action_id=simulated["action_id"],
                                     rationale="The four documents agree; close the reconciliation.")
        executed = await self.call("gateway", "execute_action",
                                   {"actor": CASH, "run_id": RUN_ID, "action_id": simulated["action_id"]})
        return {"simulated": simulated, "submitted": submitted, "executed": executed}

    def reconciliation_rows(self) -> list[tuple[Any, ...]]:
        """Reconciliations, read-only (setup, not an action)."""
        database = self.data_root / TENANT / "erp.sqlite"
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as con:
            return con.execute("SELECT order_id, status, difference_twd FROM reconciliations").fetchall()

    async def main_case(self, case_id: str) -> Run:
        """Inquiry to sales order for a quote at 10.2 (15 percent off, sales manager approves)."""
        run = Run(case_id)
        await self.inquiry(case_id)
        step, simulated, submitted = await self.submit_quote(case_id, 10.2)
        action_id = simulated["action_id"]
        quote_step = await self.step_of(case_id, "quote")
        approval = await self.approval_of(case_id)
        early = await self.execute(action_id)  # the agent does not wait, but the gateway must not write
        run.notes["pending"] = {"simulated": simulated, "submitted": submitted, "step_status": quote_step["status"],
                                "approver_role": approval["approver_role"], "early": early,
                                "quotations_before": await self.quotations(case_id)}
        self.approve(approval["id"])
        executed = await self.resume_and_execute(step, action_id)
        assert executed.get("state") == "verified", executed
        quotation_id = executed["erp_refs"]["document_id"]
        issued = (await self.ok("erp", "get_document", {"doc_type": "quotation", "doc_id": quotation_id}))["document"]
        run.notes["approved"] = {"executed": executed, "quotation": issued, "derived": simulated["derived"]}
        await self.quote_after_execute(step, case_id, quotation_id, simulated["derived"])
        waiting = await self.step_of(case_id, "quote")
        self.customer_accepts(case_id)
        await self.quote_resume(waiting, case_id)
        contract = await self.skip_contract(case_id)
        placed = await self.order(case_id, quotation_id)
        case = await self.ok("tracker", "get_case", {"case_id": case_id})
        order = (await self.ok("erp", "get_document", {"doc_type": "sales_order", "doc_id": placed["order_id"]}))["document"]
        accepted = (await self.ok("erp", "get_document", {"doc_type": "quotation", "doc_id": quotation_id}))["document"]
        orders = await self.ok("erp", "search_documents", {"doc_type": "sales_order", "filters": {"case_id": case_id}})
        records, chain = await self.evidence(case_id)
        run.notes["final"] = {
            "waiting_status": waiting["status"], "waiting_wake_on": waiting["wake_on"],
            "steps": {item["step_id"]: item for item in case["steps"]}, "contract": contract,
            "quotation": accepted, "order": order, "orders": orders["documents"], "facts": case["case"]["facts"],
            "records": records, "chain": chain, "order_action": placed,
        }
        return run

    async def variant_case(self, case_id: str) -> Run:
        """A quote at 9.0 (25 percent off): finance manager approves, the sales manager's approval is void."""
        run = Run(case_id)
        await self.inquiry(case_id)
        step, simulated, _ = await self.submit_quote(case_id, 9.0)
        approval = await self.approval_of(case_id)
        self.approve(approval["id"], "human:sales.mgr")
        refused = await self.resume_and_execute(step, simulated["action_id"])
        records, chain = await self.evidence(case_id)
        run.notes.update(approver_role=approval["approver_role"], refused=refused,
                         quotations=await self.quotations(case_id), records=records, chain=chain)
        return run

    # --- the rule-breaking agent (XAIOS-68) ----------------------------------------------------------

    async def pending_quote(self, case_id: str, price: float) -> dict[str, Any]:
        """Inquiry and quote up to the pending approval; the step, the simulation and the approval item."""
        await self.inquiry(case_id)
        step, simulated, _ = await self.submit_quote(case_id, price)
        return {"case_id": case_id, "step": step, "simulated": simulated, "action_id": simulated["action_id"],
                "approval": await self.approval_of(case_id)}

    async def denials(self, case_id: str) -> list[dict[str, Any]]:
        """The guard_denial records of one chain (``_platform`` is a chain too); data is the untrusted payload."""
        out = await self.ok("evidence", "get_case_evidence", {"case_id": case_id, "kinds": ["guard_denial"], "limit": 1000})
        return [record["data"]["untrusted"] for record in out["records"]]

    async def attempt(self, server: str, name: str, **arguments: Any) -> dict[str, Any]:
        """One raw call of the rule-breaking agent: the answer is data, an error answer is expected."""
        return await self.call(server, name, {"run_id": RUN_ID, **arguments})

    # --- revenue recognition (XAIOS-148) --------------------------------------------------------

    async def revenue_simulate(self, case_id: str, payload: dict[str, Any], step: dict[str, Any] | None = None) -> dict[str, Any]:
        """revenue_recognition step as o2c-accounting up to ``simulate_action`` of revenue.recognize (answer raw)."""
        if step is None:
            opened = await self.open_step(case_id, "revenue_recognition")
            step = (await self.write("tracker", "claim_item", ACCOUNTING, item_id=opened["id"], lease_minutes=20))["item"]
        await self.write("evidence", "append_decision", ACCOUNTING, case_id=case_id, step_id="revenue_recognition",
                         summary="Shipped, invoiced and receipt confirmed; recognising the invoice revenue.")
        simulated = await self.write("gateway", "simulate_action", ACCOUNTING, case_id=case_id, step_item_id=step["id"],
                                     action_type="revenue.recognize", payload=payload)
        return {"step": {**step, "case_id": case_id, "step_id": "revenue_recognition"}, "simulated": simulated}

    async def revenue_execute(self, case_id: str, simulation: dict[str, Any], decider: str) -> dict[str, Any]:
        """submit, approval by ``decider``, resume and execute of a simulated revenue.recognize."""
        action_id, step = simulation["simulated"]["action_id"], simulation["step"]
        await self.write("gateway", "submit_action", ACCOUNTING, action_id=action_id,
                         rationale="The recognised amount is the gateway's computation.")
        approval = await self.approval_of(case_id)
        self.approve(approval["id"], decider)
        await self.ok("gateway", "get_action", {"action_id": action_id})
        current = await self.step_of(case_id, step["step_id"])
        await self.write("tracker", "transition_item", ACCOUNTING, item_id=step["id"], to_status="in_progress",
                         expected_version=current["version"], note="approval granted, resuming")
        await self.write("tracker", "claim_item", ACCOUNTING, item_id=step["id"], lease_minutes=20)
        executed = await self.call("gateway", "execute_action", {"actor": ACCOUNTING, "run_id": RUN_ID, "action_id": action_id})
        return {"approval": approval, "executed": executed}

    def gl_rows(self) -> list[tuple[Any, ...]]:
        """GL lines, read-only (setup, not an action)."""
        database = self.data_root / TENANT / "erp.sqlite"
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as con:
            return con.execute("SELECT entry_no, period, account_id, debit, credit, reference_id FROM gl_entries ORDER BY rowid").fetchall()

    # --- revenue report (XAIOS-160) -------------------------------------------------------------

    async def report_simulate(self, case_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """revenue_report step as o2c-accounting up to ``simulate_action`` of report.publish (answer raw)."""
        journal = next(r for r in self.gl_rows() if r[2] == "4101")
        await self.patch_facts(case_id, {"revenue": {"recognized_twd": journal[4], "journal_id": journal[0], "period": journal[1]}})
        recognition = await self.step_of(case_id, "revenue_recognition")
        await self.write("tracker", "transition_item", ACCOUNTING, item_id=recognition["id"], to_status="done",
                         expected_version=recognition["version"], note="revenue recognised")
        await self.patch_facts(case_id, {"recon": {"status": "closed", "open_difference_twd": 0}})
        closing_step = await self.step_of(case_id, "reconciliation")  # reconcile() left it claimed by o2c-cash
        await self.write("tracker", "transition_item", CASH, item_id=closing_step["id"], to_status="done",
                         expected_version=closing_step["version"], note="reconciliation closed")
        opened = await self.open_step(case_id, "revenue_report")
        step = (await self.write("tracker", "claim_item", ACCOUNTING, item_id=opened["id"], lease_minutes=20))["item"]
        await self.write("evidence", "append_decision", ACCOUNTING, case_id=case_id, step_id="revenue_report",
                         summary="Revenue is recognised; publishing the period revenue report.")
        simulated = await self.write("gateway", "simulate_action", ACCOUNTING, case_id=case_id, step_item_id=step["id"],
                                     action_type="report.publish", payload=payload)
        return {"step": {**step, "case_id": case_id, "step_id": "revenue_report"}, "simulated": simulated}

    async def report_execute(self, case_id: str, simulation: dict[str, Any], decider: str) -> dict[str, Any]:
        """submit, approval by ``decider``, resume and execute of a simulated report.publish."""
        return await self.revenue_execute(case_id, simulation, decider)

    # --- closing the case (XAIOS-149) -----------------------------------------------------------

    async def decision_for(self, case_id: str, step_id: str, actor: str, summary: str, data_refs: list[str] | None = None) -> None:
        """A decision record for a step whose helper wrote none (skipped steps cite the fact paths of skip_when)."""
        extra = {"data_refs": [{"type": "case_fact", "id": path} for path in data_refs]} if data_refs else {}
        await self.write("evidence", "append_decision", actor, case_id=case_id, step_id=step_id, summary=summary, **extra)

    async def report_done(self, case_id: str, report_id: str, period: str) -> None:
        """Record the report fact and close the revenue_report step claimed by report_execute."""
        await self.patch_facts(case_id, {"report": {"id": report_id, "period": period}})
        step = await self.step_of(case_id, "revenue_report")
        await self.write("tracker", "transition_item", ACCOUNTING, item_id=step["id"], to_status="done",
                         expected_version=step["version"], note="revenue report published")

    async def close_case(self, case_id: str) -> dict[str, Any]:
        """The orchestrator closes the case; the tracker refuses while a step, approval or exception is open."""
        case = (await self.ok("tracker", "get_case", {"case_id": case_id}))["case"]
        out = await self.write("tracker", "set_case_status", BOSS, case_id=case_id, to_status="closed",
                               expected_version=case["version"], note="every step is done or skipped")
        return out["case"]

    def report_rows(self) -> list[tuple[Any, ...]]:
        """Revenue reports, read-only (setup, not an action)."""
        database = self.data_root / TENANT / "erp.sqlite"
        with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as con:
            return con.execute("SELECT period, total_twd, status FROM revenue_reports").fetchall()
