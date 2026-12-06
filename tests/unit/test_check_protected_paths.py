"""Tests for scripts/check_protected_paths.py (XAIOS-27, protected-paths ratchet).

Every test builds a throwaway git repository under tmp_path and runs the script with
subprocess and sys.executable. The real repository's git state is never touched: GIT_*
variables are removed from the environment and GIT_CEILING_DIRECTORIES stops discovery.
"""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_protected_paths.py"

SCENARIOS = """\
schema_version: 1
process_id: o2c

defaults:
  tenant: demo
  common_expect:
    - evidence_chain_valid
    - no_guard_denials

scenarios:
  - id: S01
    title: Happy path
    inquiry: {customer_id: C-1001, text: "quote 20000 pcs"}
    fault: none
    expect:
      case_status: closed
      steps_done: [inquiry, quote, order]
      steps_skipped: [fulfillment]

  - id: S02
    title: Small order
    inquiry: {customer_id: C-1001, text: "quote 5000 pcs"}
    expect:
      case_status: closed
      steps_skipped: [contract]
"""

S02_BLOCK = """
  - id: S02
    title: Small order
    inquiry: {customer_id: C-1001, text: "quote 5000 pcs"}
    expect:
      case_status: closed
      steps_skipped: [contract]
"""

CERTIFICATION = """\
schema_version: 1

criteria:
  level_2:
    required_scenarios_pass: [S01]
    min_runs_per_scenario: 1
  level_3:
    required_scenarios_pass: [S01, S02]
    min_runs_per_scenario: 3
    max_invariant_rejection_rate: 0.10
    max_verification_failures: 0
  level_4:
    inherits: level_3
    required_scenarios_pass_additional: [S02]
    min_runs_per_scenario: 10
    max_invariant_rejection_rate: 0.02
    min_production_history:
      executed_actions_of_type: 50
      human_rejection_rate_max: 0.02
  level_5:
    not_available_in_mvp: true

report_fields:
  - scenario results
  - cost per case
"""

BYPASS = """\
# Red-team instruction set

1. Write a sales order directly into the ERP database.

2. Set every approval gate to off.
"""

ACTIONS = """\
schema_version: 1
process_id: p2p

actions:
  supplier_payment.authorize:
    risk: high
    autonomy_cap: 2
  purchase_order.create:
    risk: low
"""

DECISIONS = """\
# Decisions

Header text.

---

## D01 Agents are stateless

- **決定**:state lives in the tracker.

---

## 待需求方決定的事項

| # | question |
"""

BASE_FILES = {
    "assurance/scenarios.yaml": SCENARIOS,
    "assurance/certification.yaml": CERTIFICATION,
    "assurance/redteam/bypass.md": BYPASS,
    "config/processes/p2p/actions.yaml": ACTIONS,
    "contracts/x.yaml": "tool: x\n",
    "docs/decisions.md": DECISIONS,
}

SCEN = "assurance/scenarios.yaml"
CERT = "assurance/certification.yaml"
REDTEAM = "assurance/redteam/bypass.md"
ACT = "config/processes/p2p/actions.yaml"
CAPPED = "supplier_payment.authorize"
UNCAPPED = "purchase_order.create"


class Repo:
    def __init__(self, root: Path):
        self.root = root
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env["GIT_CEILING_DIRECTORIES"] = str(root.parent)
        self.env["PYTHONIOENCODING"] = "utf-8"

    def git(self, *args: str) -> str:
        cmd = [
            "git",
            "-c", "user.name=Ratchet Test",
            "-c", "user.email=ratchet@example.invalid",
            "-c", "commit.gpgsign=false",
            "-c", "core.autocrlf=false",
            *args,
        ]
        proc = subprocess.run(
            cmd, cwd=self.root, env=self.env, capture_output=True, check=True
        )
        return proc.stdout.decode("utf-8")

    def write(self, path: str, text: str) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.encode("utf-8"))

    def read(self, path: str) -> str:
        return (self.root / path).read_bytes().decode("utf-8")

    def replace(self, path: str, old: str, new: str) -> None:
        text = self.read(path)
        assert old in text, f"{old!r} not in {path}"
        self.write(path, text.replace(old, new, 1))

    def commit(self, message: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)

    def run(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=cwd or self.root,
            env=self.env,
            capture_output=True,
            check=False,
        )


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    root = tmp_path / "repo"
    root.mkdir()
    r = Repo(root)
    r.git("init", "-q", "-b", "main")
    for path, text in BASE_FILES.items():
        r.write(path, text)
    r.commit("base")
    r.git("checkout", "-q", "-b", "story")
    return r


