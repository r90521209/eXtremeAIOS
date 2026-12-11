"""XAIOS-140: ``--dist loadgroup`` must keep tests of one ``xdist_group`` on one worker.

pytest 9.2 + pytest-xdist 3.8.0 silently ignore the group, so the CI groups (race, preflight,
fake-agent-main) stop working. This test runs a tiny pytest project and fails when that happens.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def test_loadgroup_keeps_xdist_group_on_one_worker(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    (project / "pytest.ini").write_text("[pytest]\n", encoding="utf-8", newline="")
    workers = tmp_path / "workers"
    workers.mkdir()
    (project / "test_grouped.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "import pytest\n"
        "pytestmark = pytest.mark.xdist_group('g1')\n"
        f"OUT = Path({str(workers)!r})\n"
        "@pytest.mark.parametrize('i', range(4))\n"
        "def test_member(i):\n"
        "    (OUT / str(i)).write_text(os.environ['PYTEST_XDIST_WORKER'])\n",
        encoding="utf-8",
        newline="",
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-n",
            "2",
            "--dist",
            "loadgroup",
            "-v",
            "-p",
            "no:cacheprovider",
            "--rootdir",
            str(project),
            "-c",
            str(project / "pytest.ini"),
        ],
        cwd=project,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    passed = [
        ln for ln in proc.stdout.splitlines() if " PASSED" in ln and "test_member" in ln
    ]
    assert len(passed) == 4 and all("@g1" in ln for ln in passed), proc.stdout
    recorded = {p.read_text(encoding="utf-8") for p in workers.iterdir()}
    assert len(list(workers.iterdir())) == 4 and len(recorded) == 1, recorded
