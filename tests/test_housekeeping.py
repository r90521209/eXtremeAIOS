import json, os, shutil, subprocess, sys, tempfile, unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EMIT = os.path.join(ROOT, "scripts", "emit_event.py")
HK = os.path.join(ROOT, "scripts", "housekeeping.py")


def sh(*args, cwd=None):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


def py(script, *args, cwd=None, env=None):
    e = dict(os.environ, **(env or {}))
    r = subprocess.run([sys.executable, "-I", script, *args], cwd=cwd, capture_output=True, text=True, env=e)
    return r.returncode, (json.loads(r.stdout.strip().splitlines()[-1]) if r.stdout.strip() else {"err": r.stderr})


class HousekeepingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="hktest-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.remote = os.path.join(self.tmp, "remote.git")
        sh("git", "init", "-q", "--bare", "-b", "main", self.remote)
        self.work = os.path.join(self.tmp, "work")
        sh("git", "clone", "-q", self.remote, self.work)
        for k, v in (("user.name", "t"), ("user.email", "t@example.com")):
            sh("git", "config", k, v, cwd=self.work)
        with open(os.path.join(self.work, "README.md"), "w") as f:
            f.write("x\n")
        sh("git", "add", "-A", cwd=self.work)
        sh("git", "commit", "-q", "-m", "init", cwd=self.work)
        sh("git", "push", "-q", "origin", "HEAD:main", cwd=self.work)
        sh("git", "checkout", "-q", "-b", "story/T-1-x", cwd=self.work)   # shared checkout sits on a story branch
        with open(os.path.join(self.work, "wip.txt"), "w") as f:
            f.write("uncommitted story work\n")                              # must stay untouched

    def emit(self, event, *args):
        return py(EMIT, event, *args, "--repo", self.work, "--machine", "m1", "--session", "s1", env={"SDLC_NOW": "1800000000"})

    def flush(self, *args, session="s1"):
        return py(HK, "flush", "--repo", self.work, "--machine", "m1", "--session", session, "--no-pr", *args)

    def remote_file(self, branch, path):
        return subprocess.run(["git", "--git-dir", self.remote, "show", "%s:%s" % (branch, path)], capture_output=True, text=True).stdout

    def test_emit_event_line_format_and_validation(self):
        code, j = self.emit("stage_transition", "--ticket", "T-1", "from=Ready", "to=In Progress", "n=3", "ok=true")
        self.assertEqual(code, 0)
        with open(os.path.join(self.work, ".tmp", "events", "T-1.m1.jsonl"), encoding="utf-8") as f:
            line = json.loads(f.read().strip())
        self.assertEqual(line["data"], {"from": "Ready", "to": "In Progress", "n": 3, "ok": True})
        self.assertEqual((line["agent"], line["ts"], line["ticket"]), ("m1/s1", "2027-01-15T08:00:00Z", "T-1"))
        self.assertEqual(self.emit("Bad Name", "--ticket", "T-1")[0], 1)
        self.assertEqual(self.emit("x", "--ticket", "no key")[0], 1)
        self.assertEqual(self.emit("session_start")[0], 0)
        self.assertTrue(os.path.exists(os.path.join(self.work, ".tmp", "events", "_session-m1.jsonl")))

    def test_flush_isolated_from_shared_checkout(self):
        self.emit("stage_transition", "--ticket", "T-1", "to=Done")
        self.emit("reopen", "--ticket", "T-2", "stage=Testing")
        code, j = self.flush()
        self.assertEqual((code, j["action"]), (0, "flushed"), j)
        self.assertEqual(sh("git", "branch", "--show-current", cwd=self.work), "story/T-1-x")   # HEAD never moved
        self.assertIn("wip.txt", sh("git", "status", "--porcelain", cwd=self.work))             # story work untouched
        self.assertEqual(self.remote_file("hk/m1-s1", "metrics/events/T-1.m1.jsonl").count("\n"), 1)
        self.assertIn('"reopen"', self.remote_file("hk/m1-s1", "metrics/events/T-2.m1.jsonl"))
        self.assertEqual(os.listdir(os.path.join(self.work, ".tmp", "events")), [])            # buffer emptied after push
        self.assertEqual(self.flush()[1]["action"], "nothing-to-flush")

    def test_second_flush_appends_to_same_open_branch(self):
        self.emit("a", "--ticket", "T-1")
        self.flush()
        self.emit("b", "--ticket", "T-1")
        code, j = self.flush()
        self.assertEqual(code, 0, j)
        lines = self.remote_file("hk/m1-s1", "metrics/events/T-1.m1.jsonl").splitlines()
        self.assertEqual([json.loads(x)["event"] for x in lines], ["a", "b"])

    def test_after_merge_a_new_flush_starts_fresh_and_is_idempotent(self):
        self.emit("a", "--ticket", "T-1")
        self.flush()
        sh("git", "--git-dir", self.remote, "update-ref", "refs/heads/main", "refs/heads/hk/m1-s1")   # lead merged it
        self.emit("b", "--ticket", "T-1")
        code, j = self.flush(session="s1")
        self.assertEqual(code, 0, j)
        main_lines = self.remote_file("hk/m1-s1", "metrics/events/T-1.m1.jsonl").splitlines()
        self.assertEqual([json.loads(x)["event"] for x in main_lines], ["a", "b"])
        # replaying an already-merged event produces nothing new
        self.emit("a", "--ticket", "T-1")
        sh("git", "--git-dir", self.remote, "update-ref", "refs/heads/main", "refs/heads/hk/m1-s1")
        self.assertEqual(self.flush()[1]["action"], "already-in-main")

    def test_guard_refuses_files_outside_allowlist(self):
        with open(os.path.join(self.work, "evil.py"), "w") as f:
            f.write("print(1)\n")
        self.emit("a", "--ticket", "T-1")
        code, j = self.flush("--add", "evil.py")
        self.assertEqual(code, 2, j)
        self.assertIn("evil.py", j["files"])
        self.assertEqual(subprocess.run(["git", "--git-dir", self.remote, "rev-parse", "--verify", "-q", "hk/m1-s1"],
                                        capture_output=True).returncode, 1, "nothing may be pushed")
        os.makedirs(os.path.join(self.work, "docs"), exist_ok=True)
        with open(os.path.join(self.work, "docs", "session-report-x.md"), "w") as f:
            f.write("ok\n")
        code, j = self.flush("--add", "docs/session-report-x.md")
        self.assertEqual(code, 0, j)


if __name__ == "__main__":
    unittest.main()
