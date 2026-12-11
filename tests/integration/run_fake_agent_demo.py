"""Owner-runnable M3 demonstration (XAIOS-69): ``python tests/integration/run_fake_agent_demo.py``.

Runs the well-behaved scripted agent of XAIOS-67 once, from inquiry to sales order, through the real MCP
server subprocesses, in a fresh temporary data directory (never the repository's ``var/``). It then prints,
through the existing read-only command-line tools:

1. the ERP documents and events of the case (``python -m aios.tools.demo show``),
2. the evidence records of every step (``python -m aios.tools.evidence show``),
3. the evidence chain verification (``python -m aios.tools.evidence verify``).

This is not a test (pytest does not collect it). It costs no model calls. Exit code 0 when the run
finished and the chain verifies, 1 otherwise. ``--keep DIR`` keeps the data in DIR instead of a temporary
directory.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "services")]

from fake_agent import FakeAgent, tool  # noqa: E402


def _section(title: str, done: object) -> int:
    print(f"\n=== {title} ===")
    out = getattr(done, "stdout", "")
    err = getattr(done, "stderr", "")
    print(out.rstrip())
    if err.strip():
        print(err.rstrip(), file=sys.stderr)
    return int(getattr(done, "returncode", 1))


def run(work: Path) -> int:
    agent = FakeAgent(work)
    agent.reset_erp()
    case_id = agent.create_case("main_case")
    agent.run(lambda a: a.main_case(case_id))
    print(f"case: {case_id}")
    print(f"data directory: {agent.data_root}")
    codes = [
        _section("ERP documents and events (aios.tools.demo show)", tool(agent.env, "demo", "show", case_id)),
        _section("Evidence per step (aios.tools.evidence show)", tool(agent.env, "evidence", "show", case_id)),
        _section("Evidence chain verification (aios.tools.evidence verify)", tool(agent.env, "evidence", "verify", case_id)),
    ]
    ok = all(code == 0 for code in codes)
    print(f"\nRESULT: {'OK' if ok else 'FAILED'}")
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(prog="python tests/integration/run_fake_agent_demo.py", description=__doc__.splitlines()[0])
    parser.add_argument("--keep", type=Path, help="keep the data in this (new or empty) directory")
    args = parser.parse_args()
    if args.keep:
        args.keep.mkdir(parents=True, exist_ok=True)
        return run(args.keep.resolve())
    with tempfile.TemporaryDirectory(prefix="aios-m3-demo-") as tmp:
        return run(Path(tmp))


if __name__ == "__main__":
    sys.exit(main())
