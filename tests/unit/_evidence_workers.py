"""Child-process entry points for the evidence concurrency test (spawn context)."""

from __future__ import annotations

import os


def append_many(data_root: str, worker: int, count: int, case_id: str) -> None:
    os.environ["AIOS_TENANT"] = "t-test"
    os.environ["AIOS_DATA_DIR"] = data_root
    os.environ["AIOS_RUN_ID"] = f"w{worker}"
    from aios.evidence import chain

    actor = {"type": "service", "id": f"worker-{worker}"}
    for i in range(count):
        append_with_retry(chain, case_id, actor, "concurrent", {"w": worker, "i": i})


def append_with_retry(chain, case_id, actor, summary, data, tries: int = 60) -> None:
    """LockTimeout is the designed retryable outcome and writes nothing, so retrying is safe."""
    from aios.common.filelock import LockTimeout

    for attempt in range(tries):
        try:
            chain.append(case_id, "decision", actor, summary, data=data)
        except LockTimeout:
            if attempt == tries - 1:
                raise
        else:
            return
