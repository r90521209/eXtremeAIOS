"""XAIOS-351 AC1: the CI shards leave out no integration test, and the workflow runs exactly the shards they make."""

from __future__ import annotations

import importlib.util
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
        with tempfile.TemporaryDirectory() as folder:  # a new file the table of run times does not know
            (Path(folder) / "test_brand_new.py").write_text("", encoding="utf-8")
            groups |= ci_shard.groups_of(Path(folder))
        on_disk = {path.name for path in (REPO / "tests" / "integration").rglob("test_*.py")}
        self.assertNotIn("test_brand_new.py", ci_shard.SECONDS)

        for collector, checks, name in (
            ("quality", "checks", "integration"), ("quality-windows", "checks-windows", "integration-windows")
        ):
            job = jobs[name]
            shards = job["strategy"]["matrix"]["shard"]
            total = len(shards)
            self.assertEqual(shards, list(range(1, total + 1)))
            (step,) = [s for s in job["steps"] if "ci_shard.py" in s.get("run", "")]
            self.assertEqual(step["env"]["SHARD"], "${{ matrix.shard }}")
            self.assertIn(f'files=$(python3 scripts/ci_shard.py "$SHARD" {total})\n', step["run"])
            self.assertIn("python3 -m pytest $files ", step["run"])
            # The required check waits for every part and accepts nothing but success.
            self.assertEqual(jobs[collector]["needs"], ["changes", checks, name])
            self.assertTrue(jobs[collector]["if"].startswith("always() && "))

            assigned = ci_shard.assign(groups, total)
            self.assertTrue(all(assigned), assigned)
            self.assertEqual(sorted(f for shard in assigned for f in shard), sorted(on_disk | {"test_brand_new.py"}))


if __name__ == "__main__":
    unittest.main()
