"""audit.py finds the violations seen in the first two-machine run, from fake Jira/GitHub data, and is quiet when everything is clean."""
import json, os, shutil, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "audit.py")

FAKE_JIRA = r'''
import json, os, sys
d = json.load(open(os.environ["FAKE_DATA"], encoding="utf-8"))
a = sys.argv[1:]
if a[0] == "search":
    print(json.dumps([{"key": k} for k in d["tickets"]]))
elif a[0] == "get":
    print(json.dumps(d["tickets"][a[1]]))
'''
FAKE_GH = r'''
import json, os, sys
d = json.load(open(os.environ["FAKE_DATA"], encoding="utf-8"))
a = sys.argv[1:]
if a[:2] == ["repo", "view"]:
    print("acme/proj")
elif a[:2] == ["pr", "list"]:
    print(json.dumps(d["prs"]))
elif a[0] == "api" and "check-runs" in a[1]:
    sha = a[1].split("/commits/")[1].split("/")[0]
    print(json.dumps({"check_runs": d["checks"].get(sha, [])}))
elif a[0] == "api" and "/commits/" in a[1]:
    print(d["messages"].get(a[1].split("/commits/")[1], ""))
else:
    sys.exit("unexpected gh call %r" % (a,))
'''
M1, M2, BOSS = "acc-m1", "acc-m2", "acc-boss"


def ticket(history=(), comments=()):
    return {"key": "T", "history": list(history), "comments": list(comments)}


def change(at, by, field="description", frm=100, to=0):
    return {"at": at, "by": by, "byName": by, "changes": [{"field": field, "from": "", "to": "", "from_len": frm, "to_len": to}]}


