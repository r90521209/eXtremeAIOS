"""Tests for XAIOS-10: the PreToolUse hook command fails closed when the guard cannot run.

The hook command is read from .claude/settings.json (never copied into this file) and run
through an absolute-path POSIX shell, the way Claude Code runs it: `sh`/`bash` on Linux,
Git Bash on Windows (WSL's System32\\bash.exe is never used; the Windows cases are skipped
when Git Bash cannot be found). Every case uses a temporary project directory holding a
copy of the hook scripts and the roster, so nothing is written under the repository's var/.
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
SETTINGS = REPO / ".claude" / "settings.json"
HOOKS = REPO / ".claude" / "hooks"
ROSTER = REPO / "config" / "agents" / "roster.yaml"
GUARD_NAME = "pretool_guard.py"
UNSET = object()

ALLOW_READ = {"tool_name": "Read", "tool_input": {"file_path": "README.md"}}
DENY_WRITE_VAR = {"tool_name": "Write", "tool_input": {"file_path": "var/x.json", "content": "{}"}}
RUNTIME_ENV = {"AIOS_RUN_ID": "r-xaios10", "AIOS_TENANT": "t-xaios10"}


def hook_command(event: str) -> str:
    settings = json.loads(SETTINGS.read_text(encoding="utf-8"))
    entries = settings["hooks"][event]
    if event == "PreToolUse":
        # other PreToolUse hooks may sit next to the guard (XAIOS-132 lead inbox): pick the guard's entry, which must stay the FIRST one
        guard = [e for e in entries if GUARD_NAME in json.dumps(e)]
        assert len(guard) == 1, "exactly one PreToolUse entry must run %s" % GUARD_NAME
        assert entries[0] is guard[0], "the guard must be the first PreToolUse entry"
        entry = guard[0]
    else:
        (entry,) = entries
    (hook,) = entry["hooks"]
    return hook["command"]


def find_shells() -> list:
    """Absolute paths of the POSIX shells to run the hook command with."""
    if os.name != "nt":
        found = []
        for name in ("sh", "bash"):
            path = shutil.which(name)
            if path:
                found.append(os.path.abspath(path))
        return found
    git = shutil.which("git")
    if not git:
        return []
    system32 = os.path.normcase(os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32"))
    start = Path(git).resolve().parent
    for base in [start] + list(start.parents)[:3]:
        for rel in (("usr", "bin", "bash.exe"), ("usr", "bin", "sh.exe"), ("bin", "bash.exe")):
            cand = base.joinpath(*rel)
            if cand.is_file() and not os.path.normcase(str(cand)).startswith(system32):
                return [str(cand)]
    return []


def python3_dir():
    """A directory holding a real `python3` executable, or None."""
    names = ("python3.exe",) if os.name == "nt" else ("python3",)
    candidates = [os.path.dirname(sys.executable)]
    which = shutil.which("python3")
    if which:
        candidates.append(os.path.dirname(which))
    for d in candidates:
        if any(os.path.isfile(os.path.join(d, n)) for n in names):
            return d
    return None


SHELLS = find_shells()
PY3_DIR = python3_dir()


def make_project() -> tempfile.TemporaryDirectory:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    (root / ".claude" / "hooks").mkdir(parents=True)
    for f in HOOKS.glob("*.py"):
        shutil.copy(f, root / ".claude" / "hooks" / f.name)
    (root / "config" / "agents").mkdir(parents=True)
    shutil.copy(ROSTER, root / "config" / "agents" / "roster.yaml")
    return tmp


def base_env(proj, mode=UNSET, extra=None, path=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    env["CLAUDE_PROJECT_DIR"] = Path(proj).as_posix()
    if mode is not UNSET:
        env["AIOS_MODE"] = mode
    env.update(extra or {})
    if path is not None:
        env["PATH"] = path
    return env


def run_shell(shell, command, env, payload):
    r = subprocess.run(
        [shell, "-c", command], input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=60
    )
    return r.returncode, r.stdout, r.stderr


def run_guard_direct(proj, env, payload):
    """Run the guard without the shell wrapper: the reference result the wrapper must not change."""
    r = subprocess.run(
        [sys.executable, str(Path(proj) / ".claude" / "hooks" / GUARD_NAME)],
        input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=60,
    )
    return r.returncode, r.stdout, r.stderr


@unittest.skipUnless(SHELLS, "no POSIX shell found (on Windows: Git Bash not found next to git)")
class PreToolUseFailClosedTests(unittest.TestCase):
    def setUp(self):
        self.command = hook_command("PreToolUse")

    def test_scenario_python3_missing_denies_with_exit_2(self):
        """Scenario: python3 不存在時,守衛 hook 指令以結束碼 2 拒絕."""
        for shell in SHELLS:
            with self.subTest(shell=shell), make_project() as proj, tempfile.TemporaryDirectory() as empty:
                env = base_env(proj, path=empty)
                code, _, err = run_shell(shell, self.command, env, ALLOW_READ)
                self.assertEqual(code, 2, err)
                self.assertNotEqual(err.strip(), "")

    @unittest.skipUnless(PY3_DIR, "no real python3 executable found")
    def test_scenario_guard_import_failure_denies_with_exit_2(self):
        """Scenario: python3 可以啟動但守衛腳本在進入 main 之前就失敗時,同樣以結束碼 2 拒絕."""
        for shell in SHELLS:
            with self.subTest(shell=shell), make_project() as proj:
                lib = Path(proj) / ".claude" / "hooks" / "aios_hooklib.py"
                lib.write_text('raise RuntimeError("XAIOS-10 simulated import failure")\n', encoding="utf-8")
                env = base_env(proj, path=PY3_DIR + os.pathsep + os.environ.get("PATH", ""))
                code, _, err = run_shell(shell, self.command, env, ALLOW_READ)
                self.assertEqual(code, 2, err)

    @unittest.skipUnless(PY3_DIR, "no real python3 executable found")
    def test_scenario_outline_decisions_unchanged_when_python3_works(self):
        """Scenario Outline: python3 正常時,守衛的放行與拒絕決定不變."""
        modes = (("unset", UNSET, None, "G4"), ("build", "build", None, "G4"), ("runtime", "runtime", RUNTIME_ENV, "G3"))
        for shell in SHELLS:
            for label, mode, extra, deny_rule in modes:
                with self.subTest(shell=shell, mode=label), make_project() as proj:
                    env = base_env(proj, mode, extra, path=PY3_DIR + os.pathsep + os.environ.get("PATH", ""))

                    code, out, err = run_shell(shell, self.command, env, ALLOW_READ)
                    self.assertEqual(code, 0, err)
                    self.assertEqual(err, "")
                    self.assertEqual((code, out, err), run_guard_direct(proj, env, ALLOW_READ))

                    code, out, err = run_shell(shell, self.command, env, DENY_WRITE_VAR)
                    self.assertEqual(code, 2, err)
                    self.assertIn("DENIED by control %s" % deny_rule, err)
                    self.assertTrue(err.startswith("DENIED by control "), err)
                    # nothing added by the shell: identical to running the guard directly
                    self.assertEqual((code, out, err), run_guard_direct(proj, env, DENY_WRITE_VAR))


class PostToolUseCommandTests(unittest.TestCase):
    def test_scenario_posttool_command_unchanged(self):
        """Scenario: PostToolUse 追蹤 hook 的指令不變."""
        self.assertEqual(
            hook_command("PostToolUse"), 'python3 "${CLAUDE_PROJECT_DIR}/.claude/hooks/posttool_trace.py"'
        )


if __name__ == "__main__":
    unittest.main()
