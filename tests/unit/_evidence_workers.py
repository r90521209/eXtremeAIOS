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
        chain.append(case_id, "decision", actor, "concurrent", data={"w": worker, "i": i})
