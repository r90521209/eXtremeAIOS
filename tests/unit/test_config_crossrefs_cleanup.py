"""Process hygiene of the concurrent runner in test_config_crossrefs.test_break_is_caught (XAIOS-106).

The runner starts the two validator scripts before the in-process validate() and collects them
after. These tests pin the failure paths of that concurrency: a raising validate(), a script that
outlives the timeout and a script that writes a lot to both pipes must neither leave a child
running, leak a pipe, nor deadlock.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import test_config_crossrefs as xr

_SLEEPER = "import time; time.sleep(120)"
_NOISY = "import sys; sys.stdout.write('o' * 2_000_000); sys.stderr.write('e' * 2_000_000); sys.exit(3)"


def _spawn(code: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-I", "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def test_children_are_killed_and_reaped_when_validate_raises(
    repo_copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutil.copy(xr.LEGACY, repo_copy / "scripts" / "validate_config_legacy.py")
    started: list[subprocess.Popen[bytes]] = []

    def fake_start(script: Path) -> subprocess.Popen[bytes]:
        proc = _spawn(_SLEEPER)
        started.append(proc)
        return proc

    def boom(root: Path, tenant: str | None = None) -> None:
        raise RuntimeError("validate exploded")

    monkeypatch.setattr(xr, "_start", fake_start)
    monkeypatch.setattr(xr, "validate", boom)
    with pytest.raises(RuntimeError, match="validate exploded"):
        xr.test_break_is_caught(xr.CASES[0], repo_copy, None)  # type: ignore[arg-type]
    assert len(started) == 2
    for proc in started:
        assert proc.poll() is not None, "a child is still running after the test failed"
        assert proc.stdout is not None and proc.stdout.closed
        assert proc.stderr is not None and proc.stderr.closed


def test_a_script_past_the_timeout_is_killed_and_the_timeout_surfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    class Impatient(subprocess.Popen[bytes]):
        def communicate(self, input: bytes | None = None, timeout: float | None = None) -> tuple[bytes, bytes]:
            return super().communicate(input, timeout=0.5 if timeout == 180 else timeout)

    proc = Impatient([sys.executable, "-I", "-c", _SLEEPER], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    with pytest.raises(subprocess.TimeoutExpired):
        xr._finish(proc)
    assert proc.poll() is not None
    assert proc.stdout is not None and proc.stdout.closed


def test_exit_code_and_stdout_survive_and_big_stderr_does_not_deadlock() -> None:
    code, out = xr._finish(_spawn(_NOISY))
    assert code == 3
    assert out == b"o" * 2_000_000


def test_pipes_of_an_already_exited_child_are_closed_when_validate_raises(
    repo_copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shutil.copy(xr.LEGACY, repo_copy / "scripts" / "validate_config_legacy.py")
    started: list[subprocess.Popen[bytes]] = []

    def fake_start(script: Path) -> subprocess.Popen[bytes]:
        proc = _spawn("pass")
        proc.wait(timeout=60)  # already exited before validate() raises: poll() is not None
        started.append(proc)
        return proc

    def boom(root: Path, tenant: str | None = None) -> None:
        raise RuntimeError("validate exploded")

    monkeypatch.setattr(xr, "_start", fake_start)
    monkeypatch.setattr(xr, "validate", boom)
    with pytest.raises(RuntimeError, match="validate exploded"):
        xr.test_break_is_caught(xr.CASES[0], repo_copy, None)  # type: ignore[arg-type]
    assert len(started) == 2
    for proc in started:
        assert proc.stdout is not None and proc.stdout.closed
        assert proc.stderr is not None and proc.stderr.closed
