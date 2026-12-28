"""XAIOS-238: the typed-amount scanner classifies the data set as expected (gateway spec)."""

from __future__ import annotations

import time
from pathlib import Path

import yaml
from aios.gateway.actions._typed_amounts import (
    MAX_SCAN_CHARS,
    TOO_LONG,
    find_typed_amounts,
)

DATA = Path(__file__).resolve().parents[1] / "data" / "typed_amounts.yaml"


def test_typed_amounts_data_set_is_classified_as_expected() -> None:
    data = yaml.safe_load(DATA.read_text(encoding="utf-8"))
    assert data["block"] and data["allow"]
    missed = [t for t in data["block"] if not find_typed_amounts(t)]
    wrongly_blocked = {t: find_typed_amounts(t) for t in data["allow"] if find_typed_amounts(t)}
    assert not missed and not wrongly_blocked, (
        f"block entries not detected: {missed}; allow entries wrongly detected: {wrongly_blocked}"
    )
    # Worst-case shapes at the length cap are scanned fast; longer text counts as containing an amount.
    worst_cases = (
        "一" * MAX_SCAN_CHARS,
        "a-" * (MAX_SCAN_CHARS // 2 - 1) + "a萬",
        "S-" * 9999 + "S萬",
        "$" + " " * 19998 + "x",
        "¥" + " " * 19998 + "x",
    )
    for worst in worst_cases:
        start = time.perf_counter()
        find_typed_amounts(worst)
        assert time.perf_counter() - start < 1.0, f"slow scan of {worst[:6]!r}"
    assert find_typed_amounts("a" * (MAX_SCAN_CHARS + 1)) == [TOO_LONG]
