"""aios.common.config: validate(), load_for_service() and startup_or_exit().

Every test works on a temporary copy of the repository (the ``repo_copy`` fixture); the
tenant comes from AIOS_TENANT through the run context. Nothing writes to var/ or opens a port.
"""

from __future__ import annotations

import dataclasses
import inspect
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from aios.common import config as config_module
from aios.common import context
from aios.common.config import (
    SDLC_AGENTS,
    Config,
    ConfigInvalid,
    Report,
    load_for_service,
    startup_or_exit,
    validate,
)

TENANT = "demo-tw-mfg"


@pytest.fixture(autouse=True)
def _tenant_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield
    context._reset_for_tests()


def _edit(root: Path, rel: str, old: str, new: str) -> None:
    path = root / rel
    text = path.read_text(encoding="utf-8")
    assert old in text
    path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="")


def _break_action(root: Path) -> None:
    _edit(root, "config/processes/o2c/process.yaml", "actions: [quote.issue, message.send]", "actions: [no.such.action]")


def _break_missing_tenant(root: Path) -> None:
    # Same effect as a missing tenant directory: the context names a tenant that has no folder.
    shutil.rmtree(root / "config" / "tenants" / TENANT)


def _break_yaml(root: Path) -> None:
    (root / "config" / "runtime" / "dispatcher.yaml").write_text("a: [unclosed\n", encoding="utf-8", newline="")


def test_validate_clean_copy_and_paths_are_root_relative(repo_copy: Path) -> None:
    report = validate(repo_copy, TENANT)
    assert isinstance(report, Report)
    assert report.errors == []
    assert all(str(repo_copy) not in w for w in report.warnings)


def test_validate_twice_has_no_carry_over(repo_copy: Path) -> None:
    _break_action(repo_copy)
    first = validate(repo_copy, TENANT)
    second = validate(repo_copy, TENANT)
    assert first.errors and first.errors == second.errors
    assert first.warnings == second.warnings
    assert first is not second


def test_validate_does_not_leak_messages_between_roots(repo_copy: Path) -> None:
    bad = validate(repo_copy, "no-such-tenant")
    assert bad.errors
    good = validate(repo_copy, TENANT)
    assert good.errors == []


def test_sdlc_agents_are_the_original_six() -> None:
    assert {"architect", "developer", "reporter", "requirements-analyst", "reviewer", "tester"} == set(SDLC_AGENTS)


def test_load_for_service_returns_frozen_config(repo_copy: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = load_for_service(root=repo_copy)
    assert isinstance(cfg, Config)
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.platform = {}  # type: ignore[misc]
    assert {"tracker", "erp", "gateway", "evidence"} <= set(cfg.contracts)
    assert all(isinstance(v, frozenset) for v in cfg.contracts.values())
    assert "o2c" in cfg.processes
    assert {"proc", "steps", "actions"} <= set(cfg.processes["o2c"])
    assert cfg.roster
    assert {"tenant", "approvals", "autonomy", "business_rules"} <= set(cfg.tenant)
    assert cfg.tenant["tenant"]["tenant"]["id"] == TENANT
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "WARN  tenant demo-tw-mfg" in captured.err


def test_load_for_service_has_no_tenant_parameter() -> None:
    assert "tenant" not in inspect.signature(load_for_service).parameters
    assert "tenant" not in inspect.signature(startup_or_exit).parameters
    assert not hasattr(config_module, "TENANT")


@pytest.mark.parametrize(
    ("breaker", "expected"),
    [
        (_break_action, "unknown action 'no.such.action'"),
        (_break_missing_tenant, "missing file: config/tenants/demo-tw-mfg/tenant.yaml"),
        (_break_yaml, "cannot parse config"),
    ],
)
def test_invalid_config_refuses_to_start(
    repo_copy: Path, capsys: pytest.CaptureFixture[str], breaker, expected: str
) -> None:
    breaker(repo_copy)
    with pytest.raises(ConfigInvalid) as info:
        load_for_service(root=repo_copy)
    assert isinstance(info.value.report, Report)
    assert info.value.report.errors
    capsys.readouterr()
    with pytest.raises(SystemExit) as exit_info:
        startup_or_exit(root=repo_copy)
    assert exit_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    expected_err = "".join(f"ERROR {e}\n" for e in info.value.report.errors)
    assert captured.err.endswith(expected_err)
    assert "ERROR config validation crashed" not in captured.err
    assert expected in captured.err.replace("\\", "/")


def test_validator_crash_fails_closed(repo_copy: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _edit(repo_copy, "config/processes/o2c/process.yaml", "process_id: o2c", "# process_id removed")
    script = repo_copy / "scripts" / "validate_config.py"
    proc = subprocess.run(
        [sys.executable, "-I", str(script)], cwd=repo_copy, capture_output=True, timeout=180, check=False
    )
    assert proc.returncode != 0
    with pytest.raises(SystemExit) as exit_info:
        startup_or_exit(root=repo_copy)
    assert exit_info.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ERROR config validation crashed: KeyError: " in captured.err


def test_startup_or_exit_returns_config_when_valid(repo_copy: Path) -> None:
    assert isinstance(startup_or_exit(root=repo_copy), Config)
