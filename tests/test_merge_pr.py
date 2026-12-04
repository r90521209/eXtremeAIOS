"""merge_pr.py refuses to merge unless CI is green, the branch is CLEAN, files are allowed and (story) G2 is approved."""
import json, os, shutil, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "merge_pr.py")

FAKE_GH = r'''
import json, os, sys
st_path = os.environ["FAKE_GH_STATE"]
st = json.load(open(st_path))
a = sys.argv[1:]
if a[:2] == ["pr", "view"]:
    st["views"] = st.get("views", 0) + 1
    v = st["view"]
    if st.get("flip_after") and st["views"] > st["flip_after"]:
        v = st["view_after"]
    json.dump(st, open(st_path, "w"))
    print(json.dumps(v))
elif a[:2] == ["pr", "merge"]:
    st.setdefault("merges", []).append(a)
    json.dump(st, open(st_path, "w"))
    print("merged")
else:
    sys.exit("unexpected gh call: %r" % (a,))
'''
FAKE_JIRA = r'''
import json, os, sys
print(open(os.environ["FAKE_JIRA_JSON"], encoding="utf-8").read())
'''
CHECK_OK = [{"name": "quality", "status": "COMPLETED", "conclusion": "SUCCESS"}]


def view(**kw):
    v = {"state": "OPEN", "isDraft": False, "baseRefName": "main", "headRefOid": "abcdef1234567890", "mergeStateStatus": "CLEAN",
         "title": "chore: x", "files": [{"path": "metrics/events/T-1.m1.jsonl"}], "statusCheckRollup": CHECK_OK}
    v.update(kw)
    return v


class MergePrTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="mergetest-")
        self.addCleanup(shutil.rmtree, self.d, True)
        os.makedirs(os.path.join(self.d, "config"))
        for n, src in (("gh.py", FAKE_GH), ("jira.py", FAKE_JIRA)):
            with open(os.path.join(self.d, n), "w") as f:
                f.write(src)
        with open(os.path.join(self.d, "project-profile.yaml"), "w") as f:
            f.write("supervisors:\n  - boss\n")
        with open(os.path.join(self.d, "config", "gates.yaml"), "w") as f:
            f.write("defaults:\n  min_approvals: 1\ngates:\n  G2:\n    mode: manual\n")
        self.state = os.path.join(self.d, "state.json")
        self.jira_json = os.path.join(self.d, "ticket.json")

    def run_merge(self, v, *extra, flip=None, ticket=None):
        st = {"view": v}
        if flip:
            st.update(flip_after=1, view_after=flip)
        with open(self.state, "w") as f:
            json.dump(st, f)
        if ticket is not None:
            with open(self.jira_json, "w", encoding="utf-8") as f:
                json.dump(ticket, f)
        env = dict(os.environ, FAKE_GH_STATE=self.state, FAKE_JIRA_JSON=self.jira_json,
                   SDLC_GH_CMD='"%s" "%s"' % (sys.executable, os.path.join(self.d, "gh.py")),
                   SDLC_JIRA_CMD='"%s" "%s"' % (sys.executable, os.path.join(self.d, "jira.py")))
        r = subprocess.run([sys.executable, "-I", SCRIPT, "7", "--machine", "m1", "--session", "s1", "--repo", self.d,
                            "--skip-trailer-check", "--poll", "1", *extra], capture_output=True, text=True, env=env)
        with open(self.state) as f:
            merges = json.load(f).get("merges", [])
        return r.returncode, json.loads(r.stdout.strip().splitlines()[-1]), merges

    def test_merges_clean_green_housekeeping_with_trailer(self):
        code, j, merges = self.run_merge(view(), "--kind", "housekeeping")
        self.assertEqual((code, j["merged"]), (0, True), j)
        args = merges[0]
        self.assertIn("--squash", args)
        self.assertEqual(args[args.index("--match-head-commit") + 1], "abcdef1234567890")   # the checked sha, nothing newer
        self.assertEqual(args[args.index("--subject") + 1], "chore: x (#7)")
        with open(args[args.index("--body-file") + 1], encoding="utf-8") as f:
            body = f.read()
        self.assertTrue(body.rstrip().endswith("Agent-Id: m1/s1"), body)

    def test_pending_ci_is_refused_and_nothing_is_merged(self):
        pending = [{"name": "quality", "status": "IN_PROGRESS", "conclusion": ""}]
        code, j, merges = self.run_merge(view(statusCheckRollup=pending), "--kind", "housekeeping")
        self.assertEqual((code, merges), (6, []), j)

    def test_wait_ci_polls_until_green(self):
        pending = [{"name": "quality", "status": "IN_PROGRESS", "conclusion": ""}]
        code, j, merges = self.run_merge(view(statusCheckRollup=pending), "--kind", "housekeeping", "--wait-ci", "20", flip=view())
        self.assertEqual((code, len(merges)), (0, 1), j)

    def test_wait_ci_times_out_when_still_pending(self):
        pending = [{"name": "quality", "status": "IN_PROGRESS", "conclusion": ""}]
        code, j, merges = self.run_merge(view(statusCheckRollup=pending), "--kind", "housekeeping", "--wait-ci", "2")
        self.assertEqual((code, merges), (6, []), j)

    def test_failed_ci_and_no_ci(self):
        failed = [{"name": "quality", "status": "COMPLETED", "conclusion": "FAILURE"}]
        self.assertEqual(self.run_merge(view(statusCheckRollup=failed), "--kind", "housekeeping")[0], 7)
        self.assertEqual(self.run_merge(view(statusCheckRollup=[]), "--kind", "housekeeping")[0], 6)

    def test_behind_dirty_closed_draft_wrong_base(self):
        self.assertEqual(self.run_merge(view(mergeStateStatus="BEHIND"), "--kind", "housekeeping")[0], 8)
        self.assertEqual(self.run_merge(view(mergeStateStatus="DIRTY"), "--kind", "housekeeping")[0], 8)
        self.assertEqual(self.run_merge(view(state="MERGED"), "--kind", "housekeeping")[0], 10)
        self.assertEqual(self.run_merge(view(isDraft=True), "--kind", "housekeeping")[0], 10)
        self.assertEqual(self.run_merge(view(baseRefName="dev"), "--kind", "housekeeping")[0], 10)

    def test_housekeeping_allowlist(self):
        code, j, merges = self.run_merge(view(files=[{"path": "metrics/a.jsonl"}, {"path": "src/app/main.py"}]), "--kind", "housekeeping")
        self.assertEqual((code, merges), (2, []))
        self.assertEqual(j["files"], ["src/app/main.py"])
        ok = [{"path": "docs/PRD.md"}, {"path": "docs/design/POC2-3.md"}, {"path": "docs/session-report-x.md"}]
        self.assertEqual(self.run_merge(view(files=ok), "--kind", "housekeeping")[0], 0)

    def test_story_needs_an_approved_g2(self):
        report = {"id": "1", "authorId": "bot", "created": "2026-01-01T10:00:00.000+0000", "text": "[GATE REPORT G2] T-1"}
        approve = {"id": "2", "authorId": "boss", "created": "2026-01-01T11:00:00.000+0000", "text": "GATE APPROVED"}
        v = view(files=[{"path": "src/app/main.py"}])
        code, j, merges = self.run_merge(v, "--kind", "story", "--ticket", "T-1", ticket={"key": "T-1", "comments": [report]})
        self.assertEqual((code, merges), (9, []), j)
        code, j, merges = self.run_merge(v, "--kind", "story", "--ticket", "T-1", ticket={"key": "T-1", "comments": [report, approve]})
        self.assertEqual((code, len(merges)), (0, 1), j)
        code, j, merges = self.run_merge(v, "--kind", "story", ticket={"key": "T-1", "comments": [report, approve]})
        self.assertEqual(code, 1)                                                           # --ticket missing
        stranger = dict(approve, authorId="agent")
        code, j, merges = self.run_merge(v, "--kind", "story", "--ticket", "T-1", ticket={"key": "T-1", "comments": [report, stranger]})
        self.assertEqual((code, merges), (9, []))                                           # a non-approver cannot open the gate

    def test_trailer_verification_against_a_real_base_branch(self):
        remote = os.path.join(self.d, "remote.git")
        work = os.path.join(self.d, "work")

        def sh(*args, cwd=None):
            r = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
            assert r.returncode == 0, (args, r.stderr)
        sh("git", "init", "-q", "--bare", "-b", "main", remote)
        sh("git", "clone", "-q", remote, work)
        for k, val in (("user.name", "t"), ("user.email", "t@example.com")):
            sh("git", "config", k, val, cwd=work)
        with open(os.path.join(work, "f.txt"), "w") as f:
            f.write("x")
        sh("git", "add", "-A", cwd=work)
        sh("git", "commit", "-q", "-m", "merge\n\nAgent-Id: m1/s1", cwd=work)
        sh("git", "push", "-q", "origin", "HEAD:main", cwd=work)
        with open(self.state, "w") as f:
            json.dump({"view": view()}, f)
        env = dict(os.environ, FAKE_GH_STATE=self.state, SDLC_GH_CMD='"%s" "%s"' % (sys.executable, os.path.join(self.d, "gh.py")))

        def go():
            r = subprocess.run([sys.executable, "-I", SCRIPT, "7", "--machine", "m1", "--session", "s1", "--repo", work, "--kind", "housekeeping"],
                               capture_output=True, text=True, env=env)
            return json.loads(r.stdout.strip().splitlines()[-1])
        self.assertTrue(go()["trailer_ok"])
        with open(os.path.join(work, "f.txt"), "w") as f:
            f.write("y")
        sh("git", "commit", "-q", "-am", "squash without trailer", cwd=work)
        sh("git", "push", "-q", "origin", "HEAD:main", cwd=work)
        j = go()
        self.assertFalse(j["trailer_ok"])
        self.assertIn("Agent-Id", j["warning"])


if __name__ == "__main__":
    unittest.main()
