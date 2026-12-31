"""Gateway startup (docs/specs/gateway.md section 1) and the suspend flag.

:func:`start` returns a :class:`Gateway` or raises :class:`GatewayStartupError`; the order is
fixed so that nothing is created on disk for a gateway that must not run:

1. the two injection points are present: the ERP adapter and the tracker rules layer (D34: no
   credential mechanism here; their methods are defined by the stories that call them);
2. the configuration passes the same rules as ``scripts/validate_config.py``;
3. the gateway's own checks, which do not depend on tenant switches: the five documents are
   not empty, and every approval gate mode is allowed at the configured autonomy level even
   when ``autonomy.enforce_ceiling`` is false (D34);
4. the runtime downgrade state can be read and ``downgrade_triggers`` can be understood;
5. the action store is opened;
6. the evidence chains are checked (XAIOS-250, :mod:`aios.gateway.chain_check`); a gateway that
   must be suspended but cannot write the flag does not start;
7. the autonomy downgrade is evaluated (XAIOS-229, :mod:`aios.gateway.downgrade`).

Suspend flag: while ``<data root>/<tenant>/gateway/suspended.json`` exists, whatever it
contains, every gateway tool that is not declared ``access: read`` in the contract fails with
``SUSPENDED``. It is looked up on every call. The evidence chain check writes it; the gateway
never removes it (a person does, with :mod:`aios.tools.gate`).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

import yaml

from aios.common.config import REPO_ROOT, Config, ConfigInvalid, load_for_service
from aios.common.context import get_context
from aios.common.errors import ToolError
from aios.gateway import (
    chain_check,
    downgrade,
    execute,
    policy,
    prechecks,
    simulate,
    submission,
    submit,
)
from aios.gateway.prechecks import TrackerRules, _is_text
from aios.gateway.store import ActionStore, IllegalTransition, UnknownActionRequest

__all__ = [
    "SUSPEND_FLAG_NAME",
    "ErpAdapter",
    "Gateway",
    "GatewayStartupError",
    "TrackerRules",
    "start",
    "start_or_exit",
]

SUSPEND_FLAG_NAME = chain_check.SUSPEND_FLAG_NAME


class ErpAdapter(Protocol):
    """Injection point for the ERP adapter that can write. Only the gateway holds one."""

    def preview(
        self, erp_op: str, payload: Mapping[str, Any], derived: Mapping[str, Any], *, case_id: str
    ) -> Mapping[str, Any]:
        """What ``erp_op`` would change, without changing anything (gateway.md section 2, step 6).

        ``case_id`` is the case the pre-checks verified. Raises
        :class:`~aios.gateway.simulate.PreviewRejected` when the ERP refuses the data for an
        integrity reason, ``ToolError`` ``ERP_UNAVAILABLE`` when it cannot be reached.
        """
        ...

    def execute(
        self, erp_op: str, payload: Mapping[str, Any], derived: Mapping[str, Any], *, case_id: str, idempotency_key: str
    ) -> Mapping[str, Any]:
        """Carry out ``erp_op`` once per ``idempotency_key`` (gateway.md section 4.3).

        Returns the ERP references of the result (``document_type``, ``document_id``). Raises
        ``ToolError`` ``ERP_UNAVAILABLE`` or ``TIMEOUT`` when the ERP cannot be reached; any other
        failure is an exception and the write did not happen.
        """
        ...

    def recorded_write(self, erp_op: str, *, idempotency_key: str) -> bool:
        """Whether a write of ``erp_op`` is recorded under ``idempotency_key``; reads only (gateway.md section 4.5).

        ``False`` allows the gateway to write, so it must be certain: nothing is recorded under the key
        and no write under it is still under way. A key recorded for another operation raises. Raises
        ``ToolError`` ``ERP_UNAVAILABLE`` or ``TIMEOUT`` when the ERP cannot be asked.
        """
        ...

    # Read-only access for the action modules (shapes of the ERP read tools: ``{"customer": ...}``,
    # ``{"unit_price": ...}``, ``{"document": ...}``, ``{"documents": [...]}`` or ``{"error": {...}}``).
    def get_customer(self, customer_id: Any) -> Mapping[str, Any]: ...

    def get_product(self, product_id: Any) -> Mapping[str, Any]: ...

    def get_price(self, product_id: Any, qty: Any, customer_id: Any = None) -> Mapping[str, Any]: ...

    def get_stock(self, product_id: Any) -> Mapping[str, Any]: ...

    def get_document(self, doc_type: Any, doc_id: Any) -> Mapping[str, Any]: ...

    def search_documents(self, doc_type: Any, filters: Any = None, limit: Any = None) -> Mapping[str, Any]: ...


class GatewayStartupError(Exception):
    """The gateway must not start; ``reasons`` says why."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = list(reasons)


