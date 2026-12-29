"""R2R demo command-line tool: ``python -m aios.tools.r2r_demo <command>`` (XAIOS-203, Epic XAIOS-202).

The human commands of the Record-to-Report demo live here; the O2C tool ``aios.tools.demo`` is unchanged apart from
``seed-period`` (``reset``, ``advance``, ``show`` and ``seed-period`` are shared: use ``python -m aios.tools.demo``).

Commands:

``open-close --period 2026-10 --entity E-TW01 [--requested-by NAME] [--transaction-id ID]``
    A human asks for the close of one period of one entity. The command opens the R2R case in the work tracker
    (process ``r2r``, initial facts ``close.period``, ``close.entities``, ``close.requested_by`` as required by
    ``config/processes/r2r/process.yaml``, and ``close.is_group``, which is true only when more than one entity is in
    scope: false here). The period must exist for the entity in the ERP. It prints the case id. A resend with the same
    ``--transaction-id`` finds the same case.

``--data-dir DIR`` names the data root and sets ``AIOS_DATA_DIR`` (given before or after the command); when
``AIOS_TENANT`` is unset it defaults to the demo tenant. Exit codes: 0 success, 1 the command failed,
2 usage error, 4 invalid run context or storage configuration. Errors are one line on stderr.
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

from aios.adapters.erp.mock import read_tools
from aios.adapters.erp.mock.db import StorageConfigError
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common.context import ContextError

__all__ = ["main"]

DEFAULT_TENANT = "demo-tw-mfg"
DEFAULT_REQUESTER = "demo-operator"
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_ENVIRONMENT = 4


def _fail(message: str) -> int:
    print(f"error: {' '.join(message.split())}", file=sys.stderr)
    return EXIT_FAILED


def _cmd_open_close(args: argparse.Namespace) -> int:
    known = read_tools.get_period(args.period, args.entity)
    if "error" in known:  # checked first: no tracker case is opened for a period the ERP does not have
        return _fail(str(known["error"]["message"]))
    transaction_id = args.transaction_id or f"demo-{uuid.uuid4().hex}"
    entities = [args.entity]
    facts = {
        "close": {
            "period": args.period,
            "entities": entities,
            "is_group": len(entities) > 1,
            "requested_by": args.requested_by,
        }
    }
    title = f"R2R close {args.period} {args.entity}"
    # The idempotency key makes a resend with the same transaction id find the same case.
    case = LocalTrackerAdapter().create(
        "case", {"process_id": "r2r", "title": title, "facts": facts}, f"r2r-close:{transaction_id}"
    ).item
    print(case["id"])
    return EXIT_OK


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m aios.tools.r2r_demo", description="R2R demo tool.")
    parser.add_argument("--data-dir", dest="root_data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    sub = parser.add_subparsers(dest="command", required=True)
    opened = sub.add_parser("open-close", help="a human asks for a period close; prints the new case id")
    opened.add_argument("--data-dir", dest="data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    opened.add_argument("--period", required=True, help="the period to close, e.g. 2026-10")
    opened.add_argument("--entity", required=True, help="the entity to close, e.g. E-TW01")
    opened.add_argument("--requested-by", default=DEFAULT_REQUESTER)
    opened.add_argument("--transaction-id")
    opened.set_defaults(run=_cmd_open_close)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)  # exits 2 on a usage error
    data_dir = getattr(args, "data_dir", None) or args.root_data_dir
    if data_dir:
        os.environ["AIOS_DATA_DIR"] = str(Path(data_dir).resolve())
        os.environ.setdefault("AIOS_TENANT", DEFAULT_TENANT)
    try:
        return int(args.run(args))
    except (ContextError, StorageConfigError) as exc:
        print(f"environment error: {exc}", file=sys.stderr)
        return EXIT_ENVIRONMENT


if __name__ == "__main__":
    sys.exit(main())
