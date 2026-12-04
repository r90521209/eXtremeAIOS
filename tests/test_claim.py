"""Offline tests for scripts/claim.py: a bare repo stands in for GitHub, one clone per "machine".

Run:  python -I -m unittest discover -s tests -v      (from the repo root)
"""
import json, os, subprocess, sys, tempfile, unittest, shutil

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLAIM = os.path.join(ROOT, "scripts", "claim.py")
T0 = 1_800_000_000  # fake "now" (epoch seconds)


def sh(*args, cwd=None):
    r = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, (args, r.stderr)
    return r.stdout.strip()


class Env:
    """bare remote + N clones (m1, m2, ...)."""

    def __init__(self, machines):
        self.tmp = tempfile.mkdtemp(prefix="claimtest-")
        self.remote = os.path.join(self.tmp, "remote.git")
        sh("git", "init", "-q", "--bare", "-b", "main", self.remote)
        seed = os.path.join(self.tmp, "seed")
        sh("git", "clone", "-q", self.remote, seed)
        for k, v in (("user.name", "seed"), ("user.email", "seed@example.com")):
            sh("git", "config", k, v, cwd=seed)
        with open(os.path.join(seed, "README.md"), "w") as f:
            f.write("x\n")
        sh("git", "add", "-A", cwd=seed)
        sh("git", "commit", "-q", "-m", "init", cwd=seed)
        sh("git", "push", "-q", "origin", "HEAD:main", cwd=seed)
        self.clones = {}
        for m in machines:
            d = os.path.join(self.tmp, m)
            sh("git", "clone", "-q", self.remote, d)
            self.clones[m] = d

    def popen(self, machine, *args, now=T0, session=None):
        env = dict(os.environ, SDLC_CLAIM_NOW=str(now))
        argv = [sys.executable, "-I", CLAIM, "--repo", self.clones[machine]] + list(args)
        return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)

    def run(self, machine, *args, now=T0, session=None, ident=True):
        if ident and args[0] in ("acquire", "takeover", "heartbeat", "release"):
            args = args + ("--machine", machine, "--session", session or "s-" + machine)
        p = self.popen(machine, *args, now=now)
        o, e = p.communicate()
        try:
            j = json.loads(o.strip().splitlines()[-1])
        except Exception:
            j = {"raw": o, "err": e}
        return p.returncode, j

    def remote_claims(self):
        r = subprocess.run(["git", "ls-remote", self.remote, "refs/heads/claim/*"], capture_output=True, text=True)
        return sorted(l.split("refs/heads/claim/")[1] for l in r.stdout.splitlines())

    def close(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class ClaimTests(unittest.TestCase):
    def setUp(self):
        self.e = Env(["m1", "m2", "m3"])
        self.addCleanup(self.e.close)

    def test_acquire_and_exclusive(self):
        c1, j1 = self.e.run("m1", "acquire", "PROJ-1")
        self.assertEqual((c1, j1["action"]), (0, "acquired"))
        c2, j2 = self.e.run("m2", "acquire", "PROJ-1")
        self.assertEqual(c2, 2)
        self.assertEqual(j2["holder"]["machine"], "m1")
        c3, j3 = self.e.run("m1", "acquire", "PROJ-1")  # same owner again is idempotent
        self.assertEqual((c3, j3["action"]), (0, "already-mine"))
        self.assertEqual(self.e.remote_claims(), ["PROJ-1"])

    def test_simultaneous_race_exactly_one_winner(self):
        for rnd in range(5):
            key = "RACE-%d" % rnd
            procs = [self.e.popen(m, "acquire", key, "--machine", m, "--session", "s-" + m) for m in ("m1", "m2", "m3")]
            codes = sorted(p.wait() for p in procs)
            for p in procs:
                p.stdout.close(); p.stderr.close()
            self.assertEqual(codes, [0, 2, 2], "round %d" % rnd)
            self.assertEqual(self.e.remote_claims().count(key), 1)
            for m in ("m1", "m2", "m3"):  # winner releases so per-machine WIP does not accumulate across rounds
                self.e.run(m, "release", key)

    def test_heartbeat_release_and_not_owner(self):
        self.e.run("m1", "acquire", "PROJ-2")
        self.assertEqual(self.e.run("m1", "heartbeat", "PROJ-2", now=T0 + 600)[0], 0)
        self.assertEqual(self.e.run("m2", "heartbeat", "PROJ-2", now=T0 + 600)[0], 4)
        self.assertEqual(self.e.run("m2", "release", "PROJ-2")[0], 4)       # not yours
        self.assertEqual(self.e.run("m1", "release", "PROJ-2")[0], 0)
        self.assertEqual(self.e.remote_claims(), [])
        self.assertEqual(self.e.run("m1", "release", "PROJ-2")[1]["action"], "already-released")
        self.assertEqual(self.e.run("m1", "heartbeat", "PROJ-2")[0], 4)     # claim is gone
        self.assertEqual(self.e.run("m2", "acquire", "PROJ-2")[0], 0)       # free again

    def test_stale_takeover(self):
        self.e.run("m1", "acquire", "PROJ-3")
        c, j = self.e.run("m2", "takeover", "PROJ-3", now=T0 + 30 * 60)
        self.assertEqual(c, 5, "fresh claim must not be taken over")
        self.e.run("m1", "heartbeat", "PROJ-3", now=T0 + 50 * 60)           # owner alive: resets the clock
        self.assertEqual(self.e.run("m2", "takeover", "PROJ-3", now=T0 + 100 * 60)[0], 5)   # only 50 min since heartbeat
        c, j = self.e.run("m2", "takeover", "PROJ-3", now=T0 + 112 * 60)   # 62 min since heartbeat -> stale
        self.assertEqual((c, j["action"], j["previous"]["machine"]), (0, "took-over", "m1"))
        self.assertEqual(self.e.run("m1", "heartbeat", "PROJ-3", now=T0 + 113 * 60)[0], 4, "old owner must learn it lost")
        self.assertEqual(self.e.run("m2", "heartbeat", "PROJ-3", now=T0 + 113 * 60)[0], 0)

    def test_concurrent_takeover_single_winner(self):
        self.e.run("m1", "acquire", "PROJ-4")
        late = T0 + 200 * 60
        procs = [self.e.popen(m, "takeover", "PROJ-4", "--machine", m, "--session", "s-" + m, now=late) for m in ("m2", "m3")]
        codes = sorted(p.wait() for p in procs)
        for p in procs:
            p.stdout.close(); p.stderr.close()
        self.assertEqual(codes, [0, 2])

    def test_steal_stale_via_acquire_and_same_machine_takeover(self):
        self.e.run("m1", "acquire", "PROJ-5", session="old")
        c, _ = self.e.run("m1", "acquire", "PROJ-5", session="new", now=T0 + 10)
        self.assertEqual(c, 2, "a second session on the same machine must not silently replace the first")
        self.assertEqual(self.e.run("m1", "takeover", "PROJ-5", session="new", now=T0 + 10)[0], 5)
        c, j = self.e.run("m1", "takeover", "PROJ-5", "--same-machine", session="new", now=T0 + 10)
        self.assertEqual((c, j["action"]), (0, "took-over"))
        self.e.run("m2", "acquire", "PROJ-6")
        c, j = self.e.run("m3", "acquire", "PROJ-6", "--steal-stale", now=T0 + 61 * 60)
        self.assertEqual((c, j["action"]), (0, "took-over"))

    def test_wip_limits(self):
        for k in ("A-1", "A-2"):
            self.assertEqual(self.e.run("m1", "acquire", k)[0], 0)
        c, j = self.e.run("m1", "acquire", "A-3")
        self.assertEqual((c, j["error"]), (3, "wip-session-full"))
        self.assertEqual(self.e.run("m2", "acquire", "A-3", "--wip-global", "3", "--settle", "0")[0], 0)
        c, j = self.e.run("m3", "acquire", "A-4", "--wip-global", "3", "--settle", "0")
        self.assertEqual((c, j["error"]), (3, "wip-global-full"))
        self.e.run("m1", "release", "A-1")
        self.assertEqual(self.e.run("m3", "acquire", "A-4", "--wip-global", "3", "--settle", "0")[0], 0)

    def test_system_keys_not_counted_as_wip(self):
        self.assertEqual(self.e.run("m1", "acquire", "_lead")[0], 0)
        self.assertEqual(self.e.run("m1", "acquire", "_session-m1")[0], 0)
        for k in ("B-1", "B-2"):
            self.assertEqual(self.e.run("m1", "acquire", k, "--wip-global", "2", "--settle", "0")[0], 0)
        c, j = self.e.run("m1", "list", ident=False)
        self.assertEqual((j["wip_total"], j["wip_by_machine"], j["lead"]["machine"]), (2, {"m1": 2}, "m1"))

    def test_global_cap_concurrent_different_keys(self):
        """Different keys never collide on push; the post-push recount must still hold the global cap."""
        for rnd in range(4):
            keys = ["G%d-%d" % (rnd, i) for i in range(3)]
            procs = [self.e.popen(m, "acquire", k, "--machine", m, "--session", "s-" + m, "--wip-global", "1", "--settle", "2")
                     for m, k in zip(("m1", "m2", "m3"), keys)]
            codes = sorted(p.wait() for p in procs)
            for p in procs:
                p.stdout.close(); p.stderr.close()
            held = [k for k in self.e.remote_claims() if k.startswith("G%d-" % rnd)]
            self.assertEqual(len(held), 1, "round %d codes=%s held=%s" % (rnd, codes, held))
            self.assertEqual(codes.count(0), 1)
            for m in ("m1", "m2", "m3"):  # clean for next round
                for k in held:
                    self.e.run(m, "release", k)

    def test_lead_lease_takeover_uses_lead_threshold(self):
        self.assertEqual(self.e.run("m1", "acquire", "_lead")[0], 0)
        self.assertEqual(self.e.run("m2", "acquire", "_lead", "--steal-stale", now=T0 + 10 * 60)[0], 2)  # < 15 min
        c, j = self.e.run("m2", "acquire", "_lead", "--steal-stale", now=T0 + 16 * 60)
        self.assertEqual((c, j["action"]), (0, "took-over"))
        self.assertEqual(self.e.run("m1", "heartbeat", "_lead", now=T0 + 17 * 60)[0], 4)

    def test_reap_stale_and_list(self):
        self.e.run("m1", "acquire", "C-1")
        self.assertEqual(self.e.run("m3", "reap", "C-1", ident=False, now=T0 + 60)[0], 5)
        c, j = self.e.run("m3", "reap", "C-1", ident=False, now=T0 + 3 * 3600)
        self.assertEqual((c, j["action"]), (0, "reaped"))
        self.assertEqual(self.e.remote_claims(), [])
        self.e.run("m2", "acquire", "C-2")
        c, j = self.e.run("m3", "list", ident=False, now=T0 + 3 * 3600)
        self.assertTrue(j["claims"][0]["stale"])

    def test_does_not_touch_working_tree_or_branch(self):
        d = self.e.clones["m1"]
        before = (sh("git", "branch", "--show-current", cwd=d), sh("git", "status", "--porcelain", cwd=d), sh("git", "rev-parse", "HEAD", cwd=d))
        self.e.run("m1", "acquire", "D-1"); self.e.run("m1", "heartbeat", "D-1"); self.e.run("m1", "release", "D-1")
        after = (sh("git", "branch", "--show-current", cwd=d), sh("git", "status", "--porcelain", cwd=d), sh("git", "rev-parse", "HEAD", cwd=d))
        self.assertEqual(before, after)
        self.assertEqual(sh("git", "branch", "--list", "claim/*", cwd=d), "")

    def test_topology_file_and_validation(self):
        for m in ("m1", "m2"):  # in real use every clone has the file via main
            d = self.e.clones[m]
            os.makedirs(os.path.join(d, "config"))
            with open(os.path.join(d, "config", "topology.yaml"), "w") as f:
                f.write("# flat\nwip_per_session: 1   # comment\nclaim_stale_minutes: 5\n")
        self.assertEqual(self.e.run("m1", "acquire", "E-1")[0], 0)
        self.assertEqual(self.e.run("m1", "acquire", "E-2")[0], 3)           # limit from file
        self.assertEqual(self.e.run("m2", "takeover", "E-1", now=T0 + 6 * 60)[0], 0)  # stale after 5 min from file
        self.assertEqual(self.e.run("m1", "acquire", "bad key")[0], 1)       # invalid key refused

    def test_meta_is_stored_and_survives_heartbeat(self):
        self.assertEqual(self.e.run("m1", "acquire", "_session-m1", "--meta", "gates=abc123")[0], 0)
        self.assertEqual(self.e.run("m1", "heartbeat", "_session-m1", now=T0 + 60)[0], 0)
        self.assertEqual(self.e.run("m1", "heartbeat", "_session-m1", "--meta", "gates=def456", now=T0 + 120)[0], 0)
        c, j = self.e.run("m2", "list", ident=False, now=T0 + 120)
        self.assertEqual(j["claims"][0]["meta"], {"gates": "def456"})
        self.assertEqual(self.e.run("m1", "acquire", "X-1", "--meta", "bad key=1")[0], 1)


if __name__ == "__main__":
    unittest.main()
