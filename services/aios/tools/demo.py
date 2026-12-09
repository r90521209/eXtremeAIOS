"""Demo command-line tool: ``python -m aios.tools.demo reset`` (docs/specs/mock-erp.md section 7).

``reset`` rebuilds the mock ERP database from the seed data and, with ``clock: simulated``, sets the
simulated clock to ``clock_start`` of the ERP adapter config (docs/specs/mock-erp.md section 5; without
``clock_start`` the reset is refused before anything is changed). The tenant comes only from the
run context (``AIOS_TENANT``); there is no ``--tenant`` option.

Exit codes: 0 success, 1 the reset failed (nothing changed), 2 usage error,
4 invalid run context or storage configuration. Errors are one line on stderr.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from datetime import UTC, datetime

from aios.adapters.erp.mock import db, sim_clock
from aios.adapters.erp.mock.db import StorageConfigError, database_path
from aios.adapters.erp.mock.seed import SeedError, reset
from aios.common.context import ContextError

__all__ = ["main"]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_ENVIRONMENT = 4


def _clock_start() -> datetime | None:
    """``clock_start`` of the adapter config as an aware UTC time; None when the clock is real."""
    if sim_clock.clock_mode() == "real":
        return None
    try:
        raw = db.adapter_config()["world_simulation"]["clock_start"]
    except (KeyError, TypeError) as exc:
        raise SeedError("world_simulation.clock_start is missing in the ERP adapter config") from exc
    try:
        start = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw))
    except ValueError as exc:
        raise SeedError(f"world_simulation.clock_start is not a time: {raw!r}") from exc
    return start.replace(tzinfo=UTC) if start.tzinfo is None else start.astimezone(UTC)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aios.tools.demo", description="Demo tool.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("reset", help="clear the mock ERP and load the seed data")
    parser.parse_args(argv)  # exits 2 on a usage error

    try:
        start = _clock_start()  # checked first: a missing clock_start must leave the database unchanged
        # Note: reset() commits before the clock is initialized, so the two are not atomic; if
        # initialize fails the database is rebuilt without a clock row and reset must be run again.
        counts = reset()
        if start is not None:
            sim_clock.initialize(start)
        target = database_path()
    except (ContextError, StorageConfigError) as exc:
        print(f"environment error: {exc}", file=sys.stderr)
        return EXIT_ENVIRONMENT
    except (SeedError, sim_clock.ClockError) as exc:
        print(f"reset failed: {exc}", file=sys.stderr)
        return EXIT_FAILED
    summary = " ".join(f"{table}={count}" for table, count in counts.items())
    print(f"reset ok: {target} {summary}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
