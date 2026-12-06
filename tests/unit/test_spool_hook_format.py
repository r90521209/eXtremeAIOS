"""XAIOS-30: the spool written by the real hooks can be ingested (no format drift)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from aios.common import context
from aios.evidence import chain, spool

REPO = Path(__file__).resolve().parents[2]


def run_hook(script: Path, project: Path, payload: dict, env_extra: dict[str, str]) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("AIOS_", "CLAUDE_"))}
    env["CLAUDE_PROJECT_DIR"] = str(project)
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, "-I", "-X", "utf8", str(script)],
        input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )


def test_real_hook_output_is_ingested(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = tmp_path / "proj"
    (project / "config" / "agents").mkdir(parents=True)
    shutil.copy(REPO / "config" / "agents" / "roster.yaml", project / "config" / "agents" / "roster.yaml")
    shutil.copytree(REPO / ".claude" / "hooks", project / ".claude" / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    hooks = project / ".claude" / "hooks"
    env = {
        "AIOS_MODE": "runtime",
        "AIOS_TENANT": "t-test",
        "AIOS_RUN_ID": "r1",
        "AIOS_CASE_ID": "C-1",
        "AIOS_DATA_DIR": str(project / "var"),
    }
    trace = run_hook(
        hooks / "posttool_trace.py",
        project,
        {
            "tool_name": "mcp__erp__get_order",
            "tool_input": {"case_id": "C-1", "doc_id": "訂單-001"},
            "tool_response": {"customer": "台灣製造股份有限公司"},
            "tool_use_id": "tu-1",
            "session_id": "s-1",
        },
        env,
    )
    assert trace.returncode == 0, trace.stderr
    guard = run_hook(
        hooks / "pretool_guard.py",
        project,
        {"tool_name": "Bash", "tool_input": {"command": "ls"}, "session_id": "s-1"},
        env,
    )
    assert guard.returncode == 2, guard.stderr
    spool_file = project / "var" / "t-test" / "spool" / "r1.jsonl"
    assert spool_file.is_file()

    monkeypatch.setenv("AIOS_TENANT", "t-test")
    monkeypatch.setenv("AIOS_DATA_DIR", str(project / "var"))
    monkeypatch.setenv("AIOS_RUN_ID", "r1")
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    try:
        result = spool.ingest("r1", final=True)
        assert (result.appended, result.malformed) == (2, 0)
        recs = chain.read("C-1")
        assert sorted(r["kind"] for r in recs) == ["guard_denial", "tool_call"]
        assert chain.verify("C-1").ok
        assert chain.read("_platform") == []
    finally:
        context._reset_for_tests()