def _check_documents(config: Config) -> list[str]:
    """The validator skips its cross checks for an empty file; the gateway does not accept one."""
    documents = {
        "roster": config.roster,
        "approval gates": config.tenant["approvals"],
        "autonomy grants": config.tenant["autonomy"],
        "business rules": config.tenant["business_rules"],
    }
    reasons = [
        f"gateway: {name}: missing or empty"
        for name, doc in documents.items()
        if not isinstance(doc, Mapping) or not doc
    ]
    declared = [p["id"] for p in config.platform.get("processes") or []]
    if not declared:
        reasons.append("gateway: action catalog: no process is declared")
    reasons += [
        f"gateway: action catalog of process '{pid}': missing or empty"
        for pid in declared
        if pid not in config.processes
    ]
    return reasons


def _check_gate_modes(config: Config) -> list[str]:
    """Every gate mode is allowed at the configured level, whatever ``enforce_ceiling`` says."""
    gates = config.tenant["approvals"]["gates"]
    autonomy = config.tenant["autonomy"]
    reasons = []
    for process in config.processes.values():
        for action_type in process["actions"]:
            mode = gates[action_type]["mode"]
            level = autonomy["grants"][action_type]["level"]
            if mode not in autonomy["level_rules"][str(level)]["allowed_gate_modes"]:
                reasons.append(
                    f"gateway: gate '{action_type}' mode '{mode}' is not permitted at autonomy level {level}"
                )
    return reasons


def _read_tools(root: Path) -> frozenset[str]:
    text = (root / "contracts" / "gateway.tools.yaml").read_text(encoding="utf-8")
    tools = yaml.safe_load(text)["tools"]
    return frozenset(name for name, tool in tools.items() if tool.get("access") == "read")


