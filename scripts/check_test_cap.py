"""Fail when the repository holds more test cases than the cap (D45).

Counts what CI runs: pytest cases collected from tests/unit, tests/contract and tests/integration, plus the
unittest cases in tests/sdlc_integration. The cap is never raised; a PR that would exceed it
deletes a test in the same PR (project-profile.yaml conventions.notes).
"""

from __future__ import annotations

import re
import subprocess
import sys
import unittest

CAP = 400


def main() -> int:
    out = subprocess.run(
        [sys.executable, "-m", "pytest", "tests/unit", "tests/contract", "tests/integration", "--collect-only", "-q", "-p", "no:xdist"],
        capture_output=True,
        text=True,
        check=False,
    )
    found = re.search(r"(\d+) tests? collected", out.stdout)
    if out.returncode != 0 or not found:
        print(out.stdout[-2000:], out.stderr[-2000:], sep="\n")
        print("check_test_cap: pytest collection failed")
        return 2
    pytest_cases = int(found.group(1))
    unittest_cases = unittest.defaultTestLoader.discover("tests/sdlc_integration").countTestCases()
    total = pytest_cases + unittest_cases
    print(f"test cases: {total} (pytest {pytest_cases}, unittest {unittest_cases}), cap {CAP}")
    if total > CAP:
        print(f"check_test_cap: {total} > {CAP}. Delete tests in this PR; the cap is never raised (D45).")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
