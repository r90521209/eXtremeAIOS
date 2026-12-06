"""Integration checks for the SDLC framework living next to the x3 runtime agents.

scripts/validate_config.py must (1) accept the six SDLC development agents without a roster
entry, (2) refuse them if they could reach the product, (3) refuse them in the runtime
roster, and (4) still refuse any other agent file that is not in the roster.

Each test copies the files the validator reads into a temporary directory, changes the copy
and runs the real script there. Nothing in the repository is modified. Standard library
unittest only (no pytest); PyYAML comes from requirements.txt.
Run:  python3 -I -m unittest discover -s tests/sdlc_integration
"""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
SDLC_AGENTS = ("architect", "developer", "reporter", "requirements-analyst", "reviewer", "tester")


def run_validator(root: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", str(root / "scripts" / "validate_config.py")],
        cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )


class SdlcAgentValidation(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()
        for name in ("config", "contracts", ".claude", "assurance"):
            shutil.copytree(REPO / name, self.root / name)
        shutil.copy(REPO / ".mcp.json", self.root / ".mcp.json")
        shutil.copytree(REPO / "services", self.root / "services", ignore=shutil.ignore_patterns("__pycache__"))
        (self.root / "scripts").mkdir()
        shutil.copy(REPO / "scripts" / "validate_config.py", self.root / "scripts" / "validate_config.py")

    def agent_file(self, name: str) -> Path:
        return self.root / ".claude" / "agents" / f"{name}.md"

    def rewrite_frontmatter_line(self, name: str, old: str, new: str) -> None:
        path = self.agent_file(name)
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="\n")

    def test_compliant_sdlc_agents_pass(self):
        for name in SDLC_AGENTS:
            self.assertTrue(self.agent_file(name).exists(), name)
        result = run_validator(self.root)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("not in the roster", result.stdout)

    def test_sdlc_agent_with_product_access_is_rejected(self):
        cases = {
            "mcp tool": ("tools: Read, Grep, Glob", "tools: Read, Grep, Glob, mcp__gateway__get_action"),
            "spawn": ("tools: Read, Grep, Glob", "tools: Read, Grep, Glob, Agent(developer)"),
            "inherit all": ("tools: Read, Grep, Glob", "tools: '*'"),
            "own mcp server": ("model: sonnet", "model: sonnet\nmcpServers: {x: {command: python3}}"),
            "own hooks": ("model: sonnet", "model: sonnet\nhooks: {}"),
        }
        for label, (old, new) in cases.items():
            with self.subTest(label):
                shutil.copy(REPO / ".claude" / "agents" / "reviewer.md", self.agent_file("reviewer"))
                self.rewrite_frontmatter_line("reviewer", old, new)
                result = run_validator(self.root)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn(".claude/agents/reviewer.md: SDLC agent", result.stdout)

    def test_sdlc_agent_in_runtime_roster_is_rejected(self):
        path = self.root / "config" / "agents" / "roster.yaml"
        roster = yaml.safe_load(path.read_text(encoding="utf-8"))
        entry = dict(roster["orchestrators"][0], id="reviewer")
        roster["orchestrators"].append(entry)
        path.write_text(yaml.safe_dump(roster, sort_keys=False), encoding="utf-8", newline="\n")
        result = run_validator(self.root)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("SDLC development agent and must not be in the runtime roster", result.stdout)

    def test_unregistered_non_sdlc_agent_is_still_rejected(self):
        self.agent_file("stranger").write_text(
            "---\nname: stranger\ndescription: not registered anywhere\ntools: Read\n---\nbody\n",
            encoding="utf-8", newline="\n")
        result = run_validator(self.root)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(".claude/agents/stranger.md: agent is not in the roster", result.stdout)


if __name__ == "__main__":
    unittest.main()
