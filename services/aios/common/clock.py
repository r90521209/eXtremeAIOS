"""Injectable current time (docs/specs/services-overview.md section 3, rule 8).

Every place in services/aios/ that needs "now" calls :func:`now`. Nothing else reads the
system clock, so a simulated clock (milestone M5) can be plugged in with :func:`use_clock`
without changing any service.

Public API:

- ``Clock``: Protocol with a single method ``now() -> datetime`` (timezone-aware).
- ``SystemClock``: the default clock, the system's current UTC time.
- ``FixedClock``: a clock frozen at a given instant; ``advance(delta)`` moves it.
- ``now()``: asks the active clock on every call (no caching) and returns an aware UTC
  datetime; raises ``ValueError`` if the clock returned a naive datetime.
- ``use_clock(clock)``: context manager that makes ``clock`` active for the block and
  restores the previous clock on exit.
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Protocol

__all__ = ["Clock", "FixedClock", "SystemClock", "now", "use_clock"]


class Clock(Protocol):
    """Anything with ``now() -> datetime`` (timezone-aware) can be injected."""

    def now(self) -> datetime: ...


class SystemClock:
    """The real clock: current time in UTC."""

    def now(self) -> datetime:
        return datetime.now(UTC)


class FixedClock:
    """A clock that stays at one instant until :meth:`advance` moves it."""

    def __init__(self, at: datetime) -> None:
        self._at = at

    def now(self) -> datetime:
        return self._at

    def advance(self, delta: timedelta) -> None:
        self._at = self._at + delta


_lock = threading.Lock()
_active: Clock = SystemClock()


def now() -> datetime:
    """Return the active clock's current time as an aware UTC datetime."""
    value = _active.now()
    if not isinstance(value, datetime):
        raise TypeError(f"clock returned {type(value).__name__}, expected datetime")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"clock returned a naive datetime {value!r}; a timezone is required")
    return value.astimezone(UTC)


@contextmanager
def use_clock(clock: Clock) -> Iterator[Clock]:
    """Make ``clock`` the active clock inside the ``with`` block (process-wide)."""
    global _active
    with _lock:
        previous = _active
        _active = clock
    try:
        yield clock
    finally:
        with _lock:
            _active = previous
