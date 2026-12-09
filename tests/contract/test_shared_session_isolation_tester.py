"""Tester checks for XAIOS-105: shared read-only server sessions and the pre-seeded erp template.

They prove that (1) a test's copy of the template is isolated from the template and from other
copies, (2) the read-only guards of ``erp_readonly`` / ``harness_readonly`` really fire when a
test writes, and (3) a dead shared server makes later tests fail loudly instead of passing.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
import textwrap
from contextlib import closing
from pathlib import Path

import pytest
from test_erp_server import TENANT, Erp

HERE = Path(__file__).resolve().parent


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _open_ro(database: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)


def _customer_ids(database: Path) -> set[str]:
    with closing(_open_ro(database)) as con:
        return {row[0] for row in con.execute("SELECT id FROM customers")}


def _write_marker(database: Path) -> None:
    with closing(sqlite3.connect(database)) as con, con:
        con.execute("DELETE FROM customers WHERE id = 'C-9001'")


def _erp_in(tmp_path: Path, name: str) -> Erp:
    (tmp_path / name).mkdir()
    return Erp(tmp_path / name)


# --- the template is seeded once and every test gets its own copy ------------------------------
def test_template_holds_the_seeded_rows(erp_template: Path) -> None:
    assert {"C-1001", "C-9001"} <= _customer_ids(erp_template / TENANT / "erp.sqlite")


def test_copies_are_isolated_from_the_template_and_from_each_other(tmp_path: Path, erp_template: Path) -> None:
    template_db = erp_template / TENANT / "erp.sqlite"
    before = _digest(template_db)
    first = _erp_in(tmp_path, "one").seed(erp_template)
    second = _erp_in(tmp_path, "two").seed(erp_template)
    assert len({first.data_root, second.data_root, erp_template}) == 3
    _write_marker(first.database)
    assert "C-9001" not in _customer_ids(first.database)
    assert "C-9001" in _customer_ids(second.database)
    assert _digest(second.database) == before
    assert _digest(template_db) == before


def test_template_survives_a_writing_test_first(tmp_path: Path, erp_template: Path) -> None:
    erp = _erp_in(tmp_path, "w").seed(erp_template)
    _write_marker(erp.database)
    assert "C-9001" not in _customer_ids(erp.database)


def test_template_survives_a_writing_test_second(tmp_path: Path, erp_template: Path) -> None:
    erp = _erp_in(tmp_path, "r").seed(erp_template)
    # After the test above in file order, before it in reversed/shuffled order: both must pass.
    assert "C-9001" in _customer_ids(erp.database)
    assert "C-9001" in _customer_ids(erp_template / TENANT / "erp.sqlite")


def test_template_copy_matches_a_from_scratch_seed(tmp_path: Path, erp_template: Path) -> None:
    scratch = _erp_in(tmp_path, "scratch").seed_from_scratch()

    def dump(database: Path) -> dict[str, list[str]]:
        with closing(_open_ro(database)) as con:
            tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {t: sorted(map(repr, con.execute(f'SELECT * FROM "{t}"').fetchall())) for t in tables}

    assert dump(erp_template / TENANT / "erp.sqlite") == dump(scratch.database)


# --- the read-only guards fire (run in a nested pytest so the failure is observable) -----------
INNER = textwrap.dedent(
    '''
    import sqlite3
    from contextlib import closing

    def test_ok_reader(erp_readonly):
        (r,) = erp_readonly.results([("get_customer", {"customer_id": "C-1001"})])
        assert r["customer"]["id"] == "C-1001"

    def test_erp_writer(erp_readonly):
        with closing(sqlite3.connect(erp_readonly.database)) as con, con:
            con.execute("DELETE FROM customers WHERE id = 'C-9001'")

    def test_erp_file_creator(erp_readonly):
        (erp_readonly.data_root / "stray.txt").write_text("x")

    def test_evidence_ok(harness_readonly):
        assert harness_readonly.call("verify_chain", {"case_id": "../x"})

    def test_evidence_writer(harness_readonly):
        (harness_readonly.data_root / "leak.txt").write_text("x")
    '''
)

DEAD = textwrap.dedent(
    '''
    import mcp.client.stdio as mcp_stdio

    PROCS = []
    _create = mcp_stdio._create_platform_compatible_process

    async def _recording(*args, **kwargs):
        process = await _create(*args, **kwargs)
        PROCS.append(process)
        return process

    mcp_stdio._create_platform_compatible_process = _recording

    def test_a_first(erp_readonly):
        (r,) = erp_readonly.results([("get_customer", {"customer_id": "C-1001"})])
        assert r["customer"]["id"] == "C-1001"

    def test_b_kills_the_server(erp_readonly):
        assert len(PROCS) == 1
        PROCS[0].kill() if hasattr(PROCS[0], "kill") else PROCS[0].terminate()

    def test_c_after_death(erp_readonly):
        (r,) = erp_readonly.results([("get_customer", {"customer_id": "C-1001"})])
        assert r["customer"]["id"] == "C-1001"
    '''
)


def _inner(tmp_path: Path, body: str) -> subprocess.CompletedProcess[str]:
    work = tmp_path / "inner"
    work.mkdir()
    test_file = work / "test_inner.py"
    test_file.write_text(body, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    env["PYTHONPATH"] = os.pathsep.join([str(HERE), str(HERE.parents[1] / "services"), env.get("PYTHONPATH", "")])
    cmd = [sys.executable, "-m", "pytest", "-p", "conftest", "-p", "no:cacheprovider", "-q", "--rootdir", str(work), str(test_file)]
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=240, check=False, cwd=work)


def _summary(output: str) -> str:
    return output.split("short test summary info")[-1]


def test_guards_fire_when_a_readonly_test_writes(tmp_path: Path) -> None:
    done = _inner(tmp_path, INNER)
    out = done.stdout + done.stderr
    summary = _summary(out)
    for name in ("test_erp_writer", "test_erp_file_creator", "test_evidence_writer"):
        assert name in summary, out
    assert "test_evidence_ok" not in summary and "test_ok_reader" not in summary, out
    assert "changed its data" in out and "wrote data" in out, out
    assert done.returncode != 0


def test_dead_shared_server_makes_later_tests_fail_not_pass(tmp_path: Path) -> None:
    done = _inner(tmp_path, DEAD)
    out = done.stdout + done.stderr
    assert done.returncode != 0, out
    assert "test_c_after_death" in _summary(out), out
