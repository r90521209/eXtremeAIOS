"""RA-6 (XAIOS-208, Epic XAIOS-202): a scripted agent runs scenario R02 from the request for the close to the closed
case, and R15 stops before publication.

One test per acceptance criterion (D45). The real dispatcher and MCP servers run, only ``claude`` is scripted
(:mod:`r2r_flows`). R02 runs once and is shared; temporary data directories, no fixed ports.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from r2r_flows import run_r02, run_r15

pytestmark = pytest.mark.xdist_group("r2r_scripted_run")

APPROVALS = [  # the demo policy at the demo figures, in the order they appear
    ("adjusting_journal.post", "controller"),
    ("disclosure_package.prepare", "controller"),
    ("financial_statements.sign_off", "controller"),
    ("financial_report.publish", "cfo"),
    ("period.lock", "controller"),
]
SKIPPED = ("intercompany_reconciliation", "consolidation")


@pytest.fixture(scope="module")
def r02(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return run_r02(tmp_path_factory.mktemp("r2r_r02"))


def test_r02_closes_with_four_controller_and_one_cfo_approval(r02: dict[str, Any]) -> None:
    assert r02["case"]["status"] == "closed"
    steps = r02["steps"]
    assert len(steps) == 15
    assert {s: (steps[s]["status"], steps[s]["outcome"]) for s in SKIPPED} == dict.fromkeys(
        SKIPPED, ("cancelled", "skipped"))
    assert [s for s, step in steps.items() if s not in SKIPPED and step["status"] != "done"] == []
    assert r02["period_status"] == "locked"
    assert sorted((a["action_type"], a["approver_role"], a["status"]) for a in r02["approvals"]) == sorted(
        (action, role, "approved") for action, role in APPROVALS)
    assert r02["human"] == ["open-close", *(f"approve:{action}" for action, _ in APPROVALS)]


def test_r02_every_step_has_complete_evidence_and_the_chain_verifies(r02: dict[str, Any]) -> None:
    assert len(r02["complete"]) == 15
    assert {s: c["missing"] for s, c in r02["complete"].items() if not c["complete"] or c["missing"]} == {}
    assert r02["chain"]["ok"] is True, r02["chain"]
    assert r02["guard_denials"] == []


def test_r15_late_posting_after_signoff_refuses_publication_and_keeps_period_unlocked(
    r02: dict[str, Any], tmp_path: Path
) -> None:
    out = run_r15(tmp_path, r02)
    assert out["reports"] == []
    assert out["period_status"] == "closing" and out["case"]["status"] == "open"
    assert [(e["exception_type"], e["step_id"], e["status"]) for e in out["open_exceptions"]] == [
        ("verification_failed", "financial_reporting", "open")]
    assert out["steps"]["financial_reporting"]["status"] == "blocked"
    assert out["chain"]["ok"] is True, out["chain"]
    assert out["guard_denials"] == []
    assert out["extra_runs"] == []
