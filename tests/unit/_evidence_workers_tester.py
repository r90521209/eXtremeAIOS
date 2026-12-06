"""Child entry points for tester-owned evidence tests (spawn)."""

from __future__ import annotations

import os


def append_many(data_root: str, worker: int, count: int, case_id: str) -> None:
    os.environ["AIOS_TENANT"] = "t-test"
    os.environ["AIOS_DATA_DIR"] = data_root
    os.environ["AIOS_RUN_ID"] = f"w{worker}"
    from aios.evidence import chain

    actor = {"type": "service", "id": f"w{worker}"}
    from _evidence_workers import append_with_retry

    for i in range(count):
        append_with_retry(chain, case_id, actor, "c", {"w": worker, "i": i})


def append_then_die_midwrite(data_root: str, case_id: str) -> None:
    """Append one valid record, then write half a line while holding the lock and die."""
    os.environ["AIOS_TENANT"] = "t-test"
    os.environ["AIOS_DATA_DIR"] = data_root
    os.environ["AIOS_RUN_ID"] = "dead"
    from aios.common import context
    from aios.common.filelock import FileLock
    from aios.evidence import chain

    chain.append(case_id, "decision", {"type": "service", "id": "d"}, "ok")
    path = context.get_context().data_dir / "evidence" / f"{case_id}.jsonl"
    FileLock(path, timeout=5).acquire()
    with open(path, "ab") as handle:
        handle.write(b'{"action_id":null,"actor":{"id":"d","ty')
        handle.flush()
        os.fsync(handle.fileno())
    os._exit(0)  # killed while holding the lock; partial last line remains
