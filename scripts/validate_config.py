#!/usr/bin/env python3
"""Validate X3 AIOS configuration: schemas and cross-references.

Run from the repository root:

    python3 scripts/validate_config.py            # all tenants
    python3 scripts/validate_config.py --tenant demo-tw-mfg

Exit code 0 = consistent. Non-zero = at least one ERROR (printed).
This is the first acceptance gate for ANY change to config/, contracts/ or .claude/agents/.
Requires: pyyaml, jsonschema.

All checks live in services/aios/common/config.py (shared with service startup); this script
only parses arguments and prints the report.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services"))

from aios.common.config import validate  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant")
    args = ap.parse_args()
    report = validate(ROOT, args.tenant)
    for w in report.warnings:
        print(f"WARN  {w}")
    for e in report.errors:
        print(f"ERROR {e}")
    print(f"\n{len(report.errors)} error(s), {len(report.warnings)} warning(s)")
    return 1 if report.errors else 0


if __name__ == "__main__":
    sys.exit(main())
