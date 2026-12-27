"""XAIOS-210 (PB-6) AC2: the real-agent demo command no longer refuses to start because of the year.

One test (D45). It runs the command's own pre-start check as if it were 2028, with the run step replaced, so no
real agent (no ``claude`` CLI, no model cost) is started.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import run_pb_demo


class _In2028(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
        return cls(2028, 3, 1, 9, 0, tzinfo=tz or UTC)


def test_ac2_demo_does_not_refuse_in_a_later_year(monkeypatch: Any, capsys: Any) -> None:
    started: list[str] = []
    monkeypatch.setattr(run_pb_demo, "datetime", _In2028)
    monkeypatch.setattr(run_pb_demo, "run_demo", lambda name, *_a, **_k: started.append(name) or 0)

    assert run_pb_demo.main([]) == 0
    assert started == ["pb"], "the command must reach the run step in 2028"
    assert "RESULT: FAIL" not in capsys.readouterr().out
