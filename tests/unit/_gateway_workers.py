"""Child-process entry point for the gateway store concurrency test (spawn context)."""

from __future__ import annotations

import os


def race_to_executing(data_root: str, action_ids: list[str], barrier, results) -> None:
    """For every id, meet the other process at the barrier and try approved -> executing."""
    os.environ["AIOS_TENANT"] = "t-test"
    os.environ["AIOS_DATA_DIR"] = data_root
    from aios.gateway.store import ActionStore, IllegalTransition

    store = ActionStore()
    for action_id in action_ids:
        barrier.wait(timeout=60)
        try:
            store.transition(action_id, "approved", "executing", {"execution": {"idempotency_key": action_id}})
        except IllegalTransition:
            results.put((action_id, "refused"))
        except Exception as exc:  # noqa: BLE001 - reported to the parent, which fails on it
            results.put((action_id, f"error: {type(exc).__name__}: {exc}"))
        else:
            results.put((action_id, "won"))