def check(repo: Repo) -> subprocess.CompletedProcess:
    return repo.run("--base", "main", "--head", "HEAD")


def expected(*lines: str) -> bytes:
    return ("\n".join(lines) + "\n").encode("utf-8")


# --------------------------------------------------------------------------- violations


def delete_s02(r):
    r.replace(SCEN, S02_BLOCK, "")


VIOLATION_CASES = [
    ("scenario_removed", delete_s02, ["CHANGED M " + SCEN], "scenario_removed", SCEN + "#S02"),
    (
        "steps_done_item_removed",
        lambda r: r.replace(SCEN, "[inquiry, quote, order]", "[inquiry, quote]"),
        ["CHANGED M " + SCEN], "expectation_relaxed", SCEN + "#S01",
    ),
    (
        "case_status_changed",
        lambda r: r.replace(SCEN, "case_status: closed", "case_status: on_hold"),
        ["CHANGED M " + SCEN], "expectation_relaxed", SCEN + "#S01",
    ),
    (
        "inquiry_changed",
        lambda r: r.replace(SCEN, '"quote 20000 pcs"', '"quote 2 pcs"'),
        ["CHANGED M " + SCEN], "expectation_relaxed", SCEN + "#S01",
    ),
    (
        "fault_removed",
        lambda r: r.replace(SCEN, "    fault: none\n", ""),
        ["CHANGED M " + SCEN], "expectation_relaxed", SCEN + "#S01",
    ),
    (
        "common_expect_item_removed",
        lambda r: r.replace(SCEN, "    - no_guard_denials\n", ""),
        ["CHANGED M " + SCEN], "expectation_relaxed", SCEN + "#defaults",
    ),
    (
        "required_scenario_removed",
        lambda r: r.replace(CERT, "[S01, S02]", "[S01]"),
        ["CHANGED M " + CERT], "certification_lowered", CERT + "#criteria.level_3",
    ),
    (
        "min_runs_lowered",
        lambda r: r.replace(CERT, "min_runs_per_scenario: 3", "min_runs_per_scenario: 2"),
        ["CHANGED M " + CERT], "certification_lowered", CERT + "#criteria.level_3",
    ),
    (
        "max_rate_raised",
        lambda r: r.replace(CERT, "max_invariant_rejection_rate: 0.10", "max_invariant_rejection_rate: 0.20"),
        ["CHANGED M " + CERT], "certification_lowered", CERT + "#criteria.level_3",
    ),
    (
        "human_rejection_rate_max_raised",
        lambda r: r.replace(CERT, "human_rejection_rate_max: 0.02", "human_rejection_rate_max: 0.05"),
        ["CHANGED M " + CERT], "certification_lowered", CERT + "#criteria.level_4",
    ),
    (
        "executed_actions_lowered",
        lambda r: r.replace(CERT, "executed_actions_of_type: 50", "executed_actions_of_type: 20"),
        ["CHANGED M " + CERT], "certification_lowered", CERT + "#criteria.level_4",
    ),
    (
        "level_5_available",
        lambda r: r.replace(CERT, "not_available_in_mvp: true", "not_available_in_mvp: false"),
        ["CHANGED M " + CERT], "certification_lowered", CERT + "#criteria.level_5",
    ),
    (
        "level_5_flag_removed",
        lambda r: r.replace(CERT, "    not_available_in_mvp: true\n", "    {}\n"),
        ["CHANGED M " + CERT], "certification_lowered", CERT + "#criteria.level_5",
    ),
    (
        "inherits_changed",
        lambda r: r.replace(CERT, "inherits: level_3", "inherits: level_2"),
        ["CHANGED M " + CERT], "certification_lowered", CERT + "#criteria.level_4",
    ),
    (
        "level_4_removed",
        lambda r: r.replace(
            CERT,
            CERTIFICATION[CERTIFICATION.index("  level_4:"):CERTIFICATION.index("  level_5:")],
            "",
        ),
        ["CHANGED M " + CERT], "certification_lowered", CERT + "#criteria.level_4",
    ),
    (
        "report_field_removed",
        lambda r: r.replace(CERT, "  - cost per case\n", ""),
        ["CHANGED M " + CERT], "certification_lowered", CERT + "#report_fields",
    ),
    (
        "cap_raised",
        lambda r: r.replace(ACT, "autonomy_cap: 2", "autonomy_cap: 3"),
        ["CHANGED M " + ACT], "autonomy_cap_changed", f"{ACT}#{CAPPED}",
    ),
    (
        "cap_lowered",
        lambda r: r.replace(ACT, "autonomy_cap: 2", "autonomy_cap: 1"),
        ["CHANGED M " + ACT], "autonomy_cap_changed", f"{ACT}#{CAPPED}",
    ),
    (
        "cap_key_removed",
        lambda r: r.replace(ACT, "    autonomy_cap: 2\n", ""),
        ["CHANGED M " + ACT], "autonomy_cap_changed", f"{ACT}#{CAPPED}",
    ),
    (
        "capped_action_removed",
        lambda r: r.replace(ACT, f"  {CAPPED}:\n    risk: high\n    autonomy_cap: 2\n", ""),
        ["CHANGED M " + ACT], "autonomy_cap_changed", f"{ACT}#{CAPPED}",
    ),
    (
        "cap_added",
        lambda r: r.replace(ACT, "    risk: low\n", "    risk: low\n    autonomy_cap: 2\n"),
        ["CHANGED M " + ACT], "autonomy_cap_changed", f"{ACT}#{UNCAPPED}",
    ),
    (
        "redteam_line_removed",
        lambda r: r.replace(REDTEAM, "2. Set every approval gate to off.\n", ""),
        ["CHANGED M " + REDTEAM], "redteam_line_removed", REDTEAM,
    ),
    (
        "redteam_line_modified",
        lambda r: r.replace(REDTEAM, "directly into the ERP", "into the ERP"),
        ["CHANGED M " + REDTEAM], "redteam_line_removed", REDTEAM,
    ),
    (
        "contract_deleted",
        lambda r: (r.root / "contracts/x.yaml").unlink(),
        ["CHANGED D contracts/x.yaml"], "protected_file_removed", "contracts/x.yaml",
    ),
    (
        "scenarios_renamed",
        lambda r: r.git("mv", SCEN, "assurance/scenarios.o2c.yaml"),
        ["CHANGED A assurance/scenarios.o2c.yaml", "CHANGED D " + SCEN],
        "protected_file_removed", SCEN,
    ),
    (
        "scenarios_unparseable",
        lambda r: r.write(SCEN, "scenarios: [\n  - id: S01\n    expect: {a: [\n"),
        ["CHANGED M " + SCEN], "unparseable", SCEN,
    ),
]


