"""sync_main.py carries skip-worktree local overrides across a fast-forward (XAIOS-159)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "sync_main.py"


def git(repo: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True, text=True, check=True,
    )
    return r.stdout.strip()


class SyncMainSkipWorktree(unittest.TestCase):
    def test_skip_worktree_override_survives_fast_forward(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            origin, clone = root / "origin.git", root / "clone"
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
            subprocess.run(["git", "clone", "-q", str(origin), str(clone)], check=True, capture_output=True)
            git(clone, "checkout", "-q", "-B", "main")
            f = clone / "limits.yaml"
            f.write_text("wip_limit: 2\n" + "x: 1\n" * 5 + "other: a\n", encoding="utf-8", newline="\n")
            git(clone, "add", ".")
            git(clone, "commit", "-q", "-m", "init")
            git(clone, "push", "-q", "-u", "origin", "main")
            # local override with the skip-worktree bit
            f.write_text("wip_limit: 3\n" + "x: 1\n" * 5 + "other: a\n", encoding="utf-8", newline="\n")
            git(clone, "update-index", "--skip-worktree", "limits.yaml")
            # upstream changes another line of the same file
            other = root / "other"
            subprocess.run(["git", "clone", "-q", str(origin), str(other)], check=True, capture_output=True)
            (other / "limits.yaml").write_text("wip_limit: 2\n" + "x: 1\n" * 5 + "other: b\n", encoding="utf-8", newline="\n")
            git(other, "commit", "-q", "-a", "-m", "upstream")
            git(other, "push", "-q", "origin", "HEAD:main")

            r = subprocess.run([sys.executable, str(SCRIPT), "--repo", str(clone)], capture_output=True, text=True, check=False)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertEqual(json.loads(r.stdout)["kept_local_overrides"], ["limits.yaml"])
            self.assertEqual(git(clone, "rev-parse", "HEAD"), git(clone, "rev-parse", "origin/main"))
            text = f.read_text(encoding="utf-8")
            self.assertIn("wip_limit: 3", text)
            self.assertIn("other: b", text)
            self.assertTrue(git(clone, "ls-files", "-v", "limits.yaml").startswith("S "))


if __name__ == "__main__":
    unittest.main()
