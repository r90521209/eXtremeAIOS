"""XAIOS-78 CONTROL: simulated clock and scheduled events (docs/specs/mock-erp.md section 5).

The deliberate-break tests run the same check functions against a broken implementation and
require the check to fail, so a check that cannot fail is noticed.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from aios.adapters.erp.mock import db, sim_clock
from aios.common import clock, context
from aios.tools import demo
from test_clock import find_wall_clock_calls

TENANT = "demo-tw-mfg"
REPO = Path(__file__).resolve().parents[2]
SRC = {"type": "simulation", "entered_by": "test", "transaction_id": "t-1"}
T0 = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0  # reset already set the clock to clock_start (D38)
    with closing(db.connect_readwrite()) as con, con:
        con.execute("DELETE FROM clock")  # these tests choose their own start time
    sim_clock.initialize(T0)
    yield tmp_path
    context._reset_for_tests()


def _schedule(*entries: tuple[str, timedelta]) -> None:
    with closing(db.connect_readwrite()) as connection:
        for type_, after in entries:
            sim_clock.schedule_event(connection, due_at=T0 + after, type=type_, case_id="CASE-1", source=SRC)
        connection.commit()


def _events() -> list[tuple[str, str]]:
    with closing(db.connect_readonly()) as connection:
        return connection.execute("SELECT type, occurred_at FROM events ORDER BY seq").fetchall()


def _sim_time_row() -> str:
    with closing(db.connect_readonly()) as connection:
        return connection.execute("SELECT sim_time FROM clock").fetchone()[0]


# --- checks (shared by the real tests and the deliberate-break tests) -----------------------


def check_time_does_not_move() -> None:
    with clock.use_clock(sim_clock.ErpClock()):
        first = clock.now()
        assert first == T0
        time.sleep(1.2)
        assert clock.now() == T0


def check_due_events_in_order() -> None:
    _schedule(("E3", timedelta(hours=5)), ("E1", timedelta(hours=1)), ("E2", timedelta(hours=3)))
    sim_clock.advance(hours=4)
    assert _events() == [("E1", "2026-01-01T01:00:00.000000Z"), ("E2", "2026-01-01T03:00:00.000000Z")]


# --- acceptance ---------------------------------------------------------------------------


def test_time_does_not_advance_by_itself(erp: Path) -> None:
    check_time_does_not_move()


def test_only_advance_moves_time_and_it_is_persisted(erp: Path) -> None:
    with clock.use_clock(sim_clock.ErpClock()):
        sim_clock.advance(hours=2)
        assert clock.now() == datetime(2026, 1, 1, 2, tzinfo=UTC)
    assert _sim_time_row() == "2026-01-01T02:00:00.000000Z"
    code = "from aios.adapters.erp.mock import sim_clock; print(sim_clock.ErpClock().now().isoformat())"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, encoding="utf-8", check=True,
        env={
            **os.environ,
            "AIOS_TENANT": TENANT,
            "AIOS_DATA_DIR": str(erp),
            "PYTHONPATH": str(REPO / "services"),
        },
    )
    assert result.stdout.strip() == "2026-01-01T02:00:00+00:00"


@pytest.mark.parametrize("kwargs", [{"hours": 0}, {}, {"hours": -1}, {"days": 1, "hours": -24}])
def test_advance_rejects_zero_and_negative(erp: Path, kwargs: dict) -> None:
    with pytest.raises(sim_clock.ClockError):
        sim_clock.advance(**kwargs)
    assert _sim_time_row() == "2026-01-01T00:00:00.000000Z"


def test_due_events_are_written_in_order_once(erp: Path) -> None:
    check_due_events_in_order()
    with closing(db.connect_readonly()) as connection:
        assert connection.execute("SELECT type FROM scheduled_events WHERE fired = 0").fetchall() == [("E3",)]
    sim_clock.advance(hours=0.5)  # nothing new is due
    assert len(_events()) == 2
    sim_clock.advance(hours=1)  # now E3 (+5h) at 5.5h
    assert [e[0] for e in _events()] == ["E1", "E2", "E3"]
    sim_clock.advance(days=1)
    assert len(_events()) == 3


def test_ties_keep_scheduling_order(erp: Path) -> None:
    _schedule(("B", timedelta(hours=1)), ("A", timedelta(hours=1)), ("EARLY", timedelta(minutes=30)))
    sim_clock.advance(hours=1)
    assert [e[0] for e in _events()] == ["EARLY", "B", "A"]


def test_event_due_exactly_now_is_written(erp: Path) -> None:
    _schedule(("E", timedelta(hours=2)))
    sim_clock.advance(hours=2)
    assert _events() == [("E", "2026-01-01T02:00:00.000000Z")]


def test_failed_advance_leaves_everything_unchanged(erp: Path) -> None:
    _schedule(("E1", timedelta(hours=1)))
    with closing(db.connect_readwrite()) as connection:
        connection.execute("CREATE TRIGGER boom BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT, 'x'); END")
        connection.commit()
    with pytest.raises(Exception, match="x"):
        sim_clock.advance(hours=2)
    assert _sim_time_row() == "2026-01-01T00:00:00.000000Z"
    assert _events() == []


def test_schedule_event_rejects_naive_time(erp: Path) -> None:
    with closing(db.connect_readwrite()) as connection, pytest.raises(sim_clock.ClockError):
        sim_clock.schedule_event(connection, due_at=datetime.fromisoformat("2026-01-02T00:00:00"), type="E", source=SRC)


def test_initialize_only_once(erp: Path) -> None:
    with pytest.raises(sim_clock.ClockError):
        sim_clock.initialize(T0 - timedelta(days=1))
    assert _sim_time_row() == "2026-01-01T00:00:00.000000Z"


def test_aware_time_check_is_kept(erp: Path) -> None:
    class Naive:
        def now(self) -> datetime:
            return datetime(2026, 1, 1)

    with clock.use_clock(Naive()), pytest.raises(ValueError, match="naive"):
        clock.now()


@pytest.fixture
def real_mode(erp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = {**db.adapter_config(), "world_simulation": {"clock": "real"}}
    monkeypatch.setattr(db, "adapter_config", lambda: real)


def test_real_mode_uses_system_time_and_refuses_advance(real_mode: None) -> None:
    before = datetime.now(UTC)
    value = sim_clock.ErpClock().now()
    assert before <= value <= datetime.now(UTC)
    with pytest.raises(sim_clock.ClockError, match="real"):
        sim_clock.advance(hours=1)
    assert _sim_time_row() == "2026-01-01T00:00:00.000000Z"


def test_config_declares_a_known_clock_mode(erp: Path) -> None:
    config = yaml.safe_load(
        (REPO / "config/tenants" / TENANT / "adapters/erp.mock.yaml").read_text(encoding="utf-8")
    )
    assert config["world_simulation"]["clock"] == "simulated"


# --- no direct system-time reads under services/aios --------------------------------------


def wall_clock_offenders(root: Path, skip: Path | None = None) -> list[str]:
    found = []
    for path in sorted(root.rglob("*.py")):
        if skip is not None and path.resolve() == skip.resolve():
            continue
        for line, text in find_wall_clock_calls(path.read_text(encoding="utf-8"), str(path)):
            found.append(f"{path.relative_to(root)}:{line}: {text}")
    return found


def test_services_do_not_read_system_time_directly() -> None:
    root = REPO / "services" / "aios"
    assert wall_clock_offenders(root, skip=root / "common" / "clock.py") == []


# --- deliberate breaks (control-critical) -------------------------------------------------


def test_break_a_clock_adding_real_elapsed_time_is_caught(erp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    started = time.monotonic()
    original = sim_clock.ErpClock.now

    def drifting(self: sim_clock.ErpClock) -> datetime:
        return original(self) + timedelta(seconds=time.monotonic() - started)

    monkeypatch.setattr(sim_clock.ErpClock, "now", drifting)
    with pytest.raises(AssertionError):
        check_time_does_not_move()


def test_break_b_advance_writing_undue_events_is_caught(erp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    honest = sim_clock._due

    def everything(connection, until):
        return honest(connection, until + timedelta(days=3650))

    monkeypatch.setattr(sim_clock, "_due", everything)
    with pytest.raises(AssertionError):
        check_due_events_in_order()


def test_break_c_direct_system_time_read_is_caught(tmp_path: Path) -> None:
    root = tmp_path / "aios"
    root.mkdir()
    (root / "clean.py").write_text("x = 1\n", encoding="utf-8")
    assert wall_clock_offenders(root) == []
    (root / "dirty.py").write_text(
        textwrap.dedent("""\
            from datetime import datetime

            def stamp():
                return datetime.now()
            """),
        encoding="utf-8",
    )
    assert wall_clock_offenders(root) == ["dirty.py:4: datetime.now"]