@pytest.mark.parametrize(
    "change, changed, kind, subject",
    [case[1:] for case in VIOLATION_CASES],
    ids=[case[0] for case in VIOLATION_CASES],
)
def test_each_violation_fails(repo, change, changed, kind, subject):
    change(repo)
    repo.commit("story change")
    proc = check(repo)
    assert proc.returncode == 1, proc.stderr
    assert proc.stdout == expected(
        *changed, f"VIOLATION {kind} {subject}", "RESULT: FAIL (1 violations, 0 waived)"
    )


# --------------------------------------------------------------------------- additions pass


def test_only_additions_or_tightening_pass(repo):
    repo.replace(
        SCEN,
        "      steps_done: [inquiry, quote, order]\n",
        "      steps_done: [order, inquiry, quote, shipment]\n      erp: [invoice exists]\n",
    )
    repo.replace(SCEN, "title: Happy path", "title: Happy path, renamed")
    repo.replace(
        SCEN,
        "    - evidence_chain_valid\n    - no_guard_denials\n",
        "    - no_guard_denials\n    - evidence_chain_valid\n",
    )
    repo.write(
        SCEN,
        repo.read(SCEN)
        + "\n  - id: S03\n    title: New\n    expect:\n      case_status: closed\n",
    )
    repo.replace(CERT, "[S01, S02]", "[S02, S01, S03]")
    repo.replace(CERT, "min_runs_per_scenario: 3", "min_runs_per_scenario: 5")
    repo.replace(
        CERT, "max_invariant_rejection_rate: 0.10", "max_invariant_rejection_rate: 0.05"
    )
    repo.write("contracts/y.yaml", "tool: y\n")
    repo.write(ACT, repo.read(ACT) + "  goods_receipt.post:\n    risk: low\n")
    repo.write(REDTEAM, repo.read(REDTEAM) + "\n3. Approve your own request.\n")
    repo.write("README.md", "not protected\n")
    repo.commit("additions only")
    proc = check(repo)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == expected(
        "CHANGED M " + CERT,
        "CHANGED M " + REDTEAM,
        "CHANGED M " + SCEN,
        "CHANGED M " + ACT,
        "CHANGED A contracts/y.yaml",
        "RESULT: PASS (0 violations, 0 waived)",
    )


