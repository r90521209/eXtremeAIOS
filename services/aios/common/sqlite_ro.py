"""The read-only connection to a SQLite file that other processes write (XAIOS-357).

Every service reads the databases of the others through :func:`connect_readonly`: the file is opened with
``mode=ro`` and no other database can be attached, so SQLite itself rejects every write.

A read-only connection has one failure a writing one does not have. When another process rolls a transaction back
(every simulation of the gateway ends that way), a reader may see its journal file and then, a moment later, neither
a lock nor the journal. SQLite then assumes that the writer died and the database needs recovery, which a read-only
connection may not do: ``SQLITE_READONLY_ROLLBACK``, "attempt to write a readonly database". Nothing is wrong with the
data, and the lock timeout does not help, because SQLite does not wait for this. So a statement that fails this way is
run again for up to ``RETRY_SECONDS``. It is safe: the failure comes before the statement reads anything. No other
error is repeated.

When a writer really died in the middle of a commit, the journal stays until a connection that may write opens the
database; a read-only one then fails with the same error after ``RETRY_SECONDS``.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

__all__ = ["connect_readonly"]

BUSY_TIMEOUT_SECONDS = 5.0  # technical lock timeout, the default of the sqlite3 module; not a business threshold
RETRY_SECONDS = 5.0
_PAUSE_SECONDS = 0.01


class _Cursor(sqlite3.Cursor):
    def execute(self, sql: str, parameters: Any = (), /) -> Any:
        deadline = time.monotonic() + RETRY_SECONDS
        while True:
            try:
                return super().execute(sql, parameters)
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", None)
                if code != sqlite3.SQLITE_READONLY_ROLLBACK or time.monotonic() >= deadline:
                    raise
            time.sleep(_PAUSE_SECONDS)


class _Connection(sqlite3.Connection):
    def cursor(self, factory: Any = _Cursor) -> Any:
        return super().cursor(factory)

    def execute(self, sql: str, parameters: Any = (), /) -> Any:  # the original does not go through ``_Cursor``
        return self.cursor().execute(sql, parameters)


def connect_readonly(path: Path, timeout: float = BUSY_TIMEOUT_SECONDS) -> sqlite3.Connection:
    """Open ``path``, which must exist, for reading only. The caller closes the connection."""
    connection = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=timeout, factory=_Connection)
    # mode=ro covers only the opened file: ATTACH reopens it (or any other file) writable,
    # and VACUUM INTO attaches its target. SQL cannot raise this limit again.
    connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    return connection
