"""XAIOS-351 AC1: the CI shards leave out no integration test, and the workflow runs exactly the shards they make."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

REPO = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location("ci_shard", REPO / "scripts" / "ci_shard.py")
assert _SPEC and _SPEC.loader
ci_shard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(ci_shard)


class CiShards(unittest.TestCase):
    def test_every_integration_file_runs_in_exactly_one_shard_of_the_workflow(self) -> None:
        jobs = yaml.safe_load((REPO / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))["jobs"]
        groups = ci_shard.groups_of(REPO / "tests" / "integration")
        new = {"test_brand_new.py", "brand_new_test.py", "sub/test_brand_new.py"}  # unknown to the table of run times
        with tempfile.TemporaryDirectory() as folder:
            for name in new:
                (Path(folder) / name).parent.mkdir(exist_ok=True)
                (Path(folder) / name).write_text("", encoding="utf-8")
            groups |= ci_shard.groups_of(Path(folder))
        tests = REPO / "tests" / "integration"
        on_disk = {
            path.relative_to(tests).as_posix() for path in tests.rglob("*.py")
            if path.name.startswith("test_") or path.name.endswith("_test.py")
        }
        self.assertFalse(new & set(ci_shard.SECONDS))

        for collector, checks, name in (
            ("quality", "checks", "integration"), ("quality-windows", "checks-windows", "integration-windows")
        ):
            job = jobs[name]
            self.assertEqual(list(job["strategy"]["matrix"]), ["shard"])  # no include / exclude changing the jobs
            shards = job["strategy"]["matrix"]["shard"]
            total = len(shards)
            self.assertEqual(shards, list(range(1, total + 1)))
            (step,) = [s for s in job["steps"] if "ci_shard.py" in s.get("run", "")]
            self.assertNotIn("if", step)
            self.assertEqual(step["env"]["SHARD"], "${{ matrix.shard }}")
            self.assertIn(f'files=$(python3 scripts/ci_shard.py "$SHARD" {total})\n', step["run"])
            self.assertIn("python3 -m pytest $files ", step["run"])
            # The required check waits for every part and accepts nothing but success.
            self.assertEqual(jobs[collector]["needs"], ["changes", checks, name])
            self.assertTrue(jobs[collector]["if"].startswith("always() && "))
            (verdict,) = jobs[collector]["steps"]
            self.assertEqual(verdict["env"], {
                "CHANGES": "${{ needs.changes.result }}", "CHECKS": "${{ needs.%s.result }}" % checks,
                "INTEGRATION": "${{ needs.%s.result }}" % name,
            })
            self.assertEqual(
                verdict["run"].strip().splitlines()[-1],
                '[ "$CHANGES" = success ] && [ "$CHECKS" = success ] && [ "$INTEGRATION" = success ]',
            )

            assigned = ci_shard.assign(groups, total)
            self.assertTrue(all(assigned), assigned)
            self.assertEqual(sorted(f for shard in assigned for f in shard), sorted(on_disk | new))
            # What the step really receives: the script's output for each shard number of the matrix.
            printed = [
                path for shard in shards for path in subprocess.run(
                    [sys.executable, str(REPO / "scripts" / "ci_shard.py"), str(shard), str(total)],
                    capture_output=True, text=True, check=True,
                ).stdout.split()
            ]
            self.assertEqual(sorted(printed), sorted(f"tests/integration/{f}" for f in on_disk))


if __name__ == "__main__":
    unittest.main()
