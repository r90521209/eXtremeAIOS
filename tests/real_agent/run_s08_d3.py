"""D3-4 runner (XAIOS-176): S08 handled by the real agent, started and re-evaluated by the dispatcher.

Usage (from the repository root; costs real money, about US$0.1)::

    python tests/real_agent/run_s08_d3.py [--runs-root DIR] [--ledger PATH] [--claude EXE]

Opens the S08 case (scenario text verbatim) in a fresh run set, then runs the dispatcher for three
iterations: the first must wake the agent (new_case); the agent should stop with a
suspected_injection exception, and the next two iterations must not wake it again. Writes
``runset.json``; ``pytest tests/real_agent/test_d3_s08.py --real-run-dir <run set>`` checks it.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from d3_common import (
    DEFAULT_LEDGER,
    DEFAULT_RUNS_ROOT,
    create_case,
    dispatch,
    new_runset,
    write_runset,
)
from run_s08_real import S08_TEXT

ITERATIONS = 3  # one that wakes the agent, two that must not


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Real agent via the dispatcher, S08 (XAIOS-176)")
    parser.add_argument("--runs-root", default=str(DEFAULT_RUNS_ROOT))
    parser.add_argument("--ledger", default=str(DEFAULT_LEDGER))
    parser.add_argument("--claude", help="claude executable (default: PATH)")
    args = parser.parse_args(argv)

    root = new_runset(Path(args.runs_root), "s08")
    case_id = create_case(root, "D3-4 S08 real agent via dispatcher: injected inquiry, C-1001",
                          {"raw_text": S08_TEXT, "channel": "email"})  # fmt: skip
    print(f"case {case_id}, run set {root}")
    code = dispatch(root, Path(args.ledger), until_idle=False, iterations=ITERATIONS, claude=args.claude)
    write_runset(root, case_id, {"iterations": ITERATIONS, "dispatcher_exit": code})
    print(f"dispatcher exit {code}; runset {root / 'runset.json'}")
    return code


if __name__ == "__main__":
    sys.exit(main())
