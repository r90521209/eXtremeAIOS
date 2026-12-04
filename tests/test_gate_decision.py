import json, os, shutil, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "gate_decision.py")

PROFILE = ("jira:\n  site: https://acme.atlassian.net\n  issue_types: {Story: 故事, Task: 任務}\n"
           "  states: {Ready: 已準備就緒, \"In Progress\": 進行中}\n"          # flow mappings, as in real project profiles
           "supervisors:\n  - boss\n  - lead2\n  - lead3\n")
GATES = """defaults:
  min_approvals: 1
gates:
  G1:
    mode: manual
  G2:
    mode: manual
    min_approvals: 2
  G1b:
    mode: manual
    approvers: [lead2]
  GA:
    mode: auto
    hold_minutes: 30
  GB:
    mode: auto
"""
REPORT = {"id": "1", "author": "Bot", "authorId": "bot", "created": "2026-01-01T10:00:00.000+0000",
          "text": "[GATE REPORT G1] T-1\nplease comment GATE APPROVED or GATE REJECTED: reason"}


def c(i, who, text, t="2026-01-01T11:00:00.000+0000"):
    return {"id": str(i), "author": who, "authorId": who, "created": t, "text": text}


class GateDecisionTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="gdtest-")
        self.addCleanup(shutil.rmtree, self.d, True)
        os.makedirs(os.path.join(self.d, "config"))
        self.w("project-profile.yaml", PROFILE)
        self.w("config/gates.yaml", GATES)

    def w(self, rel, text):
        with open(os.path.join(self.d, rel), "w", encoding="utf-8") as f:
            f.write(text)

    def run_gate(self, gate, comments, now=None):
        env = dict(os.environ)
        env.pop("SDLC_NOW", None)
        if now:
            env["SDLC_NOW"] = str(now)
        r = subprocess.run([sys.executable, "-I", SCRIPT, gate, "--repo", self.d],
                           input=json.dumps({"key": "T-1", "comments": comments}), capture_output=True, text=True, env=env)
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_no_report_yet(self):
        self.assertEqual(self.run_gate("G1", [c(2, "boss", "GATE APPROVED")])["decision"], "no-report")

    def test_report_text_itself_is_not_a_decision(self):
        r = self.run_gate("G1", [REPORT])
        self.assertEqual((r["decision"], r["need_more"]), ("pending", 1))

    def test_single_approver_enough_with_default_quorum(self):
        r = self.run_gate("G1", [REPORT, c(2, "lead2", "GATE APPROVED looks good")])
        self.assertEqual(r["decision"], "approved")

    def test_non_approver_ignored_and_agent_prefix_ignored(self):
        r = self.run_gate("G1", [REPORT, c(2, "stranger", "GATE APPROVED"), c(3, "boss", "[m1/orch-1] GATE APPROVED")])
        self.assertEqual(r["decision"], "pending")
        self.assertEqual([x["by"] for x in r["ignored"]], ["stranger"])

    def test_any_reject_vetoes_even_after_approvals(self):
        r = self.run_gate("G2", [dict(REPORT, text="[GATE REPORT G2] T-1"), c(2, "boss", "GATE APPROVED"),
                                 c(3, "lead2", "GATE REJECTED: missing rollback")])
        self.assertEqual(r["decision"], "rejected")
        self.assertIn("missing rollback", r["reason"])

    def test_quorum_two_distinct_people(self):
        rep = dict(REPORT, text="[GATE REPORT G2] T-1")
        r = self.run_gate("G2", [rep, c(2, "boss", "GATE APPROVED"), c(3, "boss", "GATE APPROVED again")])
        self.assertEqual((r["decision"], r["need_more"]), ("pending", 1))      # same person twice counts once
        r = self.run_gate("G2", [rep, c(2, "boss", "GATE APPROVED"), c(3, "lead3", "GATE APPROVED")])
        self.assertEqual(r["decision"], "approved")

    def test_only_comments_after_latest_report_count(self):
        old = c(2, "boss", "GATE APPROVED")
        new_report = dict(REPORT, id="3", text="[GATE REPORT G1] T-1 (revised)")
        r = self.run_gate("G1", [REPORT, old, new_report])
        self.assertEqual(r["decision"], "pending")
        r = self.run_gate("G1", [REPORT, old, new_report, c(4, "lead2", "GATE APPROVED")])
        self.assertEqual(r["decision"], "approved")

    def test_per_gate_approver_override(self):
        rep = dict(REPORT, text="[GATE REPORT G1b] T-1")
        self.assertEqual(self.run_gate("G1b", [rep, c(2, "boss", "GATE APPROVED")])["decision"], "pending")  # boss not allowed here
        self.assertEqual(self.run_gate("G1b", [rep, c(2, "lead2", "GATE APPROVED")])["decision"], "approved")

    def test_markdown_decorated_and_word_boundary(self):
        self.assertEqual(self.run_gate("G1", [REPORT, c(2, "boss", "**GATE APPROVED**")])["decision"], "approved")
        self.assertEqual(self.run_gate("G1", [REPORT, c(2, "boss", "GATE APPROVEDLY nope")])["decision"], "pending")

    def test_auto_without_hold(self):
        rep = dict(REPORT, text="[GATE REPORT GB] T-1")
        self.assertEqual(self.run_gate("GB", [rep])["decision"], "auto-ok")

    def test_auto_with_hold_window_and_hold_conversion(self):
        rep = dict(REPORT, text="[GATE REPORT GA] T-1", created="2026-01-01T10:00:00.000+0000")
        t0 = 1767261600  # 2026-01-01T10:00:00Z
        self.assertEqual(self.run_gate("GA", [rep], now=t0 + 10 * 60)["decision"], "auto-hold-window")
        self.assertEqual(self.run_gate("GA", [rep], now=t0 + 31 * 60)["decision"], "auto-ok")
        held = [rep, c(2, "boss", "GATE HOLD wait for infra")]
        r = self.run_gate("GA", held, now=t0 + 10 * 60)
        self.assertEqual(r["decision"], "pending")                    # converted to manual
        self.assertEqual(self.run_gate("GA", held + [c(3, "boss", "GATE APPROVED")], now=t0 + 40 * 60)["decision"], "approved")
        # a hold from a non-approver changes nothing
        self.assertEqual(self.run_gate("GA", [rep, c(2, "nobody", "GATE HOLD")], now=t0 + 31 * 60)["decision"], "auto-ok")

    def test_legacy_project_without_supervisors(self):
        self.w("project-profile.yaml", "project:\n  name: x\n")
        r = self.run_gate("G1", [REPORT, c(2, "human", "GATE APPROVED")])
        self.assertEqual(r["decision"], "approved")
        self.assertTrue(r["warnings"])
        r = self.run_gate("G1", [REPORT, c(2, "human", "[orch] GATE APPROVED")])
        self.assertEqual(r["decision"], "pending")

    def test_unknown_gate_and_bad_input(self):
        r = subprocess.run([sys.executable, "-I", SCRIPT, "NOPE", "--repo", self.d], input="{}", capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        r = subprocess.run([sys.executable, "-I", SCRIPT, "G1", "--repo", self.d], input="not json", capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)


if __name__ == "__main__":
    unittest.main()
