import json, os, shutil, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "sync_main.py")


def sh(*args, cwd=None):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


class SyncMainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="synctest-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.remote = os.path.join(self.tmp, "remote.git")
        sh("git", "init", "-q", "--bare", "-b", "main", self.remote)
        self.pusher = self.clone("pusher")
        self.write(self.pusher, "a.txt", "1")
        self.commit(self.pusher, "init")
        sh("git", "push", "-q", "origin", "HEAD:main", cwd=self.pusher)
        self.dev = self.clone("dev")

    def clone(self, name):
        d = os.path.join(self.tmp, name)
        sh("git", "clone", "-q", self.remote, d)
        for k, v in (("user.name", "t"), ("user.email", "t@example.com")):
            sh("git", "config", k, v, cwd=d)
        return d

    def write(self, d, rel, text):
        os.makedirs(os.path.dirname(os.path.join(d, rel)) or d, exist_ok=True)
        with open(os.path.join(d, rel), "w") as f:
            f.write(text)

    def commit(self, d, msg):
        sh("git", "add", "-A", cwd=d)
        sh("git", "commit", "-q", "-m", msg, cwd=d)

    def upstream_change(self, rel, text="new"):
        self.write(self.pusher, rel, text)
        self.commit(self.pusher, "upstream " + rel)
        sh("git", "push", "-q", "origin", "HEAD:main", cwd=self.pusher)

    def run_sync(self):
        r = subprocess.run([sys.executable, "-I", SCRIPT, "--repo", self.dev], capture_output=True, text=True)
        return r.returncode, json.loads(r.stdout.strip().splitlines()[-1])

    def test_already_current(self):
        code, j = self.run_sync()
        self.assertEqual((code, j["updated"], j["rules_changed"]), (0, False, False))

    def test_behind_is_fast_forwarded_and_rule_change_is_flagged(self):
        self.upstream_change("docs/readme.md")
        code, j = self.run_sync()
        self.assertEqual((code, j["updated"], j["rules_changed"], j["framework_changed"]), (0, True, False, False))
        self.upstream_change(".claude/CLAUDE.md")
        code, j = self.run_sync()
        self.assertEqual((code, j["updated"], j["rules_changed"], j["framework_changed"]), (0, True, True, True))
        self.assertTrue(os.path.exists(os.path.join(self.dev, ".claude", "CLAUDE.md")))

    def test_leaves_a_story_branch_intact_and_switches_to_main(self):
        sh("git", "checkout", "-q", "-b", "story/X-1", cwd=self.dev)
        self.write(self.dev, "story.txt", "work")
        self.commit(self.dev, "story work")
        self.upstream_change("b.txt")
        code, j = self.run_sync()
        self.assertEqual((code, j["branch"], j["previous_branch"], j["updated"]), (0, "main", "story/X-1", True))
        self.assertEqual(sh("git", "branch", "--show-current", cwd=self.dev), "main")
        self.assertIn("story work", sh("git", "log", "--format=%s", "story/X-1", cwd=self.dev))

    def test_dirty_tree_is_refused_and_nothing_changes(self):
        self.upstream_change("c.txt")
        self.write(self.dev, "a.txt", "locally modified")
        before = sh("git", "rev-parse", "HEAD", cwd=self.dev)
        code, j = self.run_sync()
        self.assertEqual(code, 2)
        self.assertIn("a.txt", j["files"])
        self.assertEqual(sh("git", "rev-parse", "HEAD", cwd=self.dev), before)
        with open(os.path.join(self.dev, "a.txt")) as f:
            self.assertEqual(f.read(), "locally modified")

    def test_untracked_file_that_collides_is_refused(self):
        self.write(self.dev, "docs/PRD.md", "untracked draft")      # e.g. a reporter's file not yet flushed
        self.upstream_change("docs/PRD.md", "from main")
        code, j = self.run_sync()
        self.assertEqual(code, 2)
        self.assertIn("docs/PRD.md", j["files"])

    def test_diverged_local_main_is_not_rewritten(self):
        self.write(self.dev, "local.txt", "x")
        self.commit(self.dev, "local commit on main")
        self.upstream_change("d.txt")
        local = sh("git", "rev-parse", "HEAD", cwd=self.dev)
        code, j = self.run_sync()
        self.assertEqual(code, 3)
        self.assertEqual(sh("git", "rev-parse", "HEAD", cwd=self.dev), local)


if __name__ == "__main__":
    unittest.main()
