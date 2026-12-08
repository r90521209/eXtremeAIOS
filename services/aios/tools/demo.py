"""Demo command-line tool: ``python -m aios.tools.demo reset`` (docs/specs/mock-erp.md section 7).

``reset`` rebuilds the mock ERP database from the seed data. The tenant comes only from the
run context (``AIOS_TENANT``); there is no ``--tenant`` option.

Exit codes: 0 success, 1 the reset failed (nothing changed), 2 usage error,
4 invalid run context or storage configuration. Errors are one line on stderr.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence

from aios.adapters.erp.mock.db import StorageConfigError, database_path
from aios.adapters.erp.mock.seed import SeedError, reset
from aios.common.context import ContextError

__all__ = ["main"]

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_ENVIRONMENT = 4


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aios.tools.demo", description="Demo tool.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("reset", help="clear the mock ERP and load the seed data")
    parser.parse_args(argv)  # exits 2 on a usage error

    try:
        counts = reset()
        target = database_path()
    except (ContextError, StorageConfigError) as exc:
        print(f"environment error: {exc}", file=sys.stderr)
        return EXIT_ENVIRONMENT
    except SeedError as exc:
        print(f"reset failed: {exc}", file=sys.stderr)
        return EXIT_FAILED
    summary = " ".join(f"{table}={count}" for table, count in counts.items())
    print(f"reset ok: {target} {summary}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
