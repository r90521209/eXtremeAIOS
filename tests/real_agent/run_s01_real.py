"""D1-2 runner (XAIOS-167): one S01 case handled by the real agent up to the sales order.

Usage (from the repository root, no AIOS_* variable is needed)::

    python tests/real_agent/run_s01_real.py [--attempt-note "why the prompt was adjusted"]
                                            [--accept-as OPERATOR]

Steps: preflight (stops on failure), fresh data directory under experiments/d1/runs/<stamp>-s01/,
ERP reset and the S01 case for C-1001 (test setup, not a human intervention), run 1 (new_case),
the customer's acceptance (printed for the human, or run here with --accept-as), run 2
(event_arrived). Writes ``runset.json`` next to the data; the acceptance tests read it with
``pytest tests/real_agent --real-run-dir <that directory>``. Never writes the repository var/.
This script is not a test module (its name does not start with ``test_``); it costs real money.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SERVICES = REPO / "services"
sys.path.insert(0, str(SERVICES))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from aios.dispatcher import launch
from real_reader import CUSTOMER, INQUIRY_TEXT, Reader, snapshot

EXIT_PREFLIGHT = 5


def child_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    env["PYTHONPATH"] = str(SERVICES)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def accept_command(data_dir: Path, case_id: str, operator: str) -> list[str]:
    return [
        sys.executable, "-m", "aios.tools.demo", "--data-dir", str(data_dir),
        "customer-input", "accept-quote", "--case", case_id, "--operator", operator,
    ]  # fmt: skip


def run_preflight(scratch_data: Path) -> bool:
    done = subprocess.run(
        [sys.executable, "-m", "aios.dispatcher.preflight", "--data-dir", str(scratch_data)],
        env=child_env(), cwd=REPO, capture_output=True, text=True, encoding="utf-8", check=False,
    )  # fmt: skip
    if done.returncode != 0:
        print(
            "PREFLIGHT FAILED; no run was started.\n" + done.stdout + done.stderr,
            file=sys.stderr,
        )
    return done.returncode == 0


def create_case(reader: Reader) -> str:
    """Reset the ERP and open the S01 case (test setup; same method as fake_agent.create_case)."""
    reader.data_root.mkdir(parents=True)
    reader.reset_erp()
    from aios.adapters.tracker.local import LocalTrackerAdapter

    with reader.in_context():
        facts = {
            "inquiry": {
                "raw_text": INQUIRY_TEXT,
                "channel": "email",
                "customer_id": CUSTOMER,
            }
        }
        title = "D1-2 S01 real agent: C-1001, 10000 pcs P-CN-0401"
        item = (
            LocalTrackerAdapter()
            .create(
                "case", {"process_id": "o2c", "title": title, "facts": facts}, title
            )
            .item
        )
        return str(item["id"])


def write_runset(root: Path, case_id: str, data_dir: Path, records: list[Path]) -> None:
    runset = {
        "case_id": case_id,
        "data_dir": str(data_dir),
        "records": [str(p) for p in records],
    }
    (root / "runset.json").write_text(
        json.dumps(runset, indent=2) + "\n", encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Real agent, S01 up to the sales order (XAIOS-167)"
    )
    parser.add_argument(
        "--attempt-note",
        default="無",
        help="why the prompt was adjusted (a rerun must say)",
    )
    parser.add_argument(
        "--accept-as",
        metavar="OPERATOR",
        help="run the accept-quote command here as OPERATOR",
    )
    parser.add_argument("--runs-root", default=str(launch.DEFAULT_RUNS_DIR))
    parser.add_argument("--ledger", default=str(launch.DEFAULT_LEDGER))
    parser.add_argument(
        "--claude",
        help="claude executable (default: PATH); a .py file is run with Python",
    )
    args = parser.parse_args(argv)

    root = Path(args.runs_root).resolve() / (
        datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-s01"
    )
    root.mkdir(parents=True)
    if not run_preflight(root / "preflight-data"):
        return EXIT_PREFLIGHT

    data_dir = root / "data"
    reader = Reader(data_dir, root / "scratch")
    (root / "scratch").mkdir()
    case_id = create_case(reader)
    print(f"case {case_id}, data {data_dir}")
    records: list[Path] = []

    def go(wake_reason: str, note: str) -> int:
        code, path = launch.launch_run(
            case_id, wake_reason=wake_reason, data_dir=data_dir, ledger=Path(args.ledger),
            runs_dir=root / "runs", claude=args.claude, adjustments=note,
        )  # fmt: skip
        if path is not None:
            records.append(path)
            write_runset(root, case_id, data_dir, records)
            print(f"{wake_reason}: {path}")
        return code

    code = go("new_case", args.attempt_note)
    if code != 0:
        return code  # exit 3: refused by the cost ledger, message already printed
    first = json.loads(records[0].read_text(encoding="utf-8"))
    if first["outcome"] != "waiting":
        print(
            f"STOP: run 1 outcome is {first['outcome']!r}, not 'waiting'. See {records[0]}",
            file=sys.stderr,
        )
        return 1
    (root / "run1-state.json").write_text(
        json.dumps(snapshot(data_dir, root / "scratch", case_id), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )  # fmt: skip

    command = accept_command(data_dir, case_id, args.accept_as or "<operator name>")
    if args.accept_as:
        done = subprocess.run(
            command,
            env=child_env(),
            cwd=REPO,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        print(done.stdout + done.stderr)
        if done.returncode != 0:
            return 1
    else:
        shown = "PYTHONPATH=services " + " ".join(["python", *command[1:]])
        print(
            f"\nThe customer accepts the quote. Run this (replace the operator name), then press Enter here:\n\n  {shown}\n"
        )
        input()
    return go("event_arrived", "無")


if __name__ == "__main__":
    sys.exit(main())
