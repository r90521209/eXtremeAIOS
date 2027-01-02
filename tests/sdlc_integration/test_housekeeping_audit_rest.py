"""housekeeping.py and audit.py reach GitHub through `gh api` only, and say so when they could not (XAIOS-342).

`gh` is a fake that answers the REST paths and fails on anything else; the git remote is a local bare repository.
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
HOUSEKEEPING = REPO / "scripts" / "housekeeping.py"
AUDIT = REPO / "scripts" / "audit.py"
BRANCH = "hk/m1-s1"
EVENT = '{"event": "session_end", "n": 1}'

# Behaviour comes from files next to the script: `fail` names the call that must fail, `pr` records the PR once it is created.
FAKE_GH = textwrap.dedent('''\
    import json, os, sys
    here = os.path.dirname(os.path.abspath(__file__))
    a = sys.argv[1:]
    with open(os.path.join(here, "calls.log"), "a") as log:
        log.write(json.dumps(a) + "\\n")
    if a[0] != "api":
        sys.exit("graphql command used: " + " ".join(a))
    flag = os.path.join(here, "fail")
    fail = open(flag).read() if os.path.exists(flag) else ""
    pr = os.path.join(here, "pr")
    path = next(x for x in a[1:] if x.startswith("repos/{owner}/{repo}/"))
    rest = path[len("repos/{owner}/{repo}/"):]
    if "POST" in a:
        if fail == "create":
            sys.exit("HTTP 403: cannot create the pull request")
        open(pr, "w").close()
        print(json.dumps({"html_url": "https://example.invalid/pull/1"}))
    elif rest.startswith("pulls?state=open&head={owner}:hk/m1-s1&base=main"):
        if fail == "lookup":
            sys.exit("HTTP 403: cannot look up")
        print(json.dumps([{"html_url": "https://example.invalid/pull/1"}] if os.path.exists(pr) else []))
    elif rest.startswith("pulls?state=closed&base=main&"):
        if fail == "list":
            sys.exit("HTTP 403: cannot list")
        items = [{"number": n, "merged_at": at, "updated_at": "2026-12-02T00:00:00Z", "merge_commit_sha": sha + "merge",
                  "head": {"ref": "story/X-%d" % n, "sha": sha}}
                 for n, at, sha in ((1, "2026-12-02T00:00:00Z", "aaa"), (2, None, "bbb"))]
        print(json.dumps(items if rest.endswith("&page=1") else []))
    elif rest.endswith("/check-runs"):
        print(json.dumps({"check_runs": [{"name": "quality", "status": "completed", "conclusion": "failure"}]}))
    elif rest.startswith("commits/"):
        print("feat: x\\n\\nAgent-Id: m1/s1")
    else:
        sys.exit("unexpected path " + path)
    ''')


def git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout


class FakeGhCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "gh.py").write_text(FAKE_GH, encoding="utf-8")
        self.env = dict(os.environ, SDLC_GH_CMD='"%s" "%s"' % (sys.executable, self.root / "gh.py"))

    def script(self, path, *args):
        r = subprocess.run([sys.executable, str(path), *args], capture_output=True, text=True, env=self.env)
        self.assertTrue(r.stdout.strip(), r.stderr)
        return r.returncode, json.loads(r.stdout.strip().splitlines()[-1])

    def calls(self):
        log = self.root / "calls.log"
        return [json.loads(x) for x in log.read_text().splitlines()] if log.exists() else []


class Housekeeping(FakeGhCase):
    def setUp(self) -> None:
        super().setUp()
        self.remote, self.work = self.root / "remote.git", self.root / "work"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.remote)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.work)], check=True)
        git(self.work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "init")
        git(self.work, "remote", "add", "origin", str(self.remote))
        git(self.work, "push", "-q", "origin", "main")
        self.buffer = self.work / ".tmp" / "events" / "X-1.jsonl"
        self.buffer.parent.mkdir(parents=True)
        self.buffer.write_text(EVENT + "\n", encoding="utf-8")

    def flush(self):
        return self.script(HOUSEKEEPING, "flush", "--repo", str(self.work), "--machine", "m1", "--session", "s1")

    def posts(self):
        return [c for c in self.calls() if "POST" in c]

    def test_flush_opens_the_pr_through_rest_only_and_only_once(self) -> None:
        code, res = self.flush()
        self.assertEqual((code, res.get("pr")), (0, "https://example.invalid/pull/1"), res)
        self.assertFalse(self.buffer.exists())

        self.buffer.write_text('{"event": "session_end", "n": 2}\n', encoding="utf-8")
        code, res = self.flush()
        self.assertEqual((code, res.get("pr")), (0, "https://example.invalid/pull/1"), res)
        self.assertEqual(len(self.posts()), 1)
        self.assertEqual({c[0] for c in self.calls()}, {"api"})

    def test_a_failed_pr_is_not_success_and_a_rerun_opens_it(self) -> None:
        (self.root / "fail").write_text("lookup")
        code, res = self.flush()
        self.assertEqual((code, res["ok"], res.get("action")), (4, False, "pushed-no-pr"), res)
        self.assertEqual(self.posts(), [])
        pushed = git(self.remote, "rev-parse", BRANCH)

        (self.root / "fail").write_text("create")
        code, res = self.flush()
        self.assertEqual((code, res["ok"], res.get("action")), (4, False, "pushed-no-pr"), res)
        self.assertEqual(git(self.remote, "rev-parse", BRANCH), pushed)        # a rerun pushes nothing new
        self.assertEqual(self.buffer.read_text(encoding="utf-8"), EVENT + "\n")

        # main gains another line in the same event file before the next rerun
        other = '{"event": "session_end", "n": 0}'
        events = self.work / "metrics" / "events" / "X-1.jsonl"
        events.parent.mkdir(parents=True)
        events.write_text(other + "\n", encoding="utf-8", newline="\n")
        git(self.work, "add", "metrics")
        git(self.work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "other")
        git(self.work, "push", "-q", "origin", "main")

        (self.root / "fail").unlink()
        code, res = self.flush()
        self.assertEqual((code, res.get("pr")), (0, "https://example.invalid/pull/1"), res)
        self.assertEqual(len(self.posts()), 2)                                 # the failed one and the one that opened the PR
        self.assertEqual(git(self.remote, "show", BRANCH + ":metrics/events/X-1.jsonl").splitlines(), [other, EVENT])

    def test_an_event_file_with_a_conflict_marker_is_not_sent(self) -> None:
        """XAIOS-350 AC1: exit 2 naming file and line; the remote branch and the buffer stay as they were."""
        self.buffer.write_text('{"event": "blocked", "reason": "a\u2028b"}\n', encoding="utf-8")    # one valid line
        code, res = self.flush()
        self.assertEqual(code, 0, res)
        pushed = git(self.remote, "rev-parse", BRANCH)
        content = '{"event": "session_end", "n": 2}\n<<<<<<< HEAD\n{"event": "session_end", "n": 3}\n'
        self.buffer.write_text(content, encoding="utf-8")

        code, res = self.flush()
        self.assertEqual((code, res["ok"], res.get("lines")), (2, False, ["metrics/events/X-1.jsonl:3: <<<<<<< HEAD"]), res)
        self.assertIn("metrics/events/X-1.jsonl:3:", res["error"])
        self.assertEqual(git(self.remote, "rev-parse", BRANCH), pushed)
        self.assertEqual(self.buffer.read_text(encoding="utf-8"), content)


class Audit(FakeGhCase):
    def audit(self):
        # --session: lead_miss records are not part of this test
        return self.script(AUDIT, "--repo", str(self.root), "--skip", "jira", "--skip", "claims", "--skip", "artifacts", "--session", "none")

    def test_audit_reads_merged_prs_through_rest_and_says_when_it_could_not(self) -> None:
        code, res = self.audit()
        self.assertEqual(code, 0)
        self.assertEqual([(f["check"], f["severity"], f["ref"]) for f in res["findings"]], [("merged-before-ci-green", "high", "PR #1")])
        self.assertEqual(res["checked"]["merged_prs"], 1)

        (self.root / "fail").write_text("list")
        code, res = self.audit()
        self.assertFalse(res["ok"])
        self.assertIn("NOT checked", res["checked"].get("github", ""))
        self.assertNotIn("merged_prs", res["checked"])
        self.assertEqual({c[0] for c in self.calls()}, {"api"})


if __name__ == "__main__":
    unittest.main()
