"""aios.common.clock: injectable current time, and no other source of "now" in services/."""

import ast
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
from aios.common import clock

REPO_ROOT = Path(__file__).resolve().parents[2]
SERVICES_DIR = REPO_ROOT / "services" / "aios"
CLOCK_FILE = SERVICES_DIR / "common" / "clock.py"

T = datetime(2026, 12, 6, 9, 30, 0, 123000, tzinfo=UTC)


class CountingClock:
    """Implements only now(); counts calls to prove clock.now() does not cache."""

    def __init__(self, at):
        self.at = at
        self.calls = 0

    def now(self):
        self.calls += 1
        return self.at


class NaiveClock:
    def now(self):
        return datetime(2026, 1, 1, 0, 0, 0)


def test_default_is_system_clock_utc():
    before = datetime.now(UTC)
    value = clock.now()
    after = datetime.now(UTC)
    assert value.tzinfo is not None
    assert value.utcoffset() == timedelta(0)
    assert before <= value <= after


def test_system_clock_returns_aware_utc():
    value = clock.SystemClock().now()
    assert value.utcoffset() == timedelta(0)


def test_fixed_clock_and_advance_and_restore():
    original = clock._active
    fixed = clock.FixedClock(T)
    with clock.use_clock(fixed) as active:
        assert active is fixed
        assert clock.now() == T
        fixed.advance(timedelta(hours=2))
        assert clock.now() == T + timedelta(hours=2)
    assert clock._active is original
    assert clock.now() != T + timedelta(hours=2)


def test_restores_clock_after_exception():
    original = clock._active
    with pytest.raises(RuntimeError), clock.use_clock(clock.FixedClock(T)):
        raise RuntimeError("boom")
    assert clock._active is original


def test_nested_use_clock_restores_outer():
    t2 = T + timedelta(days=1)
    with clock.use_clock(clock.FixedClock(T)):
        with clock.use_clock(clock.FixedClock(t2)):
            assert clock.now() == t2
        assert clock.now() == T


def test_every_call_asks_the_injected_clock():
    counting = CountingClock(T)
    with clock.use_clock(counting):
        clock.now()
        clock.now()
        clock.now()
    assert counting.calls == 3


def test_any_class_with_now_can_be_injected():
    with clock.use_clock(CountingClock(T)):
        assert clock.now() == T


def test_naive_datetime_rejected():
    with clock.use_clock(NaiveClock()), pytest.raises(ValueError, match="naive"):
        clock.now()


def test_non_datetime_rejected():
    class Broken:
        def now(self):
            return "2026-01-01"

    with clock.use_clock(Broken()), pytest.raises(TypeError):
        clock.now()


def test_non_utc_aware_value_is_converted_to_utc():
    plus8 = timezone(timedelta(hours=8))
    local = datetime(2026, 12, 6, 17, 30, tzinfo=plus8)
    with clock.use_clock(clock.FixedClock(local)):
        value = clock.now()
    assert value == local
    assert value.utcoffset() == timedelta(0)
    assert value.hour == 9


# --- Only clock.py reads the system clock -------------------------------------------------

_DATETIME_NOW = {"now", "utcnow", "today"}
_TIME_FUNCS = {"time", "time_ns"}


def _dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
        return ".".join(reversed(parts))
    return None


def find_wall_clock_calls(source, filename="<src>"):
    """Return (line, text) for every forbidden way of reading the current time.

    Known limit: star imports (``from datetime import *`` / ``from time import *``) and names
    that are not bound directly by an import (``getattr``, re-exports through another module)
    are not caught. The scan is a guard against accidents, not against deliberate evasion.
    """
    tree = ast.parse(source, filename=filename)
    aliases = {}  # local name -> real dotted name, from "import X as Y" / "from X import Y as Z"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = f"{node.module}.{alias.name}"
    hits = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            owner = _dotted(node.value)
            if owner is None:
                continue
            head, _, rest = owner.partition(".")
            resolved = aliases.get(head, head) + ("." + rest if rest else "")
            last = resolved.split(".")[-1]
            reads_datetime = node.attr in _DATETIME_NOW and last in {"datetime", "date"}
            reads_time = node.attr in _TIME_FUNCS and resolved == "time"
            if reads_datetime or reads_time:
                hits.append((node.lineno, f"{owner}.{node.attr}"))
        elif isinstance(node, ast.ImportFrom) and node.module == "time":
            for alias in node.names:
                if alias.name in _TIME_FUNCS:
                    hits.append((node.lineno, f"from time import {alias.name}"))
    return hits


def test_scanner_detects_forbidden_calls():
    src = (
        "import time, datetime\n"
        "from datetime import date\n"
        "from time import time as t0\n"
        "a = datetime.datetime.now()\n"
        "b = datetime.datetime.utcnow()\n"
        "c = date.today()\n"
        "d = time.time()\n"
        "e = time.monotonic()\n"
        "f = time.perf_counter()\n"
    )
    found = sorted(text for _, text in find_wall_clock_calls(src))
    assert found == sorted(
        [
            "from time import time",
            "datetime.datetime.now",
            "datetime.datetime.utcnow",
            "date.today",
            "time.time",
        ]
    )


def test_scanner_resolves_import_aliases():
    for src in (
        "from datetime import datetime as dt\nx = dt.now()\n",
        "import time as t\nx = t.time()\n",
        "import datetime as d\nx = d.date.today()\n",
    ):
        assert find_wall_clock_calls(src), src
    assert not find_wall_clock_calls("import time as t\nx = t.sleep(0)\n")


def test_only_clock_module_reads_wall_clock():
    offenders = []
    for path in sorted(SERVICES_DIR.rglob("*.py")):
        if path.resolve() == CLOCK_FILE.resolve():
            continue
        source = path.read_text(encoding="utf-8")
        for line, text in find_wall_clock_calls(source, str(path)):
            offenders.append(f"{path.relative_to(REPO_ROOT)}:{line}: {text}")
    assert offenders == []
