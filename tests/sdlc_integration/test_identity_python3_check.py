"""Tests for XAIOS-10: scripts/identity_check.py refuses to start when `python3` is not a real
interpreter >= 3.11, in solo and multi mode.

identity_check.py runs as a subprocess with sys.executable against a temporary repo; jira and
gh are replaced by stand-ins passed with --jira-cmd / --gh-cmd (as in tests/test_identity_check.py).
Fake `python3` stubs live in a temporary directory that is the only entry on PATH.
"""
from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = os.path.join(REPO, "scripts", "identity_check.py")

FAKE_JIRA = '''
import json, sys
a = sys.argv[1:]
if a == ["--version"]:
    print("jira.py 1.2.2")
elif a == ["whoami"]:
    print(json.dumps({"site": "https://acme.atlassian.net", "displayName": "M1 Bot", "accountId": "acc-m1", "active": True}))
'''
FAKE_GH = 'print("shared-gh")\n'
PROFILE = """project:
  name: demo
jira:
  site: https://acme.atlassian.net
github:
  account: shared-gh
supervisors:
  - acc-boss
"""
AGENTS = """agents:
  - id: m1
    jira_account_id: acc-m1
"""
GATES = """defaults:
  min_approvals: 1
gates:
  G1:
    mode: manual
"""

# name -> (POSIX sh body, Windows batch body)
STUBS = {
    "store_alias": (
        'echo "Python was not found; run without arguments to install from the Microsoft Store" >&2\nexit 9009\n',
        "@echo Python was not found; run without arguments to install from the Microsoft Store 1>&2\r\n@exit /b 9009\r\n",
    ),
    "too_old": ('echo "3.10.12"\nexit 0\n', "@echo 3.10.12\r\n@exit /b 0\r\n"),
}


def write_stub(directory, kind):
    sh_body, bat_body = STUBS[kind]
    if os.name == "nt":
        path = os.path.join(directory, "python3.bat")
        with open(path, "w", encoding="ascii", newline="") as f:
            f.write(bat_body)
    else:
        path = os.path.join(directory, "python3")
        with open(path, "w", encoding="ascii", newline="\n") as f:
            f.write("#!/bin/sh\n" + sh_body)
        os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


def stub_resolvable(directory):
    """True when the stub in `directory` resolves as `python3` and runs without a shell."""
    exe = shutil.which("python3", path=directory)
    if not exe:
        return False
    try:
        subprocess.run([exe, "-c", "pass"], capture_output=True, timeout=30)
    except OSError:
        return False
    return True


class IdentityPython3Tests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="idpy3-")
        self.addCleanup(shutil.rmtree, self.d, True)
        os.makedirs(os.path.join(self.d, "config"))
        self.tools = os.path.join(self.d, "_tools")
        os.makedirs(self.tools)
        for name, src in (("jira.py", FAKE_JIRA), ("gh.py", FAKE_GH)):
            with open(os.path.join(self.tools, name), "w", encoding="utf-8") as f:
                f.write(src)
        for rel, text in (("project-profile.yaml", PROFILE), ("config/agents.yaml", AGENTS), ("config/gates.yaml", GATES)):
            with open(os.path.join(self.d, rel), "w", encoding="utf-8") as f:
                f.write(text)

    def set_solo(self, solo):
        path = os.path.join(self.d, "config", "agents.yaml")
        if solo and os.path.exists(path):
            os.remove(path)

    def run_check(self, path=None):
        env = {k: v for k, v in os.environ.items() if k != "SDLC_MACHINE_ID"}
        if path is not None:
            env["PATH"] = path
        argv = [sys.executable, "-I", SCRIPT, "--repo", self.d, "--machine", "m1",
                "--jira-cmd", '"%s" "%s"' % (sys.executable, os.path.join(self.tools, "jira.py")),
                "--gh-cmd", '"%s" "%s"' % (sys.executable, os.path.join(self.tools, "gh.py"))]
        r = subprocess.run(argv, capture_output=True, text=True, env=env, timeout=120)
        return r.returncode, json.loads(r.stdout.strip().splitlines()[-1])

    def assert_python3_refused(self, res, detail):
        code, j = res
        self.assertEqual(code, 1, j)
        self.assertFalse(j["ok"], j)
        hits = [e for e in j["errors"] if "python3" in e and "README.md" in e]
        self.assertTrue(hits, j["errors"])
        msg = hits[0]
        for needle in ("App Execution Alias", "python3.exe", "Git Bash", detail):
            self.assertIn(needle, msg)

    def test_scenario_real_python3_passes(self):
        """Scenario: 啟動檢查在 python3 是真的直譯器時通過."""
        if not shutil.which("python3"):
            self.skipTest("no python3 on PATH in this environment")
        for solo in (False, True):
            with self.subTest(solo=solo):
                self.set_solo(solo)
                code, j = self.run_check()
                self.assertEqual(code, 0, j)
                self.assertEqual(j["mode"], "solo" if solo else "multi")
                self.assertFalse([e for e in j["errors"] if "python3" in e], j["errors"])

    def check_refused_all_modes(self, path, detail):
        for solo in (False, True):
            with self.subTest(solo=solo):
                self.set_solo(solo)
                self.assert_python3_refused(self.run_check(path), detail)

    def test_scenario_outline_python3_missing(self):
        """Scenario Outline: python3 不存在."""
        with tempfile.TemporaryDirectory() as empty:
            self.check_refused_all_modes(empty, "not found on PATH")

    def test_scenario_outline_store_alias_stub(self):
        """Scenario Outline: 印出 "Python was not found" 並以非 0 結束的替身."""
        with tempfile.TemporaryDirectory() as bindir:
            write_stub(bindir, "store_alias")
            if not stub_resolvable(bindir):
                self.skipTest("a python3 stub cannot be made resolvable without a shell on this platform")
            self.check_refused_all_modes(bindir, "Python was not found")

    def test_scenario_outline_version_below_311(self):
        """Scenario Outline: 版本低於 3.11 的替身."""
        with tempfile.TemporaryDirectory() as bindir:
            write_stub(bindir, "too_old")
            if not stub_resolvable(bindir):
                self.skipTest("a python3 stub cannot be made resolvable without a shell on this platform")
            self.check_refused_all_modes(bindir, "3.10.12")


if __name__ == "__main__":
    unittest.main()
