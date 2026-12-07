"""Child-process entry point for the spool concurrency test (spawn context)."""

from __future__ import annotations

import os


def ingest_final(data_root: str, run_id: str, tries: int = 60) -> None:
    os.environ["AIOS_TENANT"] = "t-test"
    os.environ["AIOS_DATA_DIR"] = data_root
    os.environ["AIOS_RUN_ID"] = "worker"
    os.environ.pop("AIOS_MODE", None)
    from aios.common.filelock import LockTimeout
    from aios.evidence import spool

    for attempt in range(tries):
        try:
            spool.ingest(run_id, final=True)
        except LockTimeout:
            # The designed retryable outcome; nothing was changed, so retrying is safe.
            if attempt == tries - 1:
                raise
        else:
            return