def ev(ts, event, machine):
    return json.dumps({"ts": ts, "event": event, "ticket": "T-1", "machine": machine, "session": "s", "agent": machine + "/s", "data": {}})


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="audittest-")
        self.addCleanup(shutil.rmtree, self.d, True)
        os.makedirs(os.path.join(self.d, "config"))
        os.makedirs(os.path.join(self.d, "metrics", "events"))
        os.makedirs(os.path.join(self.d, "docs", "design"))
        for n, src in (("jira.py", FAKE_JIRA), ("gh.py", FAKE_GH)):
            with open(os.path.join(self.d, n), "w") as f:
                f.write(src)
        self.w("project-profile.yaml", "project:\n  jira_key: T\nsupervisors:\n  - acc-boss\n")
        self.w("config/agents.yaml", "agents:\n  - id: m1\n    jira_account_id: acc-m1\n  - id: m2\n    jira_account_id: acc-m2\n")
        self.w("config/gates.yaml", "defaults:\n  min_approvals: 1\ngates:\n  G1:\n    mode: manual\n")
        self.data = {"tickets": {"T-1": ticket()}, "prs": [], "checks": {}, "messages": {}}

    def w(self, rel, text):
        os.makedirs(os.path.dirname(os.path.join(self.d, rel)), exist_ok=True)
        with open(os.path.join(self.d, rel), "w", encoding="utf-8") as f:
            f.write(text)

    def audit(self, *extra):
        with open(os.path.join(self.d, "data.json"), "w", encoding="utf-8") as f:
            json.dump(self.data, f)
        env = dict(os.environ, FAKE_DATA=os.path.join(self.d, "data.json"),
                   SDLC_JIRA_CMD='"%s" "%s"' % (sys.executable, os.path.join(self.d, "jira.py")),
                   SDLC_GH_CMD='"%s" "%s"' % (sys.executable, os.path.join(self.d, "gh.py")))
        r = subprocess.run([sys.executable, "-I", SCRIPT, "--repo", self.d, "--skip", "claims", *extra], capture_output=True, text=True, env=env)
        return r.returncode, json.loads(r.stdout.strip().splitlines()[-1])

    def kinds(self, res):
        return sorted((f["check"], f["severity"]) for f in res["findings"])

    def test_clean_project_has_no_findings(self):
        code, res = self.audit("--strict")
        self.assertEqual((code, res["findings"], res["ok"]), (0, [], True))

    def test_description_emptied_and_restored_vs_not_restored(self):
        self.data["tickets"]["T-1"] = ticket([change("2026-12-01T18:28:40.000+0800", M2), change("2026-12-01T23:07:00.000+0800", M2, frm=0, to=591)])
        _, res = self.audit()
        f = [x for x in res["findings"] if x["check"] == "description-emptied"][0]
        self.assertIn("restored at", f["detail"])
        self.data["tickets"]["T-1"] = ticket([change("2026-12-01T18:28:40.000+0800", M2)])
        _, res = self.audit()
        self.assertIn("NOT restored", [x for x in res["findings"] if x["check"] == "description-emptied"][0]["detail"])

    def test_write_without_claim_uses_claim_intervals(self):
        self.w("metrics/events/T-1.m1.jsonl", ev("2026-12-01T10:00:00Z", "claim_acquired", "m1") + "\n" + ev("2026-12-01T12:00:00Z", "claim_released", "m1") + "\n")
        inside = change("2026-12-01T19:00:00.000+0800", M1, "description", 10, 20)       # 11:00Z, m1 holds the claim
        outside_other_machine = change("2026-12-01T19:30:00.000+0800", M2, "description", 20, 30)   # 11:30Z, m2 never held it
        after_release = change("2026-12-01T21:00:00.000+0800", M1, "summary", 5, 6)      # 13:00Z, released at 12:00Z
        status_only = {"at": "2026-12-01T21:30:00.000+0800", "by": M2, "byName": "x", "changes": [{"field": "status", "from": "A", "to": "B", "from_len": 1, "to_len": 1}]}
        self.data["tickets"]["T-1"] = ticket([inside, outside_other_machine, after_release, status_only])
        _, res = self.audit()
        bad = [(f["by"], f["at"][11:16]) for f in res["findings"] if f["check"] == "write-without-claim"]
        self.assertEqual(sorted(bad), [("m1", "21:00"), ("m2", "19:30")])      # status changes are the lead's/gates' business, not content writes

    def test_restarted_session_without_release_keeps_the_claim_and_slack_applies(self):
        self.w("metrics/events/T-1.m2.jsonl", "\n".join([ev("2026-12-01T10:00:00Z", "claim_acquired", "m2"), ev("2026-12-01T15:00:00Z", "claim_acquired", "m2")]) + "\n")
        mid = change("2026-12-01T22:00:00.000+0800", M2, "description", 5, 6)         # 14:00Z, between the two acquires: still held
        early = change("2026-12-01T17:58:00.000+0800", M2, "summary", 5, 6)           # 09:58Z, 2 min before the first event: inside the slack
        self.data["tickets"]["T-1"] = ticket([mid, early])
        _, res = self.audit()
        self.assertEqual([f for f in res["findings"] if f["check"] == "write-without-claim"], [])
        too_early = change("2026-12-01T17:00:00.000+0800", M2, "summary", 5, 6)       # 09:00Z, an hour before
        self.data["tickets"]["T-1"] = ticket([too_early])
        _, res = self.audit()
        self.assertEqual([(f["check"], f["severity"]) for f in res["findings"]], [("write-without-claim", "high")])

    def test_assignee_or_labels_without_claim_is_only_medium(self):
        self.w("metrics/events/T-1.m1.jsonl", ev("2026-12-01T10:00:00Z", "claim_acquired", "m1") + "\n")
        self.data["tickets"]["T-1"] = ticket([change("2026-12-01T10:00:00.000+0800", M2, "assignee", 1, 1)])      # 02:00Z, m2 never claimed
        _, res = self.audit()
        self.assertEqual([(f["check"], f["severity"]) for f in res["findings"]], [("write-without-claim", "medium")])

    def test_no_events_means_unverifiable_not_a_violation(self):
        self.data["tickets"]["T-1"] = ticket([change("2026-12-01T19:00:00.000+0800", M1, "description", 10, 20)])
        _, res = self.audit("--strict")
        self.assertEqual([(f["check"], f["severity"]) for f in res["findings"]], [("write-without-claim", "low")])

    def test_decision_comment_by_non_approver(self):
        c1 = {"id": "1", "authorId": M1, "created": "t", "text": "GATE APPROVED"}
        c2 = {"id": "2", "authorId": BOSS, "created": "t", "text": "GATE APPROVED"}
        c3 = {"id": "3", "authorId": M1, "created": "t", "text": "[m1/s] hello"}
        self.data["tickets"]["T-1"] = ticket(comments=[c1, c2, c3])
        _, res = self.audit()
        self.assertEqual(self.kinds(res), [("decision-by-non-approver", "medium")])

    def test_merged_before_ci_green(self):
        base = {"title": "t", "headRefName": "story/T-1-x", "mergedAt": "2026-12-01T10:00:00Z"}
        self.data["prs"] = [dict(base, number=1, headRefOid="a1", mergeCommit={"oid": "m1"}),     # CI finished after merge
                            dict(base, number=2, headRefOid="a2", mergeCommit={"oid": "m2"}),     # no CI at all
                            dict(base, number=3, headRefOid="a3", mergeCommit={"oid": "m3"}),     # fine
                            dict(base, number=4, headRefOid="a4", mergeCommit={"oid": "m4"})]     # CI failed
        ok = {"name": "quality", "status": "completed", "conclusion": "success", "completed_at": "2026-12-01T09:59:00Z"}
        self.data["checks"] = {"a1": [dict(ok, completed_at="2026-12-01T10:00:20Z")], "a3": [ok], "a4": [dict(ok, conclusion="failure")]}
        self.data["messages"] = {k: "x\n\nAgent-Id: m1/s" for k in ("m1", "m2", "m3", "m4")}
        _, res = self.audit()
        bad = sorted(f["ref"] for f in res["findings"] if f["check"] == "merged-before-ci-green")
        self.assertEqual(bad, ["PR #1", "PR #2", "PR #4"])
        self.assertIn("AFTER the merge", [f for f in res["findings"] if f["ref"] == "PR #1"][0]["detail"])

    def test_merge_without_agent_id_and_since_filter(self):
        ok = {"name": "quality", "status": "completed", "conclusion": "success", "completed_at": "2026-12-01T09:00:00Z"}
        self.data["prs"] = [{"number": 5, "title": "t", "headRefName": "hk/m1-x", "mergedAt": "2026-12-01T10:00:00Z", "headRefOid": "h5", "mergeCommit": {"oid": "c5"}},
                            {"number": 6, "title": "t", "headRefName": "config/x", "mergedAt": "2026-12-01T10:00:00Z", "headRefOid": "h6", "mergeCommit": {"oid": "c6"}},
                            {"number": 7, "title": "t", "headRefName": "hk/m1-y", "mergedAt": "2026-11-01T10:00:00Z", "headRefOid": "h7", "mergeCommit": {"oid": "c7"}}]
        self.data["checks"] = {"h5": [ok], "h6": [ok], "h7": [ok]}
        self.data["messages"] = {"c5": "squash of branch commits", "c6": "human merge", "c7": "old"}
        _, res = self.audit("--since", "2026-11-15")
        self.assertEqual([(f["check"], f["ref"]) for f in res["findings"]], [("merge-without-agent-id", "PR #5")])   # config/* = human PR, #7 too old

    def test_key_collision_in_artifacts(self):
        self.w("docs/design/POC2-4.md", "old")
        self.w("docs/design/POC2-4-hello.md", "new")
        self.w("docs/design/POC2-5.md", "ok")
        self.w("docs/PRD.md", "# PRD\n\n## POC2-4 old\n\n## POC2-5 x\n\n## POC2-4 new\n")
        _, res = self.audit()
        col = [(f["check"], f["ref"]) for f in res["findings"]]
        self.assertEqual(sorted(col), [("key-collision", "POC2-4"), ("key-collision", "POC2-4")])

    def test_strict_exit_code(self):
        self.data["tickets"]["T-1"] = ticket([change("2026-12-01T18:28:40.000+0800", M2)])
        self.assertEqual(self.audit("--strict")[0], 1)
        self.assertEqual(self.audit()[0], 0)


if __name__ == "__main__":
    unittest.main()