class Gateway:
    """A started gateway: the validated configuration, the store and the injected interfaces."""

    def __init__(
        self,
        config: Config,
        store: ActionStore,
        read_tools: frozenset[str],
        erp: ErpAdapter,
        tracker: TrackerRules,
    ) -> None:
        self.config = config
        self.store = store
        self.erp = erp
        self.tracker = tracker
        self.actions: Mapping[str, Any] = MappingProxyType(
            {name: action for p in config.processes.values() for name, action in p["actions"].items()}
        )
        self.roster: Mapping[str, Any] = config.roster
        self.approvals: Mapping[str, Any] = config.tenant["approvals"]
        self.autonomy: Mapping[str, Any] = config.tenant["autonomy"]
        self.business_rules: Mapping[str, Any] = config.tenant["business_rules"]
        self._read_tools = read_tools
        self._state_dir = get_context().data_dir / "gateway"
        self.suspended = False  # set when the flag could not be written; holds until the process ends

    def effective_level(self, action_type: str) -> int:
        """The level that applies now. Raises AutonomyStateError if the state cannot be read."""
        if action_type not in self.actions:
            raise ToolError("UNKNOWN_ACTION", f"'{action_type}' is not in the action catalog")
        downgrades = policy.read_autonomy_state(self._state_dir / policy.AUTONOMY_STATE_NAME, self.actions)
        return policy.effective_level(
            self.autonomy["grants"][action_type]["level"], downgrades.get(action_type)
        )

    def evaluate_gate(
        self,
        action_type: str,
        *,
        payload: Mapping[str, Any],
        derived: Mapping[str, Any],
        case: Mapping[str, Any],
    ) -> policy.GateDecision:
        """Does this action need a human, and which role? Uses the level that applies now."""
        level = self.effective_level(action_type)  # refuses an unknown action first
        return policy.evaluate_gate(
            self.approvals["gates"][action_type],
            level=level,
            level_rules=self.autonomy["level_rules"],
            policy_version=self.approvals["policy_version"],
            facts={"payload": payload, "derived": derived, "case": case},
        )

    def precheck_simulation(
        self, actor: str, run_id: str, case_id: str, step_item_id: str, action_type: str, payload: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        """Refuse an illegal ``simulate_action`` call, else return its step item (see prechecks)."""
        self.check_not_suspended(prechecks.TOOL)
        return prechecks.check_simulation(
            tracker=self.tracker,
            roster=self.roster,
            processes=self.config.processes,
            actor=actor,
            run_id=run_id,
            case_id=case_id,
            step_item_id=step_item_id,
            action_type=action_type,
            payload=payload,
        )

    def precheck_submission(self, actor: str, run_id: str, action_id: str, rationale: str) -> dict[str, Any]:
        """Refuse an illegal ``submit_action`` call, else return the action record (see submission)."""
        self.check_not_suspended(submission.TOOL)
        return submission.check_submission(self, actor, run_id, action_id, rationale)

    def simulate_action(
        self, actor: str, run_id: str, case_id: str, step_item_id: str, action_type: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        """Run the whole simulation (see :mod:`aios.gateway.simulate`); pre-check refusals pass unchanged."""
        return simulate.simulate(self, actor, run_id, case_id, step_item_id, action_type, payload)

    def submit_action(self, actor: str, run_id: str, action_id: str, rationale: str) -> dict[str, Any]:
        """Submit a simulated action (see :mod:`aios.gateway.submit`); pre-check refusals pass unchanged."""
        return submit.submit(self, actor, run_id, action_id, rationale)

    def execute_action(self, actor: str, run_id: str, action_id: str) -> dict[str, Any]:
        """Execute an approved action and verify it (see :mod:`aios.gateway.execute`)."""
        return execute.execute(self, actor, run_id, action_id)

    def list_actions(self, actor: str) -> dict[str, Any]:
        """The action types the roster grants ``actor``, with payload fields, gate mode and autonomy level."""
        if not _is_text(actor):
            raise ToolError("SCHEMA_VIOLATION", "actor must be a non-blank string; fix it and call again.")
        if actor not in self.roster:
            raise ToolError("NOT_IN_ROSTER", "actor is not a registered agent in the roster; use your own agent id.")
        listed = []
        for action_type in self.roster[actor]["actions"]:
            action = self.actions.get(action_type)
            if action is None:
                continue
            listed.append(
                {
                    "action_type": action_type,
                    "risk": action.get("risk"),
                    "payload": list(action["payload"]),
                    "gate_mode": self.approvals["gates"][action_type]["mode"],
                    "autonomy_level": self.effective_level(action_type),
                }
            )
        return {"actions": listed}

    def _record(self, action_id: Any) -> dict[str, Any]:
        if not _is_text(action_id):
            raise ToolError("SCHEMA_VIOLATION", "action_id must be a non-blank string; fix it and call again.")
        try:
            return self.store.get(action_id)
        except UnknownActionRequest:
            raise ToolError("SCHEMA_VIOLATION", "there is no action with this action_id.") from None

    def get_action(self, action_id: str) -> dict[str, Any]:
        """One action request and its state history (read only; ``SCHEMA_VIOLATION`` for an unknown id)."""
        record = self._record(action_id)
        return {"action": record, "history": self.store.history(action_id)}

    def cancel_action(self, actor: str, run_id: str, action_id: str, reason: str) -> dict[str, Any]:
        """Expire a ``simulated`` or ``pending_approval`` request of ``actor`` (gateway.md section 7).

        An already expired request answers the same (idempotent); any other state is refused.
        A cancelled ``pending_approval`` request also expires its tracker approval item (the only
        change the gateway makes to an approval; it can never approve).
        """
        self.check_not_suspended("cancel_action")
        for name, value in (("actor", actor), ("run_id", run_id), ("reason", reason)):
            if not _is_text(value):
                raise ToolError("SCHEMA_VIOLATION", f"{name} must be a non-blank string; fix it and call again.")
        record = self._record(action_id)
        if record["actor"] != actor:
            raise ToolError("ACTOR_MISMATCH", "this action was simulated by another actor; cancel only your own.")
        state = record["state"]
        if state == "expired":
            return {"action_id": action_id, "state": "expired"}
        if state not in ("simulated", "pending_approval"):
            raise ToolError("SCHEMA_VIOLATION", f"an action in state {state} cannot be cancelled.")
        try:
            expired = submission.expire_request(self, record, f"cancelled by {actor}: {reason}"[:400], state)
        except IllegalTransition:  # another call moved it first: answer from what it is now
            expired = self.store.get(action_id)
            if expired["state"] != "expired":
                raise ToolError(
                    "SCHEMA_VIOLATION", f"an action in state {expired['state']} cannot be cancelled."
                ) from None
        if state == "pending_approval":  # no dangling approval item; the step stays awaiting_approval
            self.tracker.expire_approval(action_id, run_id)
        return {"action_id": action_id, "state": expired["state"]}

    def check_not_suspended(self, tool: str) -> None:
        """Raise ``SUSPENDED`` if ``tool`` can write and the suspend flag is there.

        Call it first in every tool. A tool the contract does not declare as read-only counts
        as writing; a flag whose presence cannot be determined counts as present.
        """
        if tool in self._read_tools:
            return
        if not self.suspended:
            try:
                os.lstat(self._state_dir / SUSPEND_FLAG_NAME)
            except FileNotFoundError:
                return
            except OSError:
                pass
        raise ToolError(
            "SUSPENDED",
            f"The action gateway is suspended; {tool} was not performed. "
            "Open an exception work item and stop; a human decides when to resume.",
        )


def start(
    *,
    erp: ErpAdapter | None = None,
    tracker: TrackerRules | None = None,
    root: Path | None = None,
) -> Gateway:
    """Run every startup check and return the gateway; the tenant comes from the context."""
    missing = [
        f"gateway: missing injected interface: {name}"
        for name, value in (("ERP adapter", erp), ("tracker rules layer", tracker))
        if value is None
    ]
    if missing:
        raise GatewayStartupError(missing)
    base = REPO_ROOT if root is None else root
    try:
        config = load_for_service(base)
        reasons = _check_documents(config) or _check_gate_modes(config)
        if reasons:
            raise GatewayStartupError(reasons)
        actions = {name for p in config.processes.values() for name in p["actions"]}
        policy.read_autonomy_state(
            get_context().data_dir / "gateway" / policy.AUTONOMY_STATE_NAME, actions
        )
        downgrade.read_triggers(config.tenant["autonomy"])
        gateway = Gateway(config, ActionStore(base), _read_tools(base), erp, tracker)
        if not chain_check.check(gateway):
            raise GatewayStartupError(["gateway: an evidence chain check failed and the suspend flag is not written"])
        downgrade.evaluate(gateway)
        return gateway
    except downgrade.TriggerError as exc:
        raise GatewayStartupError([str(exc)]) from exc
    except GatewayStartupError:
        raise
    except ConfigInvalid as exc:
        raise GatewayStartupError(exc.report.errors) from exc
    except policy.AutonomyStateError as exc:
        raise GatewayStartupError([str(exc)]) from exc
    except Exception as exc:  # any crash during startup must stop the gateway
        raise GatewayStartupError([f"gateway startup failed: {type(exc).__name__}: {exc}"]) from exc


def start_or_exit(
    *,
    erp: ErpAdapter | None = None,
    tracker: TrackerRules | None = None,
    root: Path | None = None,
) -> Gateway:
    """:func:`start`, or write the reasons to stderr and exit with status 1 (fail-closed)."""
    try:
        return start(erp=erp, tracker=tracker, root=root)
    except GatewayStartupError as exc:
        for reason in exc.reasons:
            print(f"ERROR {reason}", file=sys.stderr)
    raise SystemExit(1)