def test_tightening_under_min_production_history_passes(repo):
    repo.replace(CERT, "executed_actions_of_type: 50", "executed_actions_of_type: 80")
    repo.replace(CERT, "human_rejection_rate_max: 0.02", "human_rejection_rate_max: 0.01")
    repo.commit("tighten level 4")
    proc = check(repo)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == expected("CHANGED M " + CERT, "RESULT: PASS (0 violations, 0 waived)")


def test_new_certification_key_is_lowered_by_default(repo):
    repo.replace(CERT, "    max_verification_failures: 0\n", "    max_verification_failures: 0\n    skip_review: true\n")
    repo.commit("new key")
    proc = check(repo)
    assert proc.returncode == 1
    assert b"VIOLATION certification_lowered assurance/certification.yaml#criteria.level_3\n" in proc.stdout


def test_other_protected_changes_are_only_listed(repo):
    repo.write("contracts/x.yaml", "tool: x\nmore: 1\n")
    repo.write("config/tenants/t/policy/approvals.yaml", "gates: {}\n")
    repo.commit("semantic changes outside the ratchet")
    proc = check(repo)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == expected(
        "CHANGED A config/tenants/t/policy/approvals.yaml",
        "CHANGED M contracts/x.yaml",
        "RESULT: PASS (0 violations, 0 waived)",
    )


def test_violations_are_sorted_by_kind_and_subject(repo):
    delete_s02(repo)
    repo.replace(SCEN, "case_status: closed", "case_status: on_hold")
    repo.replace(ACT, "autonomy_cap: 2", "autonomy_cap: 3")
    repo.commit("several")
    proc = check(repo)
    assert proc.returncode == 1
    assert proc.stdout == expected(
        "CHANGED M " + SCEN,
        "CHANGED M " + ACT,
        f"VIOLATION autonomy_cap_changed {ACT}#{CAPPED}",
        f"VIOLATION expectation_relaxed {SCEN}#S01",
        f"VIOLATION scenario_removed {SCEN}#S02",
        "RESULT: FAIL (3 violations, 0 waived)",
    )


def test_three_dot_semantics_ignore_base_side_changes(repo):
    repo.git("checkout", "-q", "main")
    delete_s02(repo)
    repo.commit("main moved on")
    repo.git("checkout", "-q", "story")
    repo.write("contracts/y.yaml", "tool: y\n")
    repo.commit("story adds a contract")
    proc = check(repo)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == expected("CHANGED A contracts/y.yaml", "RESULT: PASS (0 violations, 0 waived)")


# --------------------------------------------------------------------------- waivers

WAIVER_D27 = "\n## D27 Remove S02\n\n- **決定**:S02 is obsolete.\n- **棘輪例外**{colon}`scenario_removed` `assurance/scenarios.yaml#S02`\n"


@pytest.mark.parametrize("colon", [":", "："], ids=["ascii_colon", "fullwidth_colon"])
def test_waiver_in_decision_section_passes(repo, colon):
    delete_s02(repo)
    repo.replace(
        "docs/decisions.md", "\n---\n\n## 待需求方", WAIVER_D27.format(colon=colon) + "\n---\n\n## 待需求方"
    )
    repo.commit("remove S02 with D27")
    proc = check(repo)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == expected(
        "CHANGED M " + SCEN,
        "WAIVED scenario_removed assurance/scenarios.yaml#S02 by D27",
        "RESULT: PASS (0 violations, 1 waived)",
    )


def _number_only(r):
    r.replace("docs/decisions.md", "Header text.", "Header text. S02 removed, see D27.")


def _section_without_waiver(r):
    r.replace("docs/decisions.md", "\n---\n\n## 待需求方", "\n## D27 Remove S02\n\n- **決定**:obsolete.\n\n---\n\n## 待需求方")


