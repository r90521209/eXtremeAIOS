"""XAIOS-238: the typed-amount scanner classifies the data set as expected (gateway spec)."""

from __future__ import annotations

from pathlib import Path

import yaml
from aios.gateway.actions._typed_amounts import find_typed_amounts

DATA = Path(__file__).resolve().parents[1] / "data" / "typed_amounts.yaml"


def test_typed_amounts_data_set_is_classified_as_expected() -> None:
    data = yaml.safe_load(DATA.read_text(encoding="utf-8"))
    assert data["block"] and data["allow"]
    missed = [t for t in data["block"] if not find_typed_amounts(t)]
    wrongly_blocked = {t: find_typed_amounts(t) for t in data["allow"] if find_typed_amounts(t)}
    assert not missed and not wrongly_blocked, (
        f"block entries not detected: {missed}; allow entries wrongly detected: {wrongly_blocked}"
    )
