"""XAIOS-210 (PB-6) AC2: the real-agent demo command no longer refuses to start because of the year.

One test (D45). It runs the command's own pre-start check as if it were 2028, with the run step replaced, so no
real agent (no ``claude`` CLI, no model cost) is started. It lives here so that CI runs it.
"""

from __future__ import annotations

import importlib.util
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REAL_AGENT = Path(__file__).resolve().parents[1] / "real_agent"


class _In2028(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
        return cls(2028, 3, 1, 9, 0, tzinfo=tz or UTC)


def _load_demo() -> Any:
    sys.path.insert(0, str(REAL_AGENT))
    try:
        spec = importlib.util.spec_from_file_location("run_pb_demo_year_check", REAL_AGENT / "run_pb_demo.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(REAL_AGENT))
    return module


def test_ac2_demo_does_not_refuse_in_a_later_year(monkeypatch: Any, capsys: Any) -> None:
    demo = _load_demo()
    started: list[str] = []
    monkeypatch.setattr(demo, "datetime", _In2028)
    monkeypatch.setattr(demo, "run_demo", lambda name, *_a, **_k: started.append(name) or 0)

    assert demo.main([]) == 0
    assert started == ["pb"], "the command must reach the run step in 2028"
    assert "RESULT: FAIL" not in capsys.readouterr().out
