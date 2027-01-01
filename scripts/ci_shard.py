#!/usr/bin/env python3
"""Print the integration test files of one CI shard (XAIOS-351).

Usage: ``python3 scripts/ci_shard.py <shard, from 1> <number of shards>``. Prints the files on one line.

Every ``tests/integration/test_*.py`` lands in exactly one shard: the files are read from the directory, never from
the table below. The table only balances the shards; a file without an entry counts as DEFAULT_SECONDS. Files that
share an ``xdist_group`` stay together, because they share fixture data.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GROUP = re.compile(r"xdist_group\(\s*(?:name\s*=\s*)?[\"']([^\"']+)[\"']")
DEFAULT_SECONDS = 20
# Test seconds per file, measured on the CI run of XAIOS-351 (Linux). Refresh it when the shards drift apart.
SECONDS: dict[str, int] = {}


def groups_of(directory: Path) -> dict[str, set[str]]:
    """File name -> the xdist groups it names."""
    return {
        path.name: set(GROUP.findall(path.read_text(encoding="utf-8"))) for path in sorted(directory.glob("test_*.py"))
    }


def assign(groups: dict[str, set[str]], total: int) -> list[list[str]]:
    """The files of every shard: bundles of files that share a group, the longest first, each to the lightest shard."""
    bundles: list[tuple[set[str], set[str]]] = []
    for name in sorted(groups):
        files, tags = {name}, set(groups[name])
        rest = []
        for other_files, other_tags in bundles:
            if tags & other_tags:
                files, tags = files | other_files, tags | other_tags
            else:
                rest.append((other_files, other_tags))
        bundles = [*rest, (files, tags)]
    shards: list[list[str]] = [[] for _ in range(total)]
    loads = [0] * total
    weighed = sorted(((sum(SECONDS.get(f, DEFAULT_SECONDS) for f in files), sorted(files)) for files, _ in bundles),
                     key=lambda bundle: (-bundle[0], bundle[1]))
    for seconds, files in weighed:
        lightest = loads.index(min(loads))
        loads[lightest] += seconds
        shards[lightest] += files
    return [sorted(shard) for shard in shards]


def main(argv: list[str]) -> int:
    shard, total = int(argv[0]), int(argv[1])
    if not 1 <= shard <= total:
        print(f"shard {shard} of {total} does not exist", file=sys.stderr)
        return 2
    files = assign(groups_of(REPO / "tests" / "integration"), total)[shard - 1]
    if not files:
        print(f"shard {shard} of {total} is empty", file=sys.stderr)
        return 2
    sys.stdout.reconfigure(newline="\n")  # type: ignore[union-attr]  # bash on Windows would keep a carriage return
    print(" ".join(f"tests/integration/{name}" for name in files))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
