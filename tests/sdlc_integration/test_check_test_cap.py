"""check_test_cap.py must count tests/integration (XAIOS-139)."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "check_test_cap.py"


class CheckTestCapCountsIntegration(unittest.TestCase):
    def test_integration_tests_are_counted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("unit", "contract", "sdlc_integration"):
                (root / "tests" / name).mkdir(parents=True)
            integ = root / "tests" / "integration"
            integ.mkdir(parents=True)
            (integ / "test_one.py").write_text("def test_one():\n    assert True\n", encoding="utf-8")
            out = subprocess.run(
                [sys.executable, str(SCRIPT)], cwd=root, capture_output=True, text=True, check=False
            )
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn("pytest 1", out.stdout)


if __name__ == "__main__":
    unittest.main()
