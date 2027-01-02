#!/usr/bin/env python3
"""Print the integration test files of one CI shard (XAIOS-351).

Usage: ``python3 scripts/ci_shard.py <shard, from 1> <number of shards>``. Prints the files on one line.

Every test file below ``tests/integration`` lands in exactly one shard: the files are found as pytest finds them
(``test_*.py`` and ``*_test.py``, subfolders included), never taken from the table below. The table only balances the shards; a file without an entry counts as DEFAULT_SECONDS. Files that
share an ``xdist_group`` stay together, because they share fixture data.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GROUP = re.compile(r"xdist_group\(\s*(?:name\s*=\s*)?[\"']([^\"']+)[\"']")
DEFAULT_SECONDS = 20
# Test seconds per file on Windows, the slower side: measured on the CI run of XAIOS-351, the later additions and changes
# on CI runs of XAIOS-318's prerequisite branches, or (marked "estimate") 2.5 times the seconds measured on Linux.
# Refresh it when the shards drift apart.
SECONDS: dict[str, int] = {
    "test_p2p_demo.py": 750,
    "test_p2p_flows.py": 478,
    "test_demo_acceptance_sweep.py": 360,  # estimate (145 s on Linux)
    "test_demo_real_agent_cases.py": 340,  # XAIOS-345: 264 s on Windows CI for the longest test, the rest an estimate
    "test_demo_script_mode.py": 459,
    "test_p2p_contract.py": 415,
    "test_p2p_payment_reconciliation.py": 350,
    "test_r2r_scripted_run.py": 339,
    "test_r2r_publish_and_lock.py": 328,
    "test_dispatcher_wake.py": 307,
    "test_demo_reset.py": 300,
    "test_console_portal.py": 299,
    "test_demo_cases_together.py": 279,  # XAIOS-354: Windows CI run of its branch
    "test_r2r_audit_package.py": 277,
    "test_r2r_grni_invoice.py": 250,  # estimate (101 s on Linux)
    "test_p2p_invoice_match_ap.py": 222,
    "test_r2r_period_reversal.py": 214,
    "test_p2p_payment_block.py": 193,
    "test_r2r_demo.py": 175,
    "test_fake_agent_s01_s03.py": 168,
    "test_fake_agent_s01.py": 141,
    "test_r2r_signoff.py": 118,
    "test_p2p_receipt_inspection.py": 106,
    "test_fake_agent_bypass_server.py": 106,
    "test_r2r_disclosure.py": 105,
    "test_o2c_ledger.py": 74,
    "test_o2c_contract_and_production.py": 70,
    "test_revenue_recognize.py": 70,
    "test_r2r_journals_posting.py": 70,
    "test_contract_signature.py": 65,
    "test_d2_demo.py": 64,
    "test_invoice_issue.py": 64,
    "test_p2p_sourcing_rfq.py": 62,
    "test_r2r_statements.py": 61,
    "test_r2r_variance_evidence.py": 70,  # estimate (28 s on Linux)
    "test_r2r_grni_agreement.py": 68,  # estimate (27 s on Linux)
    "test_r2r_grni_skip.py": 72,  # estimate (29 s on Linux)
    "test_customer_input_confirm_receipt.py": 58,
    "test_p2p_purchase_order.py": 56,
    "test_demo_start.py": 60,  # estimate (23 s on Linux)
    "test_console_data_api.py": 55,  # estimate
    "test_customer_payment_input.py": 38,
    "test_p2p_requisition_budget.py": 37,
    "test_r2r_open_and_data.py": 35,
    "test_stock_reserve.py": 32,
    "test_shipment_release.py": 30,
    "test_console_approvals.py": 120,
    "test_console_p2p_rejection.py": 80,
    "test_console_demo_approval.py": 75,  # estimate
    "test_r2r_skip_scope.py": 45,
    "test_reconciliation_close.py": 70,
    "test_demo_operator_console.py": 70,  # estimate
    "test_portal_numbers_mail_dates.py": 70,  # estimate
    "test_credit_decide.py": 57,
    "test_production_completion.py": 57,
    "test_report_publish.py": 50,
    "test_r2r_reconciliation_accrual.py": 40,
    "test_fake_agent_inquiry_to_order.py": 25,  # estimate
    "test_payment_apply.py": 25,  # estimate
    "test_preflight.py": 20,  # estimate
    "test_fake_agent_s04.py": 15,  # estimate
    "test_portal_evidence_and_governance.py": 15,  # estimate
    "test_evidence_r7_case_fact.py": 12,  # estimate
    "test_evidence_server_wired.py": 5,  # estimate
    "test_p2p_contract_compensation.py": 3,  # estimate
    "test_p2p_demo_dates.py": 1,  # estimate
    "test_pb_demo_year.py": 1,  # estimate
    "test_real_launch.py": 1,  # estimate
}


def groups_of(directory: Path) -> dict[str, set[str]]:
    """Test file, relative to ``directory`` -> the xdist groups it names."""
    found = {path for pattern in ("test_*.py", "*_test.py") for path in directory.rglob(pattern)}
    return {
        path.relative_to(directory).as_posix(): set(GROUP.findall(path.read_text(encoding="utf-8")))
        for path in sorted(found)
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
