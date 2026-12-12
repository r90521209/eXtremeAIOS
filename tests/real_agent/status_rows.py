"""Print the backlog/STATUS.md table rows of a recorded run set (XAIOS-167).

Usage: ``python tests/real_agent/status_rows.py <runset dir>``. The lead pastes the output under
the heading ``D1 真實代理執行紀錄`` (the header lines are printed too).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

HEADER = (
    "| run_id | 案件 | 回合數 | 費用 USD | 守衛拒絕 | 調整與原因 |",
    "|---|---|---|---|---|---|",
)


def row(record: dict[str, object]) -> str:
    cells = (
        record["run_id"],
        record["case_id"],
        record["num_turns"],
        record["total_cost_usd"],
        record["guard_denials"],
        str(record["adjustments"]).replace("|", "/").replace("\n", " "),
    )
    return "| " + " | ".join(str(c) for c in cells) + " |"


def rows(runset_dir: Path) -> list[str]:
    runset = json.loads((runset_dir / "runset.json").read_text(encoding="utf-8"))
    return [
        row(json.loads(Path(p).read_text(encoding="utf-8"))) for p in runset["records"]
    ]


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(
            "usage: python tests/real_agent/status_rows.py <runset dir>",
            file=sys.stderr,
        )
        return 2
    print("\n".join([*HEADER, *rows(Path(argv[0]))]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
