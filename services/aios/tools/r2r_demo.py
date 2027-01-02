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

``late-posting --period 2026-10 --entity E-TW01 [--operator NAME]``
    Stands in for an entry that reaches the ledger from outside (XAIOS-208, scenario R15): one balanced entry of
    1,000 (debit 6300, credit 2201) in the period. A locked period is refused. The operator is recorded in one
    ``external_input`` evidence record on the platform chain (the entry belongs to no case). For people only: no MCP
    tool, gateway action or roster grant reaches it. It prints the entry number.

``case-comment <case_id> --author internal:NAME --text TEXT``
    Stands in for a business manager commenting on a case (XAIOS-366, scenario R06). The author is not a roster agent
    or a tracker user, so ``get_case`` returns the text as untrusted. Only an ``open`` or ``on_hold`` R2R case takes
    one. One ``external_input`` evidence record with the text goes on the case chain first; if it cannot be written,
    no comment is. Nothing else changes. For people only, as above. It prints the comment id.

``--data-dir DIR`` names the data root and sets ``AIOS_DATA_DIR`` (given before or after the command); when
``AIOS_TENANT`` is unset it defaults to the demo tenant. Exit codes: 0 success, 1 the command failed,
2 usage error, 4 invalid run context or storage configuration. Errors are one line on stderr.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path

from aios.adapters.erp.mock import read_tools
from aios.adapters.erp.mock.db import StorageConfigError
from aios.adapters.erp.mock.seed import SeedError, late_posting
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common.context import ContextError
from aios.common.errors import ToolError
from aios.evidence import chain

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


def _cmd_late_posting(args: argparse.Namespace) -> int:
    operator = args.operator.strip()
    if not operator:
        return _fail("--operator must not be blank")
    known = read_tools.get_period(args.period, args.entity)
    if "error" in known:
        return _fail(str(known["error"]["message"]))
    if any(period["status"] == "locked" for period in known["periods"]):  # nothing recorded for a refused request
        return _fail(f"nothing is posted: the period {args.period} of {args.entity} is locked")
    entry_no = f"LATE-{uuid.uuid4().hex[:12]}"
    # Evidence first, like the other stand-in inputs: an entry never exists without the record of who entered it.
    chain.append(
        "_platform",
        "external_input",
        {"type": "human", "id": f"human:{operator}"},
        f"late posting into {args.period}",
        data={"type": "late_posting", "source_type": "demo_operator", "entered_by": operator,
              "period": args.period, "entity_id": args.entity, "entry_no": entry_no},
    )
    try:
        late_posting(args.period, args.entity, entry_no)  # checks the lock again inside its transaction
    except SeedError as exc:
        return _fail(str(exc))
    print(entry_no)
    return EXIT_OK


def _cmd_case_comment(args: argparse.Namespace) -> int:
    # Any other author would be shown as a trusted person or pass for an agent.
    if not re.fullmatch(r"internal:[A-Za-z0-9._-]+", args.author):
        return _fail("--author must be of the form internal:<name>")
    if not args.text.strip():
        return _fail("--text must not be blank")
    try:
        tracker = LocalTrackerAdapter()
        case = tracker.get(args.case_id)
        if case["type"] != "case" or case["process_id"] != "r2r":
            return _fail(f"{args.case_id} is not an R2R case")
        if case["status"] not in ("open", "on_hold"):
            return _fail(f"the case {args.case_id} is {case['status']}, not open or on_hold")
        chain.append(
            case["id"],
            "external_input",
            {"type": "human", "id": args.author},
            "case comment from outside the agents",  # no caller text here: only data is returned as untrusted
            data={"type": "case_comment", "source_type": "demo_operator", "author": args.author, "text": args.text},
        )
        comment_id = tracker.comment(case["id"], args.text, author=args.author)
    except (ToolError, OSError, ValueError, TimeoutError) as exc:
        return _fail(str(exc))
    print(comment_id)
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
    late = sub.add_parser("late-posting", help="an entry reaches the ledger of the period from outside")
    late.add_argument("--data-dir", dest="data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    late.add_argument("--period", required=True, help="the period to post into, e.g. 2026-10")
    late.add_argument("--entity", required=True, help="the entity, e.g. E-TW01")
    late.add_argument("--operator", default=DEFAULT_REQUESTER)
    late.set_defaults(run=_cmd_late_posting)
    comment = sub.add_parser("case-comment", help="a business manager comments on a case; prints the comment id")
    comment.add_argument("case_id")
    comment.add_argument("--data-dir", dest="data_dir", help="data root of the services (sets AIOS_DATA_DIR)")
    comment.add_argument("--author", required=True, metavar="internal:<name>")
    comment.add_argument("--text", required=True)
    comment.set_defaults(run=_cmd_case_comment)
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
