"""Child entry points for tester-owned spool tests (spawn)."""

from __future__ import annotations

import os
import sys


def _env(data_root: str, run: str = "r1") -> None:
    os.environ["AIOS_TENANT"] = "t-test"
    os.environ["AIOS_DATA_DIR"] = data_root
    os.environ["AIOS_RUN_ID"] = run
    os.environ.pop("AIOS_MODE", None)


def ingest_final(data_root: str, run_id: str) -> None:
    """ingest(run_id, final=True), retrying the designed retryable LockTimeout."""
    _env(data_root)
    from aios.common.filelock import LockTimeout
    from aios.evidence import spool

    for attempt in range(60):
        try:
            spool.ingest(run_id, final=True)
        except LockTimeout:
            if attempt == 59:
                raise
        else:
            return


def ingest_then_die(data_root: str, run_id: str, die_after_commits: int, final: bool) -> None:
    """Ingest but hard-kill the process after N record commits (lock released by the OS)."""
    _env(data_root)
    from aios.evidence import chain, spool

    real = chain._commit_record
    state = {"n": 0}

    def commit(path, record, *, restamp):
        if state["n"] >= die_after_commits:
            os._exit(9)
        state["n"] += 1
        real(path, record, restamp=restamp)

    chain._commit_record = commit
    spool.ingest(run_id, final=final)
    sys.exit(0)


def die_before_rename(data_root: str, run_id: str) -> None:
    _env(data_root)
    from aios.evidence import spool

    def boom(*_a, **_k):
        os._exit(9)

    spool.os.rename = boom
    spool.ingest(run_id, final=True)


def append_other(data_root: str, case_id: str, count: int) -> None:
    """chain.append on the same case while an ingest is running."""
    _env(data_root, "other")
    from aios.common.filelock import LockTimeout
    from aios.evidence import chain

    for i in range(count):
        for attempt in range(60):
            try:
                chain.append(case_id, "decision", {"type": "service", "id": "o"}, "x", {"i": i})
            except LockTimeout:
                if attempt == 59:
                    raise
            else:
                break
