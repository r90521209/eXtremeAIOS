"""Root pytest hooks (XAIOS-104): mark the race-sensitive tests so parallel runs keep them apart.

CI runs ``pytest -n auto --dist loadgroup``. Tests whose node id contains one of RACE_PATTERNS
(file locks, spool, multi-process append, tracker atomicity, gateway/evidence worker tests) get
``race_sensitive`` and the xdist group ``race``: every one of them runs on the same worker, one
after the other, while the rest of the suite is spread over the other workers. A plain
``pytest`` (no xdist) ignores the group and runs everything in order as before.
tests/unit/test_race_sensitive_marker.py checks that this set cannot shrink silently.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

RACE_GROUP = "race"
RACE_PATTERNS = (
    "filelock",
    "evidence_spool",
    "evidence_workers",
    "spool_workers",
    "gateway_workers",
    "test_tracker_local_atomicity",
    "test_two_processes_append_1000_each",
    # Tests that start the helper modules _evidence_workers, _spool_workers, _gateway_workers
    # (their node ids do not contain the helper's name) or other threads/processes on one store:
    "test_four_processes_300_each",
    "test_process_killed_midwrite_flagged_and_append_refuses",
    "test_two_processes_only_one_wins",
    "test_concurrent_same_transaction_writes_once",
)


def is_race_sensitive(nodeid: str) -> bool:
    return any(pattern in nodeid for pattern in RACE_PATTERNS)


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--real-claude", action="store_true", default=False, help="run tests marked real_claude (real claude CLI, spends money)")
    # A command-line option, not an environment variable: build sessions may not set AIOS_* in
    # commands (lead-inbox hook, XAIOS-132), and the lead is the one who runs the D1 real tests.
    parser.addoption(
        "--real-run-dir", default=None,
        help="directory of a recorded real agent run (experiments/d1/runs/<stamp>); enables real_agent tests",
    )  # fmt: skip


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "race_sensitive: file lock / spool / multi-process / atomicity test; runs serially in its own xdist group")
    config.addinivalue_line("markers", "real_agent: needs a recorded real agent run (--real-run-dir); skipped otherwise")
    config.addinivalue_line("markers", "xdist_group(name): tests of one group run on the same xdist worker (--dist loadgroup)")


@pytest.fixture(scope="session")
def real_run_dir(request: pytest.FixtureRequest) -> Path:
    """The run-set directory given with ``--real-run-dir`` (only real_agent tests ask for it)."""
    value = request.config.getoption("--real-run-dir")
    assert value, "--real-run-dir is required for real_agent tests"
    return Path(value).resolve()


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    real_run_dir = config.getoption("--real-run-dir", default=None)
    for item in items:
        if item.get_closest_marker("real_agent") and not real_run_dir:
            item.add_marker(pytest.mark.skip(reason="needs a recorded real run"))
        if is_race_sensitive(item.nodeid):
            item.add_marker(pytest.mark.race_sensitive)
            item.add_marker(pytest.mark.xdist_group(RACE_GROUP))

    skip_real = pytest.mark.skip(reason="needs --real-claude (spends money)")
    if os.environ.get("CI") or not config.getoption("--real-claude"):
        for item in items:
            if "real_claude" in item.keywords:
                item.add_marker(skip_real)
