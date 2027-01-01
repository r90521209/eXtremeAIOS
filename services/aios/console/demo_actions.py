"""Demo actions behind the guarded ``/demo/...`` routes: approve or reject on the screen (XAIOS-325).

Spec: docs/specs/ops-console.md sections 5.6 and 5.12. The effect is that of ``python -m aios.tools.approve``: the
decision goes through :func:`aios.tools.approve.record_decision`, with the same roster, and every refusal of that code
applies. The decider is never taken from the request: it is the holder of the approval item's ``approver_role`` in
the ``human_users`` configuration of the local tracker adapter. Who pressed the button (``pressed_by``) is written
to ``<data dir>/demo/pressed.jsonl``; it is not evidence and it decides nothing.

Registered by :class:`aios.console.server.ConsoleService` in demo mode only; the guards (loopback peer, ``Host``, demo
token) have passed before a handler runs.
"""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Callable
from typing import Any

import yaml

from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock
from aios.common.context import REPO_ROOT
from aios.common.errors import ToolError
from aios.console.server import ConsoleService, DemoError, DemoHandler, DemoRequest
from aios.tools.approve import DECISIONS, Refused, record_decision

__all__ = ["approval_decision_handler"]

MAX_PRESSED_BY = 100  # characters; technical bounds of the request, not business thresholds
MAX_NOTE = 2000
_PRESSED_LOCK = threading.Lock()  # request threads append one whole line at a time


def _is_text(value: Any, limit: int) -> bool:
    if not isinstance(value, str) or len(value) > limit:
        return False
    try:
        value.encode("utf-8")  # a lone surrogate could not be written after the decision
    except UnicodeEncodeError:
        return False
    return True


def _parse(body: Any) -> tuple[str, str | None, str]:
    """``(decision, note, pressed_by)``; no other field of the request is read."""
    if not isinstance(body, dict):
        raise DemoError(400, "the body must be a JSON object")
    decision, note, pressed_by = body.get("decision"), body.get("note"), body.get("pressed_by")
    if decision not in DECISIONS:
        raise DemoError(400, f"decision must be one of: {', '.join(DECISIONS)}")
    if not _is_text(pressed_by, MAX_PRESSED_BY) or not pressed_by.strip():
        raise DemoError(400, f"pressed_by must be a non-blank string of at most {MAX_PRESSED_BY} characters")
    if note is not None and not _is_text(note, MAX_NOTE):
        raise DemoError(400, f"note must be a string of at most {MAX_NOTE} characters")
    return decision, note, pressed_by


def _configured_holder(adapter: LocalTrackerAdapter, tenant: str, role: str) -> str | None:
    """The first simulated user of ``human_users`` that ``resolve_human`` says holds ``role``."""
    path = REPO_ROOT / "config" / "tenants" / tenant / "adapters" / "work-tracker.local.yaml"
    if not path.is_file():
        return None
    config = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    for user in (config.get("identities") or {}).get("human_users") or []:
        user_id = user.get("id")
        if isinstance(user_id, str) and role in adapter.resolve_human(user_id):
            return user_id
    return None


def approval_decision_handler(
    service: ConsoleService, holder_of: Callable[[str], str | None] | None = None
) -> DemoHandler:
    """The handler of ``POST /demo/approvals/{item_id}/decision``; ``holder_of`` (role -> user) is for tests."""
    roster = frozenset(service.config.roster)
    pressed = service.context.data_dir / "demo" / "pressed.jsonl"

    def handle(request: DemoRequest) -> dict[str, Any]:
        decision, note, pressed_by = _parse(request.body)
        item_id = request.params["item_id"]
        adapter = LocalTrackerAdapter()  # one per request: requests run in threads
        try:
            item = adapter.get(item_id)
        except ToolError as exc:
            if exc.code == "TRACKER_UNAVAILABLE":
                raise
            raise DemoError(409, f"item {item_id!r} does not exist") from exc
        if item["type"] != "approval":  # there is no role to look up; the wording of the approve command
            raise DemoError(409, f"item {item_id!r} is not an approval")
        role = item["approver_role"]
        decider = holder_of(role) if holder_of else _configured_holder(adapter, service.context.tenant, role)
        if decider is None:
            raise DemoError(409, f"no user holds the role {role!r}; nothing was recorded")
        try:
            decided = record_decision(adapter, item_id, decider, decision, note, roster=roster)
        except Refused as exc:
            raise DemoError(409, str(exc)) from exc
        answer: dict[str, Any] = {"item_id": item_id, "status": decided["status"], "decided_by": decider}

        # The decision cannot be undone from here on: a failed write is reported, and the other is still tried.
        missing: list[str] = []
        if decision == "rejected" and note and note.strip():
            try:
                adapter.comment(item_id, note, author=decider)  # how the agent reads the reason (get_case)
            except Exception as exc:  # noqa: BLE001 - class only
                print(f"console: {type(exc).__name__} writing the rejection comment", file=sys.stderr, flush=True)
                missing.append("comment")
        line = {"item_id": item_id, "decision": decision, "decided_by": decider, "pressed_by": pressed_by,
                "at": clock.now().isoformat(timespec="microseconds")}
        try:
            with _PRESSED_LOCK:
                pressed.parent.mkdir(parents=True, exist_ok=True)
                with pressed.open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001 - class only
            print(f"console: {type(exc).__name__} writing pressed.jsonl", file=sys.stderr, flush=True)
            missing.append("pressed")
        if missing:
            answer["not_recorded"] = missing
        return answer

    return handle
