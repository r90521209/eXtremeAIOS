"""Cross-platform advisory file lock for the append-only files the services share.

The protected file (for example ``C-1.jsonl``) is never opened or created by locking. The
lock lives in a separate file next to it, ``<name>.lock``. Release keeps that file; its
existence does not mean "held".

OS primitive (a small, separated function pair per platform):

- Linux/macOS: ``fcntl.flock(LOCK_EX | LOCK_NB)`` on the whole lock file.
- Windows: ``msvcrt.locking(LK_NBLCK)`` on 1 byte at offset ``2**30`` of the lock file,
  beyond the holder info, so other processes can still read that info and the protected file.

The lock is released by the OS when the holder process dies, so a killed holder never blocks
the next acquire. The lock is not re-entrant and is not shared between ``FileLock`` objects,
not even in one process.

Public API:

- ``FileLock(path, *, timeout, poll_max=0.05)``: context manager plus ``acquire()`` /
  ``release()``. ``timeout`` is required, in seconds, finite and ``>= 0`` (``0`` = try once);
  otherwise ``ValueError``. Waiting polls with an interval that starts at 1 ms and doubles up
  to ``poll_max``. A second ``acquire()`` while holding, or ``release()`` while not holding,
  raises ``RuntimeError``. A missing parent directory raises ``FileNotFoundError``.
- ``LockTimeout``: ``ToolError`` with code ``TIMEOUT`` (retryable) raised on timeout.
- ``read_holder(path) -> dict | None``: debugging info ``{"pid", "acquired_at"}`` written by
  the holder; ``None`` if missing, blank or unparseable. Never used to decide anything.
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import Any, Self

from aios.common import clock
from aios.common.errors import ToolError

__all__ = ["FileLock", "LockTimeout", "lock_path_for", "read_holder"]

_FIRST_POLL = 0.001
_WINDOWS_LOCK_OFFSET = 2**30
_HOLDER_READ_LIMIT = 4096


class LockTimeout(ToolError):
    """The lock could not be acquired within the timeout (retryable)."""

    def __init__(self, message: str) -> None:
        super().__init__("TIMEOUT", message)


def lock_path_for(path: str | os.PathLike[str]) -> Path:
    """Return the lock file that protects ``path``."""
    p = Path(path)
    return p.with_name(p.name + ".lock")


# --- OS primitives: (try_lock, unlock) per platform -------------------------------------


def _try_lock_flock(fd: int) -> bool:
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock_flock(fd: int) -> None:
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


def _try_lock_msvcrt(fd: int) -> bool:
    import msvcrt

    os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
    except OSError:
        return False
    return True


def _unlock_msvcrt(fd: int) -> None:
    import msvcrt

    os.lseek(fd, _WINDOWS_LOCK_OFFSET, os.SEEK_SET)
    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)  # type: ignore[attr-defined]


def _backend(platform: str) -> tuple[Callable[[int], bool], Callable[[int], None]]:
    """Choose the (try_lock, unlock) pair; pure selection, imports nothing OS-specific."""
    if platform == "win32":
        return _try_lock_msvcrt, _unlock_msvcrt
    return _try_lock_flock, _unlock_flock


# --- public classes ----------------------------------------------------------------------


class FileLock:
    """Exclusive lock for ``path``; see the module docstring."""

    def __init__(
        self, path: str | os.PathLike[str], *, timeout: float, poll_max: float = 0.05
    ) -> None:
        if isinstance(timeout, bool) or not isinstance(timeout, int | float):
            raise ValueError(f"timeout must be a finite number >= 0, got {timeout!r}")  # noqa: TRY004
        if not math.isfinite(timeout) or timeout < 0:
            raise ValueError(f"timeout must be a finite number >= 0, got {timeout!r}")
        if isinstance(poll_max, bool) or not isinstance(poll_max, int | float):
            raise ValueError(f"poll_max must be a finite number > 0, got {poll_max!r}")  # noqa: TRY004
        if not math.isfinite(poll_max) or poll_max <= 0:
            raise ValueError(f"poll_max must be a finite number > 0, got {poll_max!r}")
        self.path = Path(path)
        self.lock_path = lock_path_for(self.path)
        self.timeout = float(timeout)
        self.poll_max = float(poll_max)
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        if self._fd is not None:
            raise RuntimeError(
                f"FileLock for {self.lock_path} is already held by this object (not re-entrant)"
            )
        try_lock, unlock = _backend(sys.platform)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
        fd = os.open(self.lock_path, flags, 0o666)  # missing parent: FileNotFoundError
        try:
            started = time.monotonic()
            deadline = started + self.timeout
            interval = _FIRST_POLL
            while not try_lock(fd):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise self._timeout_error(time.monotonic() - started)
                time.sleep(min(interval, remaining))
                interval = min(interval * 2, self.poll_max)
            try:
                self._write_holder(fd)
            except BaseException:
                unlock(fd)
                raise
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            raise RuntimeError(
                f"FileLock for {self.lock_path} is not held by this object"
            )
        fd, self._fd = self._fd, None
        _, unlock = _backend(sys.platform)
        try:
            unlock(fd)
        finally:
            os.close(fd)

    def __enter__(self) -> Self:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()

    def _timeout_error(self, waited: float) -> LockTimeout:
        holder = read_holder(self.path)
        pid = f" Holder pid: {holder['pid']}." if holder and "pid" in holder else ""
        return LockTimeout(
            f"could not lock {self.lock_path} within {self.timeout:g}s (waited {waited:.3f}s).{pid} "
            "Another process holds the lock; retry later."
        )

    @staticmethod
    def _write_holder(fd: int) -> None:
        info = {"pid": os.getpid(), "acquired_at": clock.now().isoformat()}
        data = (json.dumps(info) + "\n").encode("utf-8")
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, data)


def read_holder(path: str | os.PathLike[str]) -> dict[str, Any] | None:
    """Return the holder info of ``path``'s lock file, or ``None``; never raises."""
    try:
        with open(lock_path_for(path), "rb") as handle:
            raw = handle.read(_HOLDER_READ_LIMIT)
        text = raw.decode("utf-8").strip()
        if not text:
            return None
        value = json.loads(text.splitlines()[0])
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None
