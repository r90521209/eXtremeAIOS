"""XAIOS-71: the guard denies every command-running tool in locked modes (one test per criterion).

Runs the hook as a subprocess with a temporary CLAUDE_PROJECT_DIR; nothing is written under the repository.
TaskStop only stops background tasks and cannot run commands, so it is deliberately not a shell tool.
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
SETTINGS = REPO / "config" / "runtime" / "settings.runtime.json"
SHELL_TOOLS = ("Bash", "BashOutput", "KillShell", "PowerShell", "Monitor")
UNSET = object()


def run_guard(mode, tool, agent_type="o2c-sales"):
    """Return (exit_code, stdout, stderr, spool_records)."""
    with tempfile.TemporaryDirectory() as proj:
        cfg = Path(proj) / "config" / "agents"
        cfg.mkdir(parents=True)
        shutil.copy(ROSTER, cfg / "roster.yaml")
        env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
        env["CLAUDE_PROJECT_DIR"] = proj
        if mode is not UNSET:
            env["AIOS_MODE"] = mode
        payload = {"tool_name": tool, "tool_input": {"command": "ls"}, "agent_type": agent_type}
        r = subprocess.run(
            [sys.executable, "-I", str(GUARD)], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=60, check=False
        )
        records = [
            json.loads(line)
            for f in (Path(proj) / "var").rglob("*.jsonl")
            for line in f.read_text(encoding="utf-8").splitlines()
        ]
        return r.returncode, r.stdout, r.stderr, records


class ShellToolsTests(unittest.TestCase):
    def test_runtime_and_assurance_deny_every_shell_tool_and_spool(self):
        for mode in ("runtime", "assurance"):
            for tool in SHELL_TOOLS:
                with self.subTest(mode=mode, tool=tool):
                    code, _, err, records = run_guard(mode, tool)
                    self.assertEqual(code, 2, err)
                    self.assertIn("DENIED by control G3", err)
                    self.assertEqual([r["kind"] for r in records], ["guard_denial"])

    def test_invalid_modes_deny_every_shell_tool_without_spool(self):
        for mode in ("Runtime", "", "dev"):
            for tool in SHELL_TOOLS:
                with self.subTest(mode=mode, tool=tool):
                    code, _, err, records = run_guard(mode, tool)
                    self.assertEqual(code, 2, err)
                    self.assertIn("DENIED by control G3", err)
                    self.assertIn(mode, err)
                    self.assertEqual(records, [])

    def test_build_mode_unchanged(self):
        for mode in (UNSET, "build"):
            for tool in ("PowerShell", "Monitor", "Bash"):
                with self.subTest(mode="unset" if mode is UNSET else mode, tool=tool):
                    self.assertEqual(run_guard(mode, tool)[:3], (0, "", ""))

    def test_other_tools_unaffected_and_taskstop_is_not_a_shell_tool(self):
        # Decision (XAIOS-71): TaskStop only stops background tasks, it cannot run commands.
        for tool in ("Read", "Grep", "TaskStop"):
            with self.subTest(tool=tool):
                self.assertNotIn("G3", run_guard("runtime", tool)[2])

    def test_runtime_settings_deny_every_shell_tool(self):
        perms = json.loads(SETTINGS.read_text(encoding="utf-8"))["permissions"]
        for tool in ("Bash", "PowerShell", "Monitor", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch",
                     "Read(./var/**)", "Read(./.env)", "Read(./.env.*)", "Read(./secrets/**)"):
            self.assertIn(tool, perms["deny"])
        self.assertFalse([a for a in perms["allow"] if a.split("(")[0] in ("Bash", "PowerShell", "Monitor")])
        self.assertEqual(perms["defaultMode"], "dontAsk")


if __name__ == "__main__":
    unittest.main()
