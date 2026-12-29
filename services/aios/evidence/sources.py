"""Read-only sources of the completeness check (``completeness.StepSource`` / ``ActionSource``).

Shared by the evidence server (``check_step_completeness``) and the tracker's case close (D64), so
both judge the same data the same way. Neither source creates files: the tracker adapter and the
gateway store are opened on first use, and the store only if its file already exists.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from aios.common.context import get_context
from aios.common.errors import ToolError
from aios.evidence import completeness

__all__ = ["ActionSource", "StepSource"]


class StepSource:
    """The tracker side of the completeness check: reads the local tracker (read-only use).

    The adapter is opened on first use, so starting the server creates no tracker file.
    """

    def __init__(self, adapter: Any = None) -> None:
        self._adapter = adapter

    def _tracker(self) -> Any:
        if self._adapter is None:
            from aios.adapters.tracker.local import LocalTrackerAdapter

            self._adapter = LocalTrackerAdapter()
        return self._adapter

    def process_id(self, case_id: str) -> str | None:
        try:
            case = self._tracker().get(case_id)
        except ToolError:
            return None
        if case.get("type") != "case" or not isinstance(case.get("process_id"), str):
            return None
        return str(case["process_id"])

    def step_item(self, case_id: str, step_id: str) -> completeness.StepItem | None:
        for item in self._tracker().search(type="step", case_id=case_id):
            if item.get("step_id") == step_id:
                return completeness.StepItem(
                    item_id=item["id"],
                    status=item["status"],
                    outcome=item.get("outcome"),
                    action_ids=tuple(item.get("action_ids") or ()),
                )
        return None


def _as_request(record: Mapping[str, Any]) -> completeness.ActionRequest:
    return completeness.ActionRequest(
        action_id=record["action_id"],
        action=record["action_type"],
        status=record["state"],
        step_item_id=record.get("step_item_id"),
    )


class ActionSource:
    """The gateway side of the completeness check: reads the gateway's action store.

    The store is opened only when its file exists, so reading creates no gateway data.
    """

    def __init__(self, store: Any = None) -> None:
        self._store = store

    def _open(self) -> Any:
        if self._store is None:
            from aios.gateway.store import DB_NAME, ActionStore

            if not (get_context().data_dir / "gateway" / DB_NAME).is_file():
                return None
            self._store = ActionStore()
        return self._store

    def requests_for_step_item(self, step_item_id: str) -> list[completeness.ActionRequest]:
        store = self._open()
        return [] if store is None else [_as_request(r) for r in store.list_for_step_item(step_item_id)]

    def get_request(self, action_id: str) -> completeness.ActionRequest | None:
        from aios.gateway.store import UnknownActionRequest

        store = self._open()
        if store is None:
            return None
        try:
            return _as_request(store.get(action_id))
        except UnknownActionRequest:
            return None
