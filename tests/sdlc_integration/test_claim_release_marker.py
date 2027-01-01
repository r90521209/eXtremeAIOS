"""Claims are released without deleting a branch (D80), and merge_pr.py reads GitHub through REST only.

The claim test runs scripts/claim.py against a local bare repository; the merge_pr test replaces `gh` with a fake that answers the
REST paths and fails on anything else (a GraphQL command would fail the test).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CLAIM = REPO / "scripts" / "claim.py"
MERGE = REPO / "scripts" / "merge_pr.py"


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout


class ClaimReleaseMarker(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.remote, self.work = root / "remote.git", root / "work"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.work)], check=True)
        git(self.work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        git(self.work, "remote", "add", "origin", str(self.remote))
        git(self.work, "push", "-q", "origin", "main")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def claim(self, *args, now=None):
        env = dict(os.environ)
        if now:
            env["SDLC_CLAIM_NOW"] = str(now)
        r = subprocess.run([sys.executable, str(CLAIM), "--repo", str(self.work), *args], capture_output=True, text=True, env=env)
        return r.returncode, json.loads(r.stdout)

    def remote_branches(self):
        return git(self.remote, "for-each-ref", "--format=%(refname)", "refs/heads/claim/").split()

    def test_release_reap_and_cleanup_never_need_a_delete_until_cleanup(self) -> None:
        me = ["--machine", "m1", "--session", "s1"]
        self.assertEqual(self.claim("acquire", "XAIOS-1", *me)[0], 0)
        self.assertEqual(self.claim("release", "XAIOS-1", *me)[1]["action"], "released")
        self.assertEqual(self.remote_branches(), ["refs/heads/claim/XAIOS-1"])          # still there, tip is a release commit
        self.assertEqual(self.claim("list")[1]["wip_total"], 0)

        self.assertEqual(self.claim("acquire", "XAIOS-1", "--machine", "m2", "--session", "s2")[1]["action"], "acquired")
        later = int(git(self.remote, "log", "-1", "--format=%ct", "claim/XAIOS-1")) + 2 * 3600
        self.assertEqual(self.claim("reap", "XAIOS-1", now=later)[1]["action"], "reaped")
        self.assertEqual(self.claim("list", now=later)[1]["claims"], [])

        self.assertEqual(self.claim("cleanup", now=later + 3600)[1]["deleted"], ["XAIOS-1"])
        self.assertEqual(self.remote_branches(), [])


FAKE_GH = textwrap.dedent('''\
    import json, sys
    a = sys.argv[1:]
    log = open(sys.argv[0] + ".log", "a"); log.write(" ".join(a) + "\\n"); log.close()
    if a[0] != "api":
        sys.exit("graphql command used: " + " ".join(a))
    path = next(x for x in a[1:] if x.startswith("repos/"))
    if path.endswith("/merge"):
        print(json.dumps({"merged": True})); sys.exit(0)
    if path.endswith("/files?per_page=100"):
        print(json.dumps([{"path": "metrics/events/x.jsonl"}])); sys.exit(0)
    if "/check-runs" in path:
        print(json.dumps([{"name": "quality", "status": "completed", "conclusion": "success"},
                          {"name": "quality-windows", "status": "completed", "conclusion": "skipped"}])); sys.exit(0)
    if path.endswith("/status"):
        print(json.dumps([])); sys.exit(0)
    print(json.dumps({"state": "open", "draft": False, "base": {"ref": "main"}, "head": {"sha": "abc1234def"},
                      "mergeable_state": "clean", "title": "chore(metrics): hk"}))
    ''')


class MergePrRest(unittest.TestCase):
    def test_housekeeping_pr_is_checked_and_merged_through_rest_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "gh.py"
            fake.write_text(FAKE_GH, encoding="utf-8")
            env = dict(os.environ, SDLC_GH_CMD='"%s" "%s"' % (sys.executable, fake))
            r = subprocess.run([sys.executable, str(MERGE), "7", "--machine", "m2", "--session", "s2", "--kind", "housekeeping",
                                "--repo", tmp, "--skip-trailer-check"], capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            calls = (Path(tmp) / "gh.py.log").read_text(encoding="utf-8").splitlines()
            merge = [c for c in calls if c.endswith("/merge") or "/merge " in c]
            self.assertEqual(len(merge), 1)
            self.assertIn("sha=abc1234def", merge[0])


if __name__ == "__main__":
    unittest.main()
