"""Unit tests for aios.common.filelock (XAIOS-26)."""

from __future__ import annotations

import json
import math
import multiprocessing
import os
import time
from datetime import datetime
from pathlib import Path

import pytest
from aios.common import filelock
from aios.common.errors import ToolError
from aios.common.filelock import FileLock, LockTimeout, read_holder

CTX = multiprocessing.get_context("spawn")


# --- child process workers (module level so that spawn can import them) -------------------


def _hold_forever(path: str, ready, exit_after: float | None = None) -> None:
    with FileLock(path, timeout=5):
        ready.set()
        time.sleep(exit_after if exit_after is not None else 10_000)


def _increment(path: str, counter: str, n: int) -> None:
    for _ in range(n):
        with FileLock(path, timeout=60):
            with open(counter, encoding="utf-8", newline="") as f:
                value = int(f.read())
            with open(counter, "w", encoding="utf-8", newline="") as f:
                f.write(str(value + 1))


def _start_holder(path: Path, exit_after: float | None = None):
    ready = CTX.Event()
    proc = CTX.Process(target=_hold_forever, args=(str(path), ready, exit_after))
    proc.start()
    assert ready.wait(60), "child did not acquire the lock"
    return proc


@pytest.fixture
def target(tmp_path: Path) -> Path:
    return tmp_path / "C-1.jsonl"


# --- interface / validation ---------------------------------------------------------------


@pytest.mark.parametrize(
    "bad", [-1, -0.001, math.nan, math.inf, -math.inf, None, "1", True]
)
def test_invalid_timeout_rejected(target: Path, bad: object) -> None:
    with pytest.raises(ValueError):
        FileLock(target, timeout=bad)  # type: ignore[arg-type]


def test_timeout_is_required(target: Path) -> None:
    with pytest.raises(TypeError):
        FileLock(target)  # type: ignore[call-arg]


@pytest.mark.parametrize("bad", [0, -1, math.nan, math.inf, None])
def test_invalid_poll_max_rejected(target: Path, bad: object) -> None:
    with pytest.raises(ValueError):
        FileLock(target, timeout=1, poll_max=bad)  # type: ignore[arg-type]


def test_context_manager_acquires_and_releases(target: Path) -> None:
    lock = FileLock(target, timeout=0)
    with lock as entered:
        assert entered is lock
        assert lock.held
    assert not lock.held
    with FileLock(target, timeout=0):  # can be taken again
        pass


def test_exception_in_block_releases_and_propagates(target: Path) -> None:
    lock = FileLock(target, timeout=0)
    with pytest.raises(KeyError), lock:
        raise KeyError("boom")
    assert not lock.held
    with FileLock(target, timeout=0):
        pass


def test_acquire_release_methods(target: Path) -> None:
    lock = FileLock(target, timeout=0)
    lock.acquire()
    assert lock.held
    lock.release()
    assert not lock.held


# --- files ----------------------------------------------------------------------------------


def test_lock_file_is_separate_and_kept_after_release(target: Path) -> None:
    lock_file = target.with_name("C-1.jsonl.lock")
    with FileLock(target, timeout=0):
        assert lock_file.exists()
        assert not target.exists()
    assert lock_file.exists()
    assert not target.exists()


def test_protected_file_untouched(target: Path) -> None:
    target.write_bytes(b"abc\n")
    before = target.stat().st_mtime_ns
    with FileLock(target, timeout=0):
        assert target.read_bytes() == b"abc\n"
    assert target.read_bytes() == b"abc\n"
    assert target.stat().st_mtime_ns == before


def test_missing_parent_raises_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        FileLock(tmp_path / "nope" / "x.jsonl", timeout=0).acquire()
    assert not (tmp_path / "nope").exists()


def test_protected_file_readable_by_other_process_while_held(target: Path) -> None:
    target.write_text("hello\n", encoding="utf-8")
    proc = _start_holder(target)
    try:
        assert target.read_text(encoding="utf-8") == "hello\n"
    finally:
        proc.kill()
        proc.join(30)


# --- holder info ----------------------------------------------------------------------------


def test_holder_info_written(target: Path) -> None:
    with FileLock(target, timeout=0):
        info = read_holder(target)
        raw = target.with_name("C-1.jsonl.lock").read_bytes().decode("utf-8")
    assert info is not None
    assert info["pid"] == os.getpid()
    parsed = datetime.fromisoformat(info["acquired_at"])
    assert parsed.utcoffset() is not None and parsed.utcoffset().total_seconds() == 0
    assert raw.count("\n") == 1 and json.loads(raw) == info


def test_holder_info_overwritten_each_time(target: Path) -> None:
    lock_file = target.with_name("C-1.jsonl.lock")
    lock_file.write_text("x" * 500, encoding="utf-8")
    with FileLock(target, timeout=0):
        assert read_holder(target) is not None
        assert len(lock_file.read_bytes()) < 200


