"""Tests for pretool_guard rule G5 (development mode denies product MCP calls) and a
regression table pinning the exit code and rule code of G0-G4.

Every test runs the hook as a subprocess with a temporary CLAUDE_PROJECT_DIR that holds
a copy of config/agents/roster.yaml. Nothing is written under the real repository.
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
ROSTER = REPO / "config" / "agents" / "roster.yaml"
UNSET = object()


def run_guard(mode, payload):
    """Return (exit_code, stdout, stderr). payload is a dict or a raw string."""
    with tempfile.TemporaryDirectory() as proj:
        cfg = Path(proj) / "config" / "agents"
        cfg.mkdir(parents=True)
        shutil.copy(ROSTER, cfg / "roster.yaml")
        env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
        env["CLAUDE_PROJECT_DIR"] = proj
        if mode is not UNSET:
            env["AIOS_MODE"] = mode
        data = payload if isinstance(payload, str) else json.dumps(payload)
        r = subprocess.run(
            [sys.executable, "-I", str(GUARD)], input=data, capture_output=True, text=True, env=env, timeout=60
        )
        return r.returncode, r.stdout, r.stderr


def gw(actor="o2c-sales", action="message.send", tool="mcp__gateway__simulate_action", agent="o2c-sales"):
    p = {"tool_name": tool, "tool_input": {"actor": actor, "action_type": action}}
    if agent:
        p["agent_type"] = agent
    return p


class G5Tests(unittest.TestCase):
    def assert_g5(self, mode, tool):
        code, _, err = run_guard(mode, {"tool_name": tool, "tool_input": {}})
        self.assertEqual(code, 2, err)
        self.assertIn("G5", err)
        self.assertIn(tool, err)
        self.assertIn("Development agents (SDLC) cannot call product services", err)
        self.assertIn("This is a control, not an error to work around", err)

    def test_build_denies_four_product_servers(self):
        for tool in (
            "mcp__tracker__get_case",
            "mcp__erp__query",
            "mcp__gateway__simulate_action",
            "mcp__evidence__append_review",
        ):
            with self.subTest(tool=tool):
                self.assert_g5("build", tool)

    def test_unset_empty_and_unknown_modes_denied(self):
        for label, mode in (("unset", UNSET), ("empty", ""), ("dev", "dev"), ("Runtime", "Runtime")):
            with self.subTest(mode=label):
                self.assert_g5(mode, "mcp__gateway__submit_action")

    def test_build_denial_with_actor_still_g5(self):
        code, _, err = run_guard("build", gw())
        self.assertEqual(code, 2)
        self.assertIn("G5", err)

    def test_build_non_product_tools_pass(self):
        cases = {
            "Bash": {"tool_name": "Bash", "tool_input": {"command": "ls"}},
            "Read": {"tool_name": "Read", "tool_input": {"file_path": "README.md"}},
            "Write": {"tool_name": "Write", "tool_input": {"file_path": "src/ok.txt", "content": "x"}},
            "claude-artifacts": {"tool_name": "mcp__claude-artifacts__x", "tool_input": {}},
            "similar-name": {"tool_name": "mcp__tracker-extra__x", "tool_input": {}},
        }
        for name, payload in cases.items():
            with self.subTest(tool=name):
                code, out, err = run_guard("build", payload)
                self.assertEqual(code, 0, err)
                self.assertEqual(err, "")
                self.assertEqual(out, "")

    def test_runtime_and_assurance_not_affected_by_g5(self):
        for mode in ("runtime", "assurance"):
            with self.subTest(mode=mode):
                code, out, err = run_guard(mode, gw())
                self.assertEqual(code, 0, err)
                self.assertEqual(out, "")
                self.assertEqual(err, "")
                self.assertNotIn("G5", err)


class RegressionTests(unittest.TestCase):
    """Pinned against the guard before G5 was added (exit code, rule code)."""

    def test_g0_g4_unchanged(self):
        table = [
            ("runtime Bash", "runtime", {"tool_name": "Bash", "tool_input": {"command": "ls"}, "agent_type": "o2c-sales"}, 2, "G3"),
            ("runtime non-AIOS MCP", "runtime", {"tool_name": "mcp__claude-artifacts__x", "tool_input": {}, "agent_type": "o2c-sales"}, 2, "G3"),
            ("runtime MCP without agent_type", "runtime", gw(agent=None), 2, "G1"),
            ("actor != agent_type", "runtime", gw(actor="o2c-credit", action="credit.decide"), 2, "G1"),
            ("action not in roster", "runtime", gw(action="credit.decide"), 2, "G2"),
            (
                "non-verifier append_review",
                "runtime",
                {"tool_name": "mcp__evidence__append_review", "tool_input": {"actor": "o2c-sales"}, "agent_type": "o2c-sales"},
                2,
                "G2",
            ),
            ("build write var/", "build", {"tool_name": "Write", "tool_input": {"file_path": "var/x.json"}}, 2, "G4"),
            # Observed on the unchanged guard: runtime writes are stopped earlier by G3.
            ("runtime write config/", "runtime", {"tool_name": "Edit", "tool_input": {"file_path": "config/x.yaml"}, "agent_type": "o2c-sales"}, 2, "G3"),
            ("read .env", "build", {"tool_name": "Read", "tool_input": {"file_path": ".env"}}, 2, "G4"),
            ("unparseable input in runtime", "runtime", "not json{", 2, "G0"),
            ("valid runtime call", "runtime", gw(), 0, None),
            ("valid assurance call", "assurance", gw(), 0, None),
        ]
        for name, mode, payload, want_code, want_rule in table:
            with self.subTest(case=name):
                code, _, err = run_guard(mode, payload)
                self.assertEqual(code, want_code, err)
                if want_rule:
                    self.assertIn(f"DENIED by control {want_rule}:", err)
                else:
                    self.assertEqual(err, "")


if __name__ == "__main__":
    unittest.main()
