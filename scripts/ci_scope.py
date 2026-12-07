#!/usr/bin/env python3
"""Decide whether a change needs the full CI test run (decision D32).

Reads the changed file paths (one per line, repository-relative, POSIX form) from stdin and
prints exactly one line:

    heavy=true     run the full checks (any file outside SAFE, an empty list, or a bad line)
    heavy=false    every changed file is in SAFE: no check in .github/workflows/ci.yml reads it

Fail closed: when in doubt the answer is heavy=true. SAFE is a whitelist; add a pattern only
after checking that no test, script or hook reads the files it matches. If a test ever starts
reading a path that SAFE matches, remove that pattern in the same change.

Exit code is always 0 for a decision; 2 only for an internal error (the workflow then treats
the scope as heavy).
"""
from __future__ import annotations

import re
import sys

SAFE = re.compile(
    r"^(?:"
    r"metrics/events/[^/]+\.jsonl"   # housekeeping PRs: session events only
    r"|docs/.+"                      # specs, decisions, planning notes
    r"|backlog/.+"                   # BACKLOG.md and STATUS.md
    r"|README\.md"
    r")$"
)


def is_heavy(paths: list[str]) -> bool:
    cleaned = [p.strip() for p in paths if p.strip()]
    if not cleaned:
        return True
    for p in cleaned:
        if ".." in p.split("/") or p.startswith("/") or "\\" in p:
            return True
        if not SAFE.match(p):
            return True
    return False


def main() -> int:
    paths = sys.stdin.read().splitlines()
    print("heavy=true" if is_heavy(paths) else "heavy=false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
