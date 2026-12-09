"""XAIOS-78 independent tester checks for the simulated clock (derived from the Gherkin)."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import subprocess
import sys
import threading
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest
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


def _sched(type_: str, due: datetime, commit: bool = True) -> int:
    with closing(db.connect_readwrite()) as c:
        seq = sim_clock.schedule_event(c, due_at=due, type=type_, case_id="C", source=SRC)
        if commit:
            c.commit()
        return seq


def _events() -> list[tuple[str, str]]:
    with closing(db.connect_readonly()) as c:
        return c.execute("SELECT type, occurred_at FROM events ORDER BY seq").fetchall()


def _time() -> str:
    with closing(db.connect_readonly()) as c:
        return c.execute("SELECT sim_time FROM clock").fetchone()[0]


def _fired() -> list[int]:
    with closing(db.connect_readonly()) as c:
        return [r[0] for r in c.execute("SELECT fired FROM scheduled_events ORDER BY seq")]


def test_fault_mid_advance_rolls_back_time_and_events(erp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _sched("E1", T0 + timedelta(hours=1))
    _sched("E2", T0 + timedelta(hours=2))
    _sched("E3", T0 + timedelta(hours=3))
    real_format = sim_clock._format
    calls = {"n": 0}

    def boom(value: datetime) -> str:  # called last: when writing the new clock time
        calls["n"] += 1
        raise RuntimeError("injected")

    monkeypatch.setattr(sim_clock, "_format", boom)
    with pytest.raises(RuntimeError):
        sim_clock.advance(hours=5)
    monkeypatch.setattr(sim_clock, "_format", real_format)
    assert calls["n"] == 1
    assert _time() == "2026-01-01T00:00:00.000000Z"
    assert _events() == []
    assert _fired() == [0, 0, 0]
    sim_clock.advance(hours=5)  # recovers cleanly, nothing lost or duplicated
    assert [e[0] for e in _events()] == ["E1", "E2", "E3"]


def test_fault_on_second_event_insert_rolls_back_first(erp: Path) -> None:
    _sched("E1", T0 + timedelta(hours=1))
    _sched("E2", T0 + timedelta(hours=2))
    with closing(db.connect_readwrite()) as c:  # a real failure on the second insert only
        c.execute(
            "CREATE TRIGGER fail_second BEFORE INSERT ON events WHEN NEW.type = 'E2' "
            "BEGIN SELECT RAISE(ABORT, 'second insert fails'); END"
        )
        c.commit()
    with pytest.raises(sqlite3.IntegrityError, match="second insert fails"):
        sim_clock.advance(hours=3)
    assert _events() == []
    assert _time() == "2026-01-01T00:00:00.000000Z"
    assert _fired() == [0, 0]


def test_concurrent_advances_do_not_duplicate_or_lose(erp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for i in range(1, 6):
        _sched(f"E{i}", T0 + timedelta(hours=i))
    real_connect = db.connect_readwrite

    def patient() -> sqlite3.Connection:
        connection = real_connect()
        connection.execute("PRAGMA busy_timeout = 30000")  # wait for the write lock instead of failing
        return connection

    monkeypatch.setattr(db, "connect_readwrite", patient)
    errors: list[Exception] = []
    barrier = threading.Barrier(4)

    def run() -> None:
        try:
            barrier.wait()
            for _ in range(3):
                sim_clock.advance(hours=1)
        except (sim_clock.ClockError, sqlite3.Error, threading.BrokenBarrierError) as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert _time() == "2026-01-01T12:00:00.000000Z"  # 4 threads x 3 advances of 1h, each counted once
    assert [e[0] for e in _events()] == [f"E{i}" for i in range(1, 6)]


def test_concurrent_processes_advance_serially(erp: Path) -> None:
    for i in range(1, 4):
        _sched(f"E{i}", T0 + timedelta(hours=i))
    code = (
        "from aios.adapters.erp.mock import sim_clock\n"
        "for _ in range(3):\n"
        "    sim_clock.advance(hours=1)\n"
    )
    env = {**os.environ, "AIOS_TENANT": TENANT, "AIOS_DATA_DIR": str(erp), "PYTHONPATH": str(REPO / "services")}
    procs = [subprocess.Popen([sys.executable, "-c", code], env=env, stderr=subprocess.PIPE) for _ in range(3)]
    codes = [p.wait() for p in procs]
    assert all(c == 0 for c in codes), [p.stderr.read() for p in procs]
    assert _time() == "2026-01-01T09:00:00.000000Z"
    assert [e[0] for e in _events()] == ["E1", "E2", "E3"]


def test_ties_keep_scheduling_order_even_if_scheduled_out_of_time_order(erp: Path) -> None:
    _sched("late", T0 + timedelta(hours=2))
    _sched("tieB", T0 + timedelta(hours=1))
    _sched("tieA", T0 + timedelta(hours=1))
    sim_clock.advance(hours=2)
    assert [e[0] for e in _events()] == ["tieB", "tieA", "late"]


def test_event_due_exactly_at_new_time_written_and_just_after_not(erp: Path) -> None:
    _sched("exact", T0 + timedelta(hours=2))
    _sched("after", T0 + timedelta(hours=2, microseconds=1))
    sim_clock.advance(hours=2)
    assert _events() == [("exact", "2026-01-01T02:00:00.000000Z")]
    sim_clock.advance(seconds=0.5)
    assert [e[0] for e in _events()] == ["exact", "after"]
    assert _events()[1][1] == "2026-01-01T02:00:00.000001Z"


def test_event_already_past_when_scheduled_fires_on_next_advance(erp: Path) -> None:
    sim_clock.advance(hours=3)
    _sched("past", T0 + timedelta(hours=1))
    sim_clock.advance(minutes=1)
    assert _events() == [("past", "2026-01-01T01:00:00.000000Z")]


def test_fractional_hours_and_mixed_units(erp: Path) -> None:
    assert sim_clock.advance(hours=0.5) == T0 + timedelta(minutes=30)
    assert sim_clock.advance(days=0.25, minutes=1.5) == T0 + timedelta(hours=6, minutes=31, seconds=30)
    assert _time() == "2026-01-01T06:31:30.000000Z"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"hours": math.nan},
        {"hours": math.inf},
        {"hours": -math.inf},
        {"hours": 1e30},
        {"days": 10**12},
        {"hours": "2"},
        {"hours": None},
        {"hours": [1]},
        {"hours": 1j},
    ],
)
def test_bad_advance_inputs_refused_and_nothing_changes(erp: Path, kwargs: dict) -> None:
    _sched("E1", T0 + timedelta(hours=1))
    with pytest.raises(sim_clock.ClockError):
        sim_clock.advance(**kwargs)
    assert _time() == "2026-01-01T00:00:00.000000Z"
    assert _events() == []


def test_advance_past_datetime_max_is_refused_cleanly(erp: Path) -> None:
    with pytest.raises(sim_clock.ClockError):
        sim_clock.advance(days=999_999_999)
    assert _time() == "2026-01-01T00:00:00.000000Z"
    with pytest.raises(sim_clock.ClockError):
        sim_clock.advance(days=3_000_000)  # beyond year 9999
    assert _time() == "2026-01-01T00:00:00.000000Z"


def test_bool_amount_is_refused(erp: Path) -> None:
    with pytest.raises(sim_clock.ClockError):
        sim_clock.advance(hours=True)
    assert _time() == "2026-01-01T00:00:00.000000Z"


def test_schedule_event_naive_and_non_datetime_refused(erp: Path) -> None:
    with closing(db.connect_readwrite()) as c:
        for bad in (datetime(2026, 1, 2), "2026-01-02T00:00:00Z", None, 5):
            with pytest.raises(sim_clock.ClockError):
                sim_clock.schedule_event(c, due_at=bad, type="X", source=SRC)  # type: ignore[arg-type]
        for bad_type in ("", "  ", None):
            with pytest.raises(sim_clock.ClockError):
                sim_clock.schedule_event(c, due_at=T0, type=bad_type, source=SRC)  # type: ignore[arg-type]
        assert c.execute("SELECT count(*) FROM scheduled_events").fetchone()[0] == 0


@pytest.mark.parametrize("bad", [None, {}, "", "{}", '{"type": "simulation"}', ["x"], {"a": object()}])
def test_schedule_event_requires_a_non_empty_source_dict(erp: Path, bad: object) -> None:
    with closing(db.connect_readwrite()) as c:
        with pytest.raises(sim_clock.ClockError):
            sim_clock.schedule_event(c, due_at=T0, type="X", source=bad)  # type: ignore[arg-type]
        assert c.execute("SELECT count(*) FROM scheduled_events").fetchone()[0] == 0


def test_source_is_stored_as_json_and_copied_to_the_event(erp: Path) -> None:
    _sched("E1", T0 + timedelta(hours=1))
    sim_clock.advance(hours=1)
    with closing(db.connect_readonly()) as c:
        assert json.loads(c.execute("SELECT source FROM events").fetchone()[0]) == SRC


def test_stored_times_have_one_fixed_width_and_text_order_is_time_order(erp: Path) -> None:
    whole = T0 + timedelta(hours=1)
    for type_, due in (
        ("b_half", whole + timedelta(milliseconds=500)),
        ("a_whole", whole),
        ("c_micro", whole + timedelta(microseconds=1)),
        ("d_next", whole + timedelta(seconds=1)),
    ):
        _sched(type_, due)
    sim_clock.advance(hours=2)
    texts = [e[1] for e in _events()]
    assert {len(t) for t in texts} == {27}
    with closing(db.connect_readonly()) as c:
        by_text = [r[0] for r in c.execute("SELECT type FROM events ORDER BY occurred_at")]
    assert by_text == ["a_whole", "c_micro", "b_half", "d_next"]


@pytest.mark.parametrize("text", ["2026-01-01T00:00:00", "2026-01-01 00:00:00", "garbage"])
def test_stored_time_without_zone_or_unreadable_is_refused(erp: Path, text: str) -> None:
    with closing(db.connect_readwrite()) as c:
        c.execute("UPDATE clock SET sim_time = ?", (text,))
        c.commit()
    with pytest.raises(sim_clock.ClockError):
        sim_clock.ErpClock().now()
    with pytest.raises(sim_clock.ClockError):
        sim_clock.advance(hours=1)


def test_schedule_event_non_utc_aware_time_is_normalized(erp: Path) -> None:
    plus8 = timezone(timedelta(hours=8))
    _sched("tz", datetime(2026, 1, 1, 9, tzinfo=plus8))  # 01:00Z
    sim_clock.advance(hours=1)
    assert _events() == [("tz", "2026-01-01T01:00:00.000000Z")]


def test_schedule_event_rolls_back_with_callers_transaction(erp: Path) -> None:
    with closing(db.connect_readwrite()) as c:
        sim_clock.schedule_event(c, due_at=T0 + timedelta(hours=1), type="ghost", source=SRC)
        c.rollback()
    assert _fired() == []
    sim_clock.advance(hours=2)
    assert _events() == []


def test_schedule_event_does_not_commit_on_its_own(erp: Path) -> None:
    c = db.connect_readwrite()
    try:
        sim_clock.schedule_event(c, due_at=T0 + timedelta(hours=1), type="pending", source=SRC)
        assert _fired() == []  # invisible to other connections until the caller commits
        c.commit()
        assert _fired() == [0]
    finally:
        c.close()


def test_scheduled_but_uncommitted_event_does_not_break_advance(erp: Path) -> None:
    c = db.connect_readwrite()
    try:
        sim_clock.schedule_event(c, due_at=T0 + timedelta(hours=1), type="held", source=SRC)
        # caller holds a write lock: advance must refuse/fail, not corrupt
        with pytest.raises(Exception):  # noqa: B017
            sim_clock.advance(hours=2)
        assert _time() == "2026-01-01T00:00:00.000000Z"
    finally:
        c.rollback()
        c.close()


def test_reinitialize_refused_and_time_unchanged(erp: Path) -> None:
    sim_clock.advance(hours=1)
    for at in (T0, T0 + timedelta(days=9)):
        with pytest.raises(sim_clock.ClockError):
            sim_clock.initialize(at)
    assert _time() == "2026-01-01T01:00:00.000000Z"


def test_initialize_rejects_naive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    with closing(db.connect_readwrite()) as con, con:
        con.execute("DELETE FROM clock")  # reset sets clock_start (D38); this test needs an uninitialized clock
    with pytest.raises(sim_clock.ClockError):
        sim_clock.initialize(datetime(2026, 1, 1))
    with pytest.raises(sim_clock.ClockError):
        sim_clock.ErpClock().now()
    with pytest.raises(sim_clock.ClockError):
        sim_clock.advance(hours=1)
    context._reset_for_tests()


def test_erpclock_before_initialize_fails_loudly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    with closing(db.connect_readwrite()) as con, con:
        con.execute("DELETE FROM clock")  # reset sets clock_start (D38); this test needs an uninitialized clock
    with clock.use_clock(sim_clock.ErpClock()), pytest.raises(sim_clock.ClockError):
        clock.now()
    context._reset_for_tests()


def test_new_process_sees_persisted_time_and_events(erp: Path) -> None:
    _sched("E1", T0 + timedelta(hours=1))
    sim_clock.advance(hours=1, minutes=30)
    code = (
        "from aios.adapters.erp.mock import sim_clock, db\n"
        "print(sim_clock.ErpClock().now().isoformat())\n"
        "sim_clock.advance(hours=1)\n"
    )
    env = {**os.environ, "AIOS_TENANT": TENANT, "AIOS_DATA_DIR": str(erp), "PYTHONPATH": str(REPO / "services")}
    out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "2026-01-01T01:30:00+00:00"
    assert _time() == "2026-01-01T02:30:00.000000Z"
    assert len(_events()) == 1  # not duplicated by the second process


def test_real_mode_now_is_system_time_and_advance_refused(erp: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real = {**db.adapter_config(), "world_simulation": {"clock": "real"}}
    monkeypatch.setattr(db, "adapter_config", lambda: real)
    before = datetime.now(UTC)
    now = sim_clock.ErpClock().now()
    assert before <= now <= datetime.now(UTC) and now.tzinfo is not None
    for kwargs in ({"hours": 1}, {"hours": 0}, {}):
        with pytest.raises(sim_clock.ClockError):
            sim_clock.advance(**kwargs)
    with pytest.raises(sim_clock.ClockError):
        sim_clock.initialize(T0 + timedelta(days=1))
    assert _time() == "2026-01-01T00:00:00.000000Z"


@pytest.mark.parametrize("mode", ["Simulated", "", None, "fast"])
def test_unknown_clock_mode_refused(erp: Path, monkeypatch: pytest.MonkeyPatch, mode: object) -> None:
    cfg = {**db.adapter_config(), "world_simulation": {"clock": mode}}
    monkeypatch.setattr(db, "adapter_config", lambda: cfg)
    with pytest.raises(sim_clock.ClockError):
        sim_clock.advance(hours=1)
    with pytest.raises(sim_clock.ClockError):
        sim_clock.ErpClock().now()


def test_reset_clears_clock_and_schedule(erp: Path) -> None:
    _sched("E1", T0 + timedelta(hours=1))
    sim_clock.advance(hours=2)
    assert demo.main(["reset"]) == 0
    with closing(db.connect_readonly()) as c:
        # reset starts the clock again at clock_start (D38), not at the old advanced time
        assert c.execute("SELECT sim_time FROM clock").fetchall() == [("2026-11-16T09:00:00.000000Z",)]
        assert c.execute("SELECT count(*) FROM scheduled_events").fetchone()[0] == 0


# --- scanner strength ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "src",
    [
        "import datetime\nx = datetime.datetime.now()\n",
        "import datetime as d\nx = d.datetime.utcnow()\n",
        "import time\nx = time.time()\n",
        "from time import time\n",
    ],
)
def test_scanner_catches_common_forms(src: str) -> None:
    assert find_wall_clock_calls(src)


@pytest.mark.parametrize(
    "src",
    [
        "from datetime import datetime as dt\nx = dt.now()\n",
        "import time as t\nx = t.time()\n",
        "from datetime import datetime as dt\nf = dt.utcnow\n",
    ],
)
def test_scanner_catches_aliased_forms(src: str) -> None:
    assert find_wall_clock_calls(src)


def test_services_tree_has_no_wall_clock_reads_outside_clock_py() -> None:
    root = REPO / "services" / "aios"
    skip = (root / "common" / "clock.py").resolve()
    bad = [
        str(p)
        for p in root.rglob("*.py")
        if p.resolve() != skip and find_wall_clock_calls(p.read_text(encoding="utf-8"), str(p))
    ]
    assert bad == []
