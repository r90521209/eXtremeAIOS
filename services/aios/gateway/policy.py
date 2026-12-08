"""Autonomy levels: the configured grant and the runtime downgrade (docs/specs/gateway.md).

``<data root>/<tenant>/gateway/autonomy_state.json`` holds the runtime downgrades as one flat
JSON object, action type to level::

    {"quote.issue": 2, "stock.reserve": 1}

A level is an integer from 1 to 5. A missing file means no downgrade. Anything else that
cannot be understood exactly (not UTF-8 JSON, not an object, a repeated key, a level outside
1 to 5, an action type that is not in the catalogue, a read error) raises
:class:`AutonomyStateError`; it is never taken to mean "not downgraded". The file is read on
every call, so a new downgrade applies at once. The gateway only reads it here.

The effective level is the lower of the configured and the runtime level. Approval gate
evaluation (gateway.md section 5) is not part of this module yet (XAIOS-59).
"""

from __future__ import annotations

import json
import os
from collections.abc import Collection
from pathlib import Path

__all__ = ["AUTONOMY_STATE_NAME", "AutonomyStateError", "effective_level", "read_autonomy_state"]

AUTONOMY_STATE_NAME = "autonomy_state.json"


class AutonomyStateError(Exception):
    """The downgrade state exists but cannot be trusted."""


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _ in pairs]
    repeated = sorted({key for key in keys if keys.count(key) > 1})
    if repeated:
        raise ValueError(f"repeated key(s): {', '.join(repeated)}")
    return dict(pairs)


def read_autonomy_state(path: Path, action_types: Collection[str]) -> dict[str, int]:
    """Return the downgrades in ``path`` (empty if there is no such file)."""
    try:
        try:
            os.lstat(path)
        except FileNotFoundError:
            return {}
        state = json.loads(path.read_bytes().decode("utf-8"), object_pairs_hook=_unique_keys)
    except (OSError, ValueError, RecursionError) as exc:
        raise AutonomyStateError(f"cannot read autonomy state {path}: {exc}") from exc
    if not isinstance(state, dict):
        raise AutonomyStateError(f"autonomy state {path}: expected an object of action type to level")
    for action_type, level in state.items():
        if action_type not in action_types:
            raise AutonomyStateError(f"autonomy state {path}: unknown action type '{action_type}'")
        if type(level) is not int or not 1 <= level <= 5:
            raise AutonomyStateError(
                f"autonomy state {path}: level of '{action_type}' must be an integer from 1 to 5, got {level!r}"
            )
    return state


def effective_level(configured: int, downgrade: int | None) -> int:
    """The lower of the configured level and the runtime downgrade; a downgrade never raises."""
    return configured if downgrade is None else min(configured, downgrade)
