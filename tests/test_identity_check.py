"""identity_check.py: solo mode skips everything; multi mode refuses wrong accounts / bad quorum / agent==supervisor."""
import json, os, shutil, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "identity_check.py")

FAKE_JIRA = '''
import json, os, sys
a = sys.argv[1:]
if a == ["--version"]:
    print("jira.py " + os.environ.get("FAKE_JIRA_VERSION", "1.2.2"))
elif a == ["whoami"]:
    if os.environ.get("FAKE_JIRA_FAIL"):
        sys.stderr.write("HTTP 401"); sys.exit(1)
    print(json.dumps({"site": os.environ.get("FAKE_JIRA_SITE", "https://acme.atlassian.net"),
                      "displayName": os.environ.get("FAKE_JIRA_NAME", "M1 Bot"),
                      "accountId": os.environ.get("FAKE_JIRA_ID", "acc-m1"), "active": True}))
'''
FAKE_GH = '''
import os, sys
print(os.environ.get("FAKE_GH_LOGIN", "shared-gh"))
'''

PROFILE = """project:
  name: demo
jira:
  site: https://acme.atlassian.net
github:
  account: shared-gh
supervisors:
  - acc-boss
  - acc-lead2
"""
AGENTS = """agents:
  - id: m1
    jira_account_id: acc-m1
  - id: m2
    jira_account_id: acc-m2
  - id: m3
    jira_account_id: acc-m3
"""
GATES = """defaults:
  min_approvals: 1
gates:
  G1:
    mode: manual
  G2:
    mode: manual
    approvers: [acc-boss]
"""


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="idtest-")
        self.addCleanup(shutil.rmtree, self.d, True)
        os.makedirs(os.path.join(self.d, "config"))
        self.tools = os.path.join(self.d, "_tools")
        os.makedirs(self.tools)
        for n, src in (("jira.py", FAKE_JIRA), ("gh.py", FAKE_GH)):
            with open(os.path.join(self.tools, n), "w") as f:
                f.write(src)
        self.write("project-profile.yaml", PROFILE)
        self.write("config/agents.yaml", AGENTS)
        self.write("config/gates.yaml", GATES)

    def write(self, rel, text):
        with open(os.path.join(self.d, rel), "w", encoding="utf-8") as f:
            f.write(text)

    def run_check(self, machine="m1", **env):
        e = dict(os.environ)
        for k in [k for k in e if k.startswith("FAKE_") or k == "SDLC_MACHINE_ID"]:
            del e[k]
        e.update({k: str(v) for k, v in env.items()})
        argv = [sys.executable, "-I", SCRIPT, "--repo", self.d,
                "--jira-cmd", '"%s" "%s"' % (sys.executable, os.path.join(self.tools, "jira.py")),
                "--gh-cmd", '"%s" "%s"' % (sys.executable, os.path.join(self.tools, "gh.py"))]
        if machine:
            argv += ["--machine", machine]
        r = subprocess.run(argv, capture_output=True, text=True, env=e)
        return r.returncode, json.loads(r.stdout.strip().splitlines()[-1])

    def assertErr(self, res, needle):
        code, j = res
        self.assertEqual(code, 1, j)
        self.assertTrue(any(needle in x for x in j["errors"]), "%r not in %s" % (needle, j["errors"]))

    def test_solo_when_no_agents_file(self):
        os.remove(os.path.join(self.d, "config", "agents.yaml"))
        code, j = self.run_check(machine=None, FAKE_JIRA_FAIL=1, FAKE_GH_LOGIN="someone-else")
        self.assertEqual((code, j["mode"], j["ok"]), (0, "solo", True))   # nothing is checked, even broken tools

    def test_multi_ok(self):
        code, j = self.run_check("m1", FAKE_JIRA_ID="acc-m1")
        self.assertEqual((code, j["mode"], j["errors"]), (0, "multi", []))
        self.assertEqual(j["info"]["github_login"], "shared-gh")

    def test_wrong_machines_jira_account(self):
        self.assertErr(self.run_check("m1", FAKE_JIRA_ID="acc-m2", FAKE_JIRA_NAME="M2 Bot"), "machine 'm2'")
        self.assertErr(self.run_check("m1", FAKE_JIRA_ID="acc-nobody"), "not registered at all")

    def test_human_account_logged_in_is_refused_too(self):
        self.assertErr(self.run_check("m1", FAKE_JIRA_ID="acc-boss"), "WRONG JIRA ACCOUNT")

    def test_site_and_github_mismatch(self):
        self.assertErr(self.run_check("m1", FAKE_JIRA_SITE="https://other.atlassian.net"), "site mismatch")
        self.assertErr(self.run_check("m1", FAKE_GH_LOGIN="personal-acct"), "GitHub account mismatch")
        self.assertEqual(self.run_check("m1", FAKE_JIRA_SITE="https://ACME.atlassian.net/")[0], 0)  # case / slash tolerant

    def test_machine_missing_or_unregistered(self):
        self.assertErr(self.run_check(None), "no machine id")
        self.assertErr(self.run_check("m9"), "not registered")
        self.assertEqual(self.run_check(None, SDLC_MACHINE_ID="m1")[0], 0)   # env var works

    def test_old_or_broken_jira_skill(self):
        self.assertErr(self.run_check("m1", FAKE_JIRA_VERSION="1.1.1"), "too old")
        self.assertErr(self.run_check("m1", FAKE_JIRA_VERSION="1.2.1"), "too old")   # 1.2.1 lacks the duplicate-field guard and get --history
        self.assertErr(self.run_check("m1", FAKE_JIRA_FAIL=1), "whoami")

    def test_agent_account_in_supervisors_refused(self):
        self.write("config/agents.yaml", AGENTS.replace("acc-m3", "acc-boss"))
        self.assertErr(self.run_check("m1"), "could approve its own gates")

    def test_shared_jira_account_rules(self):
        shared = AGENTS.replace("acc-m2", "acc-m1")
        self.write("config/agents.yaml", shared)
        self.assertErr(self.run_check("m1"), "same Jira account but not all declare")
        flagged = shared.replace("  - id: m1\n    jira_account_id: acc-m1", "  - id: m1\n    jira_account_id: acc-m1\n    shared_jira_account: true") \
                        .replace("  - id: m2\n    jira_account_id: acc-m1", "  - id: m2\n    jira_account_id: acc-m1\n    shared_jira_account: true")
        self.write("config/agents.yaml", flagged)
        code, j = self.run_check("m1")
        self.assertEqual(code, 0, j)
        self.assertTrue(any("share one Jira account" in w for w in j["warnings"]))

    def test_quorum_misconfig_refused_not_downgraded(self):
        self.write("config/gates.yaml", GATES.replace("min_approvals: 1", "min_approvals: 3"))
        self.assertErr(self.run_check("m1"), "could never pass")           # G1 inherits 2 supervisors
        self.write("config/gates.yaml", GATES.replace("approvers: [acc-boss]", "approvers: [acc-boss]\n    min_approvals: 2"))
        self.assertErr(self.run_check("m1"), "gate G2")                    # per-gate override: 2 > 1 approver
        self.write("config/project-profile.yaml" if False else "project-profile.yaml", PROFILE.replace("supervisors:\n  - acc-boss\n  - acc-lead2\n", "supervisors: []\n"))
        self.write("config/gates.yaml", GATES)
        self.assertErr(self.run_check("m1"), "supervisors")

    def test_unset_github_account_is_only_a_warning(self):
        self.write("project-profile.yaml", PROFILE.replace("account: shared-gh", "account: \"\""))
        code, j = self.run_check("m1", FAKE_GH_LOGIN="anything")
        self.assertEqual(code, 0, j)
        self.assertTrue(any("github.account is not set" in w for w in j["warnings"]))


if __name__ == "__main__":
    unittest.main()
