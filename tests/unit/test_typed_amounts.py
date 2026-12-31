"""XAIOS-238: the typed-amount scanner classifies the data set as expected (gateway spec)."""

from __future__ import annotations

import re
import time
from pathlib import Path

import yaml
from aios.gateway.actions._typed_amounts import (
    MAX_SCAN_CHARS,
    TOO_LONG,
    find_typed_amounts,
)

DATA = Path(__file__).resolve().parents[1] / "data" / "typed_amounts.yaml"
_LAST_GROUP = re.compile(r"(\d)(\d{3})(?!\d)")
_DIGIT_PAIR = re.compile(r"(?<=\d)(?=\d)")


def _fullwidth(text: str) -> str:
    return "".join(
        "\u3000" if c == " " else chr(ord(c) + 0xFEE0) if "!" <= c <= "~" else c for c in text
    )


def _expand(data: dict) -> tuple[list[str], list[str], list[str]]:
    """Return (block strings, allow strings, amounts used for the concatenation family)."""
    fam = data["families"]
    amounts: list[str] = []
    for n in fam["numbers"]:
        for wrapper, kind in fam["wrappers"]:
            for v in fam["currencies"] if kind == "c" else fam["units"]:
                for i in fam["ids"] if "{id}" in wrapper else [""]:
                    amounts.append(wrapper.format(n=n, c=v, u=v, id=i))
    block = list(data["block"]) + amounts
    transforms = (
        str.upper,
        str.title,
        _fullwidth,
        lambda t: _DIGIT_PAIR.sub("\u200b", t),
        lambda t: _LAST_GROUP.sub("\\1\u00a0\\2", t),
        lambda t: _LAST_GROUP.sub("\\1\u2009\\2", t),
    )
    block += [f(t) for t in block for f in transforms]
    allow = list(data["allow"])
    allow += [f(t) for t in data["allow"] for f in (str.upper, _fullwidth, transforms[3])]
    bases = list(data["block"]) + [wr.format(n=n, c="", u=u, id="") for n in fam["numbers"]
                                   for wr, k in fam["wrappers"][1:2] for u in fam["units"]]
    pairs = [a + sep + b for a in data["allow"] for b in bases for sep in (" ", "")]
    return block, allow, pairs


def test_typed_amounts_data_set_is_classified_as_expected() -> None:
    data = yaml.safe_load(DATA.read_text(encoding="utf-8"))
    assert data["block"] and data["allow"]
    block, allow, pairs = _expand(data)
    missed = [t for t in block + pairs if not find_typed_amounts(t)]
    wrongly_blocked = {t: find_typed_amounts(t) for t in allow if find_typed_amounts(t)}
    print(f"expanded cases: block={len(block)} allow={len(allow)} concatenated={len(pairs)}")
    assert not missed and not wrongly_blocked, (
        f"block entries not detected: {missed!r}; allow entries wrongly detected: {wrongly_blocked!r}"
    )
    # D75: the recorded limitation stays true (base strings only).
    assert data["known_limitation"]
    detected = [t for t in data["known_limitation"] if find_typed_amounts(t)]
    assert not detected, f"now detected, move these rows to `block`: {detected!r}"
    # Worst-case shapes at the length cap are scanned fast; longer text counts as containing an amount.
    ulid = "PO-01JH8ZQ4K7M2N3P4Q5R6S7T8V9 "
    worst_cases = (
        "一" * MAX_SCAN_CHARS,
        "a-" * (MAX_SCAN_CHARS // 2 - 1) + "a萬",
        "S-" * 9999 + "S萬",
        "$" + " " * 19998 + "x",
        "¥" + " " * 19998 + "x",
        "1 " * 10000,
        "9" * MAX_SCAN_CHARS,
        "one " * 5000,
        "第三章" * 6000 + "5k"[:1],
        "依 IAS 1 表達 " * 1400 + "5k",
        ulid * 650 + "500萬",
        "\u200b" * (MAX_SCAN_CHARS - 2) + "5k",
        "1\u200b" * 10000,
        "5" + "\u0301" * 19998 + "k",
        "USD" + " " * 19990 + "5",
    )
    for worst in worst_cases:
        start = time.perf_counter()
        find_typed_amounts(worst)
        assert time.perf_counter() - start < 1.0, f"slow scan of {worst[:6]!r}"
    assert find_typed_amounts("a" * (MAX_SCAN_CHARS + 1)) == [TOO_LONG]
    assert find_typed_amounts("\u3300" * (MAX_SCAN_CHARS // 2)) == [TOO_LONG]  # grows when normalised