def test_read_holder_never_raises(target: Path) -> None:
    lock_file = target.with_name("C-1.jsonl.lock")
    assert read_holder(target) is None  # missing
    lock_file.write_text("  \n", encoding="utf-8")
    assert read_holder(target) is None  # blank
    lock_file.write_text("{not json", encoding="utf-8")
    assert read_holder(target) is None  # unparseable
    lock_file.write_bytes(b"\xff\xfe\x00")
    assert read_holder(target) is None  # not UTF-8
    lock_file.write_text("[1, 2]", encoding="utf-8")
    assert read_holder(target) is None  # not an object


def test_other_process_sees_holder_pid(target: Path) -> None:
    proc = _start_holder(target)
    try:
        info = read_holder(target)
        assert info is not None and info["pid"] == proc.pid
    finally:
        proc.kill()
        proc.join(30)


# --- timeout ----------------------------------------------------------------------------------


def test_timeout_when_other_process_holds(target: Path) -> None:
    proc = _start_holder(target)
    try:
        started = time.monotonic()
        with pytest.raises(LockTimeout) as excinfo:
            FileLock(target, timeout=0.5).acquire()
        elapsed = time.monotonic() - started
        assert 0.5 <= elapsed <= 2.5
        err = excinfo.value
        assert isinstance(err, ToolError)
        assert err.code == "TIMEOUT"
        assert err.to_envelope()["error"]["retryable"] is True
        assert str(target.with_name("C-1.jsonl.lock")) in err.message
        assert "0.5" in err.message
        assert str(proc.pid) in err.message
        assert "retry later" in err.message
    finally:
        proc.kill()
        proc.join(30)


def test_timeout_zero_raises_immediately(target: Path) -> None:
    with FileLock(target, timeout=0):
        started = time.monotonic()
        with pytest.raises(LockTimeout):
            FileLock(target, timeout=0).acquire()
        assert time.monotonic() - started < 0.5


def test_timeout_message_without_readable_holder(target: Path) -> None:
    with FileLock(target, timeout=0):
        target.with_name("C-1.jsonl.lock").write_text("garbage", encoding="utf-8")
        with pytest.raises(LockTimeout) as excinfo:
            FileLock(target, timeout=0).acquire()
    assert "pid" not in excinfo.value.message.lower()
    assert "retry later" in excinfo.value.message


def test_waiter_gets_lock_when_holder_exits(target: Path) -> None:
    proc = _start_holder(target, exit_after=0.5)
    try:
        with FileLock(target, timeout=30):
            pass
    finally:
        proc.join(30)


# --- killed holder ------------------------------------------------------------------------------


def test_killed_holder_does_not_block(target: Path) -> None:
    proc = _start_holder(target)
    dead_pid = proc.pid
    proc.kill()
    proc.join(30)
    assert (
        read_holder(target) is not None and read_holder(target)["pid"] == dead_pid
    )  # stale info remains
    with FileLock(target, timeout=5):
        info = read_holder(target)
        assert info is not None and info["pid"] == os.getpid()


# --- not re-entrant -----------------------------------------------------------------------------


def test_reacquire_same_object_raises_runtime_error(target: Path) -> None:
    lock = FileLock(target, timeout=30)
    with lock:
        started = time.monotonic()
        with pytest.raises(RuntimeError):
            lock.acquire()
        assert time.monotonic() - started < 0.5
        assert lock.held  # still held after the failed call
    assert not lock.held


def test_second_object_same_process_times_out(target: Path) -> None:
    with FileLock(target, timeout=0), pytest.raises(LockTimeout):
        FileLock(target, timeout=0.2).acquire()


def test_release_without_holding_raises(target: Path) -> None:
    lock = FileLock(target, timeout=0)
    with pytest.raises(RuntimeError):
        lock.release()
    lock.acquire()
    lock.release()
    with pytest.raises(RuntimeError):
        lock.release()


# --- concurrency --------------------------------------------------------------------------------


def test_two_processes_increment_counter_without_lost_updates(tmp_path: Path) -> None:
    counter = tmp_path / "counter.txt"
    counter.write_text("0", encoding="utf-8", newline="")
    target = tmp_path / "C-1.jsonl"
    procs = [
        CTX.Process(target=_increment, args=(str(target), str(counter), 1000))
        for _ in range(2)
    ]
    for p in procs:
        p.start()
    deadline = time.monotonic() + 120
    try:
        for p in procs:
            p.join(max(0.0, deadline - time.monotonic()))
        assert all(not p.is_alive() for p in procs), "counter workers exceeded 120 s"
    finally:
        for p in procs:
            if p.is_alive():
                p.kill()
                p.join(30)
    assert [p.exitcode for p in procs] == [0, 0]
    assert int(counter.read_text(encoding="utf-8")) == 2000


# --- platform selection -------------------------------------------------------------------------


def test_backend_selection_by_platform() -> None:
    assert filelock._backend("win32") == (
        filelock._try_lock_msvcrt,
        filelock._unlock_msvcrt,
    )
    for name in ("linux", "darwin"):
        assert filelock._backend(name) == (
            filelock._try_lock_flock,
            filelock._unlock_flock,
        )
