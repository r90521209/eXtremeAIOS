"""Tests for XAIOS-12: build-mode hooks write no spool (decision XAIOS-15, option 2).

Every test runs the real hook scripts as subprocesses with a temporary CLAUDE_PROJECT_DIR
that holds a copy of config/agents/roster.yaml. Nothing is written under the real
repository's var/ directory.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
GUARD = REPO / ".claude" / "hooks" / "pretool_guard.py"
TRACE = REPO / ".claude" / "hooks" / "posttool_trace.py"
ROSTER = REPO / "config" / "agents" / "roster.yaml"
UNSET = object()

TRACE_GATEWAY = {
    "tool_name": "mcp__gateway__simulate_action",
    "tool_input": {"actor": "o2c-sales", "action_type": "message.send"},
    "tool_response": {"ok": True},
    "tool_use_id": "tu-1",
}
TRACE_TRACKER = {
    "tool_name": "mcp__tracker__get_case",
    "tool_input": {"case_id": "C-1"},
    "tool_response": {"case_id": "C-1"},
    "tool_use_id": "tu-2",
}
DENY_WRITE_VAR_TENANT = {"tool_name": "Write", "tool_input": {"file_path": "var/demo-tw-mfg/x.json", "content": "{}"}}
DENY_BASH = {"tool_name": "Bash", "tool_input": {"command": "ls"}}
FIELDS = {"ts", "tenant_id", "case_id", "run_id", "actor", "kind", "summary", "data"}


def make_project() -> tempfile.TemporaryDirectory:
    tmp = tempfile.TemporaryDirectory()
    cfg = Path(tmp.name) / "config" / "agents"
    cfg.mkdir(parents=True)
    shutil.copy(ROSTER, cfg / "roster.yaml")
    return tmp


def run_hook(script, proj, payload, mode=UNSET, extra_env=None):
    """Run one hook script; return (exit_code, stdout, stderr)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    env["CLAUDE_PROJECT_DIR"] = proj
    if mode is not UNSET:
        env["AIOS_MODE"] = mode
    env.update(extra_env or {})
    r = subprocess.run(
        [sys.executable, "-I", str(script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    return r.returncode, r.stdout, r.stderr


def spool_files(proj) -> list:
    var = Path(proj) / "var"
    return [p for p in var.rglob("*") if p.is_file()] if var.exists() else []


class BuildModeNoSpoolTests(unittest.TestCase):
    def test_scenario_build_trace_writes_no_spool(self):
        """Scenario: 建置模式下 trace hook 不寫 spool (AIOS_MODE unset)."""
        with make_project() as proj:
            code, _, err = run_hook(TRACE, proj, TRACE_GATEWAY)
            self.assertEqual(code, 0, err)
            self.assertFalse((Path(proj) / "var").exists())
            self.assertEqual(spool_files(proj), [])

    def test_scenario_build_guard_denial_no_spool_but_denied(self):
        """Scenario: 建置模式下守衛拒絕時不寫 spool,但仍拒絕並顯示原因."""
        with make_project() as proj:
            code, _, err = run_hook(
                GUARD, proj, DENY_WRITE_VAR_TENANT, mode="build", extra_env={"AIOS_TENANT": "demo-tw-mfg"}
            )
            self.assertEqual(code, 2)
            self.assertIn("DENIED by control G4", err)
            self.assertFalse((Path(proj) / "var" / "demo-tw-mfg" / "spool").exists())

    def test_scenario_outline_any_non_runtime_mode_is_build(self):
        """Scenario Outline: 非 runtime、assurance 的任何 AIOS_MODE 值都不寫 spool.

        Changed by XAIOS-28 (decision D27): an invalid value ("dev", "") is no longer
        treated as build but gets the strictest rules, so the write is denied earlier by
        G3 instead of G4. It still writes no spool.
        """
        for label, mode, rule in (
            ("unset", UNSET, "G4"),
            ("build", "build", "G4"),
            ("dev", "dev", "G3"),
            ("empty", "", "G3"),
        ):
            with self.subTest(mode=label), make_project() as proj:
                gcode, _, gerr = run_hook(GUARD, proj, DENY_WRITE_VAR_TENANT, mode=mode)
                tcode, _, terr = run_hook(TRACE, proj, TRACE_GATEWAY, mode=mode)
                self.assertEqual(gcode, 2, gerr)
                self.assertTrue(gerr.startswith("DENIED by control %s" % rule), gerr)
                self.assertEqual(tcode, 0, terr)
                self.assertEqual(spool_files(proj), [])
                self.assertFalse((Path(proj) / "var" / "demo-tw-mfg" / "spool").exists())

    def test_scenario_build_mode_keeps_allow_and_deny_decisions(self):
        """Scenario: 建置模式不改變守衛的放行與拒絕決定."""
        with make_project() as proj:
            code, out, err = run_hook(GUARD, proj, {"tool_name": "Read", "tool_input": {"file_path": "README.md"}}, mode="build")
            self.assertEqual(code, 0, err)
            self.assertEqual(err, "")
            self.assertEqual(out, "")
            code, _, err = run_hook(GUARD, proj, {"tool_name": "Write", "tool_input": {"file_path": "var/x"}}, mode="build")
            self.assertEqual(code, 2)
            self.assertIn("DENIED by control G4", err)


class RuntimeSpoolUnchangedTests(unittest.TestCase):
    def test_scenario_outline_runtime_and_assurance_still_spool(self):
        """Scenario Outline: runtime 與 assurance 模式的 spool 行為不變.

        G3 denies Bash in runtime/assurance mode regardless of agent_type, so the Bash
        payload carries no agent_type.
        """
        env = {"AIOS_RUN_ID": "r1", "AIOS_TENANT": "t1"}
        for mode in ("runtime", "assurance"):
            with self.subTest(mode=mode), make_project() as proj:
                tcode, _, terr = run_hook(TRACE, proj, TRACE_TRACKER, mode=mode, extra_env=env)
                gcode, _, gerr = run_hook(GUARD, proj, DENY_BASH, mode=mode, extra_env=env)
                self.assertEqual(tcode, 0, terr)
                self.assertEqual(gcode, 2, gerr)
                self.assertIn("DENIED by control G3", gerr)
                path = Path(proj) / "var" / "t1" / "spool" / "r1.jsonl"
                self.assertTrue(path.is_file())
                lines = path.read_text(encoding="utf-8").splitlines()
                self.assertEqual(len(lines), 2)
                records = [json.loads(line) for line in lines]
                self.assertEqual([r["kind"] for r in records], ["tool_call", "guard_denial"])
                for rec in records:
                    self.assertEqual(set(rec), FIELDS)
                    self.assertEqual(rec["tenant_id"], "t1")
                    self.assertEqual(rec["run_id"], "r1")
                self.assertEqual(records[1]["data"]["rule"], "G3")


class TesterEdgeCaseTests(unittest.TestCase):
    """Edge cases implied by the scenarios (added by the tester, XAIOS-12)."""

    def test_build_g5_product_mcp_denial_writes_no_spool(self):
        """The most common build-mode denial (G5, product MCP call) is still denied, not spooled."""
        for label, mode in (("unset", UNSET), ("build", "build"), ("dev", "dev"), ("empty", "")):
            with self.subTest(mode=label), make_project() as proj:
                code, _, err = run_hook(GUARD, proj, TRACE_TRACKER, mode=mode, extra_env={"AIOS_TENANT": "t1"})
                self.assertEqual(code, 2, err)
                self.assertIn("DENIED by control G5", err)
                self.assertFalse((Path(proj) / "var").exists())

    def test_build_agent_delegation_trace_writes_no_spool(self):
        """posttool_trace.py also tracks Agent delegations; in build mode that writes nothing."""
        payload = {"tool_name": "Agent", "tool_input": {"subagent_type": "tester"}, "tool_response": {}}
        with make_project() as proj:
            code, _, err = run_hook(TRACE, proj, payload, mode="build")
            self.assertEqual(code, 0, err)
            self.assertFalse((Path(proj) / "var").exists())

    def test_runtime_guard_still_fails_closed_on_internal_error(self):
        """The spool change must not route around the runtime fail-closed path (G0)."""
        env = {"AIOS_RUN_ID": "r1", "AIOS_TENANT": "t1"}
        bad = {"tool_name": "Read", "tool_input": ["not", "a", "dict"]}
        for mode in ("runtime", "assurance"):
            with self.subTest(mode=mode), make_project() as proj:
                code, _, err = run_hook(GUARD, proj, bad, mode=mode, extra_env=env)
                self.assertEqual(code, 2)
                self.assertIn("DENIED by control G0", err)

    def test_runtime_spool_appends_across_calls(self):
        """Runtime spool is append-only per run: a second denial adds a line, never truncates."""
        env = {"AIOS_RUN_ID": "r1", "AIOS_TENANT": "t1"}
        with make_project() as proj:
            for _ in range(2):
                code, _, err = run_hook(GUARD, proj, DENY_BASH, mode="runtime", extra_env=env)
                self.assertEqual(code, 2, err)
            path = Path(proj) / "var" / "t1" / "spool" / "r1.jsonl"
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertTrue(all(json.loads(line)["kind"] == "guard_denial" for line in lines))


if __name__ == "__main__":
    unittest.main()