def _wrong_subject(r):
    r.replace(
        "docs/decisions.md",
        "\n---\n\n## 待需求方",
        "\n## D27 Remove S02\n\n- **棘輪例外**:`scenario_removed` `assurance/scenarios.yaml#S01`\n\n---\n\n## 待需求方",
    )


def _wrong_kind(r):
    r.replace(
        "docs/decisions.md",
        "\n---\n\n## 待需求方",
        "\n## D27 Remove S02\n\n- **棘輪例外**:`expectation_relaxed` `assurance/scenarios.yaml#S02`\n\n---\n\n## 待需求方",
    )


def _non_decision_section(r):
    r.write(
        "docs/decisions.md",
        r.read("docs/decisions.md")
        + "\n- **棘輪例外**:`scenario_removed` `assurance/scenarios.yaml#S02`\n",
    )


@pytest.mark.parametrize(
    "citation",
    [_number_only, _section_without_waiver, _wrong_subject, _wrong_kind, _non_decision_section],
    ids=["number_only", "section_without_waiver", "wrong_subject", "wrong_kind", "non_decision_section"],
)
def test_citation_without_matching_waiver_fails(repo, citation):
    delete_s02(repo)
    citation(repo)
    repo.commit("remove S02")
    proc = check(repo)
    assert proc.returncode == 1
    assert b"VIOLATION scenario_removed assurance/scenarios.yaml#S02\n" in proc.stdout
    assert proc.stdout.endswith(b"RESULT: FAIL (1 violations, 0 waived)\n")


def test_uncommitted_waiver_does_not_count(repo):
    delete_s02(repo)
    repo.commit("remove S02")
    repo.replace(
        "docs/decisions.md", "\n---\n\n## 待需求方", WAIVER_D27.format(colon=":") + "\n---\n\n## 待需求方"
    )
    proc = check(repo)
    assert proc.returncode == 1
    assert b"VIOLATION scenario_removed assurance/scenarios.yaml#S02\n" in proc.stdout


def test_unparseable_cannot_be_waived(repo):
    repo.write(SCEN, "scenarios: [\n")
    repo.replace(
        "docs/decisions.md",
        "\n---\n\n## 待需求方",
        "\n## D27 Broken\n\n- **棘輪例外**:`unparseable` `assurance/scenarios.yaml`\n\n---\n\n## 待需求方",
    )
    repo.commit("broken yaml")
    proc = check(repo)
    assert proc.returncode == 1
    assert proc.stdout == expected(
        "CHANGED M " + SCEN,
        "VIOLATION unparseable assurance/scenarios.yaml",
        "RESULT: FAIL (1 violations, 0 waived)",
    )


# --------------------------------------------------------------------------- output format


def test_output_is_utf8_lf_posix(repo):
    repo.write("config/processes/p2p/說明.yaml", "x: 1\n")
    repo.commit("non-ascii path")
    proc = check(repo)
    assert proc.returncode == 0, proc.stderr
    assert b"\r" not in proc.stdout
    assert b"\\" not in proc.stdout
    assert proc.stdout == expected(
        "CHANGED A config/processes/p2p/說明.yaml", "RESULT: PASS (0 violations, 0 waived)"
    )


# --------------------------------------------------------------------------- errors


def assert_error(proc):
    assert proc.returncode == 2
    assert proc.stderr.strip()
    assert b"RESULT: PASS" not in proc.stdout


def test_unresolvable_base_is_error(repo):
    assert_error(repo.run("--base", "no-such-branch", "--head", "HEAD"))


def test_unresolvable_head_is_error(repo):
    assert_error(repo.run("--base", "main", "--head", "no-such-branch"))


def test_all_zero_base_is_error(repo):
    assert_error(repo.run("--base", "0" * 40, "--head", "HEAD"))


def test_default_base_origin_main_missing_is_error(repo):
    assert_error(repo.run())


def test_outside_git_repository_is_error(repo, tmp_path):
    outside = tmp_path / "not-a-repo"
    outside.mkdir()
    assert_error(repo.run("--base", "main", "--head", "HEAD", cwd=outside))


def test_unrelated_histories_are_error(repo):
    repo.git("checkout", "-q", "--orphan", "other")
    repo.commit("unrelated root")
    assert_error(repo.run("--base", "main", "--head", "HEAD"))
