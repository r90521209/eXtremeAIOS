"""Acceptance-gap tests for aios.common.filelock (XAIOS-26): polling, clock, holder-info isolation."""

from __future__ import annotations

import json
import multiprocessing
import os
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from aios.common import clock, filelock
from aios.common.filelock import FileLock, LockTimeout

CTX = multiprocessing.get_context("spawn")


@pytest.fixture
def target(tmp_path: Path) -> Path:
    return tmp_path / "C-1.jsonl"


class _FakeTime:
    """Deterministic monotonic clock; sleep advances it and records the requested interval."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def test_poll_interval_starts_at_1ms_and_doubles_to_poll_max(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeTime()
    monkeypatch.setattr(filelock, "time", SimpleNamespace(monotonic=fake.monotonic, sleep=fake.sleep))
    with FileLock(target, timeout=0), pytest.raises(LockTimeout):
        FileLock(target, timeout=1.0, poll_max=0.05).acquire()
    s = fake.sleeps
    assert s[0] == pytest.approx(0.001)
    assert s[:7] == pytest.approx([0.001, 0.002, 0.004, 0.008, 0.016, 0.032, 0.05])
    # never exceeds poll_max, and total waited honours the deadline (last sleep is clipped)
    assert max(s) <= 0.05 + 1e-12
    assert sum(s) == pytest.approx(1.0)


def test_poll_max_smaller_than_first_interval_caps_after_first_sleep(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeTime()
    monkeypatch.setattr(filelock, "time", SimpleNamespace(monotonic=fake.monotonic, sleep=fake.sleep))
    with FileLock(target, timeout=0), pytest.raises(LockTimeout):
        FileLock(target, timeout=0.1, poll_max=0.004).acquire()
    assert fake.sleeps[:4] == pytest.approx([0.001, 0.002, 0.004, 0.004])


def test_timeout_zero_tries_once_without_sleeping(
    target: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeTime()
    monkeypatch.setattr(filelock, "time", SimpleNamespace(monotonic=fake.monotonic, sleep=fake.sleep))
    # free lock: succeeds on the single try
    lock = FileLock(target, timeout=0)
    lock.acquire()
    lock.release()
    # held lock: one try, no sleep
    with FileLock(target, timeout=0), pytest.raises(LockTimeout):
        FileLock(target, timeout=0).acquire()
    assert fake.sleeps == []


def test_acquired_at_comes_from_injected_clock(target: Path) -> None:
    at = datetime(2030, 1, 2, 3, 4, 5, tzinfo=UTC)
    with clock.use_clock(clock.FixedClock(at)), FileLock(target, timeout=0):
        raw = target.with_name("C-1.jsonl.lock").read_text(encoding="utf-8")
    info = json.loads(raw)
    assert info["pid"] == os.getpid()
    assert datetime.fromisoformat(info["acquired_at"]) == at
    assert info["acquired_at"].endswith("+00:00")


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"garbage",
        b'{"pid": 1, "acquired_at": "2000-01-01T00:00:00+00:00"}\n',  # live pid 1
        b'{"pid": 999999999, "acquired_at": "x"}\n',  # nonexistent pid
        b"\xff\xfe\x00" * 3000,  # large binary junk
    ],
)
def test_acquire_ignores_existing_holder_info(target: Path, content: bytes) -> None:
    target.with_name("C-1.jsonl.lock").write_bytes(content)
    with FileLock(target, timeout=0):
        info = filelock.read_holder(target)
        assert info is not None and info["pid"] == os.getpid()


def test_other_object_cannot_acquire_even_if_holder_info_names_dead_pid(target: Path) -> None:
    with FileLock(target, timeout=0):
        target.with_name("C-1.jsonl.lock").write_text(
            json.dumps({"pid": 999999999, "acquired_at": "x"}) + "\n", encoding="utf-8"
        )
        with pytest.raises(LockTimeout) as excinfo:
            FileLock(target, timeout=0).acquire()
    assert "999999999" in excinfo.value.message  # informational only


def test_failed_acquire_leaves_object_unheld_and_releases_fd(target: Path) -> None:
    with FileLock(target, timeout=0):
        loser = FileLock(target, timeout=0)
        with pytest.raises(LockTimeout):
            loser.acquire()
        assert not loser.held
        with pytest.raises(RuntimeError):
            loser.release()
    with loser:  # usable afterwards
        assert loser.held


def test_accepts_str_path_and_int_timeout(tmp_path: Path) -> None:
    p = str(tmp_path / "x.jsonl")
    with FileLock(p, timeout=1):
        assert (tmp_path / "x.jsonl.lock").exists()
    assert not (tmp_path / "x.jsonl").exists()
