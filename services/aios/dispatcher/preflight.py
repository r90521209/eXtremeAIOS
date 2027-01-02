"""Dispatcher preflight (canary): ``python -m aios.dispatcher.preflight``.

Spec: docs/specs/dispatcher.md section 4. Two checks always run and are reported together:

1. A real ``claude -p`` is started and its stream-json stdout is read line by line. At the
   first ``system/init`` event the child is killed at once, so no model is called and nothing
   is billed. tracker, erp, gateway and evidence must all be ``connected``.
2. ``scripts/validate_config.py`` must exit 0.

Exit code 0 = pass, non-zero = fail. The JSON result goes to stdout and to
``<data_dir>/<tenant>/dispatcher/preflight.json``.
"""

from __future__ import annotations

import argparse
import json
import os
import queue
import random
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
REQUIRED_SERVERS = ("tracker", "erp", "gateway", "evidence")
DEFAULT_TIMEOUT = 60.0
DEFAULT_TENANT = "demo-tw-mfg"
SETTINGS = "config/runtime/settings.runtime.json"
MAX_ATTEMPTS = 30  # safety bound; the overall timeout is the real limit
BACKOFF = 1.0  # first wait; doubles per attempt up to BACKOFF_CAP
BACKOFF_CAP = 8.0
MIN_PROBE_WINDOW = 10.0  # do not start a retry with less than this left before the deadline
_MODEL_EVENTS = ("assistant", "result")


def _kill_tree(proc: subprocess.Popen[str]) -> None:
    """Kill the child and its descendants on Windows and POSIX."""
    # The group kill runs even when the direct child has exited: MCP servers it started may
    # still be alive in its process group (POSIX).
    if os.name == "nt":
        if proc.poll() is None:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                # Never the caller's stdin: on Windows a child that inherits a pipe with a pending read hangs.
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
            )
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def _pump(stream: Any, out: queue.Queue[str | None]) -> None:
    try:
        for line in stream:
            out.put(line)
    except (OSError, ValueError):
        pass
    finally:
        out.put(None)


def _probe(data_dir: Path, mcp_config: Path | None, timeout: float, claude_bin: str | None = None) -> dict[str, Any]:
    """Run claude until system/init, kill it, and return what init said."""
    result: dict[str, Any] = {
        "claude_code_version": None,
        "mcp_servers": {},
        "model_called": False,
        "failures": [],
    }
    claude = claude_bin or shutil.which("claude")
    if claude is None:
        result["failures"].append("claude executable not found on PATH")
        return result
    cmd = [
        *([sys.executable, claude] if claude.endswith(".py") else [claude]), "-p", "noop", "--output-format", "stream-json", "--verbose",
        "--settings", SETTINGS, "--permission-mode", "dontAsk", "--max-turns", "1",
    ]  # fmt: skip
    if mcp_config is not None:
        cmd += ["--mcp-config", str(mcp_config), "--strict-mcp-config"]
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    env = dict(os.environ)
    env.update(
        AIOS_MODE="runtime",
        AIOS_RUN_ID=f"preflight-{stamp}",
        AIOS_DATA_DIR=str(data_dir),
    )
    # Claude Code emits system/init once its MCP startup wait ends; servers still
    # connecting then show as "pending" (CI, 2.1.341: some server pending on every
    # attempt). Connect all servers in one batch and let the startup wait last as
    # long as this probe may, so init reports each server's real status.
    env.setdefault("MCP_SERVER_CONNECTION_BATCH_SIZE", str(max(10, len(REQUIRED_SERVERS))))
    env.setdefault("CLAUDE_CODE_MCP_STARTUP_WAIT_MS", str(int(timeout * 1000)))
    popen_kwargs: dict[str, Any] = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=REPO_ROOT,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            **popen_kwargs,
        )
    except OSError as exc:
        result["failures"].append(f"cannot start claude: {exc}")
        return result
    lines: queue.Queue[str | None] = queue.Queue()
    threading.Thread(target=_pump, args=(proc.stdout, lines), daemon=True).start()
    init: dict[str, Any] | None = None
    deadline = time.monotonic() + timeout
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                result["failures"].append(
                    f"timed out after {timeout:g}s waiting for system/init"
                )
                break
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty:
                continue
            if line is None:
                result["failures"].append(
                    "claude output ended without a system/init event"
                )
                break
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") in _MODEL_EVENTS:
                result["model_called"] = True
            if event.get("type") == "system" and event.get("subtype") == "init":
                init = event
                break
    finally:
        _kill_tree(proc)
    if init is None:
        return result
    version = init.get("claude_code_version")
    result["claude_code_version"] = version if isinstance(version, str) else None
    servers = {}
    for entry in init.get("mcp_servers") or []:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str):
            servers[entry["name"]] = str(entry.get("status"))
    for name in REQUIRED_SERVERS:
        servers.setdefault(name, "missing")
    result["mcp_servers"] = servers
    for name in REQUIRED_SERVERS:
        if servers[name] != "connected":
            result["failures"].append(
                f"MCP server {name} is {servers[name]}, not connected"
            )
    return result


def check_mcp(
    data_dir: Path, mcp_config: Path | None, timeout: float, claude_bin: str | None = None
) -> dict[str, Any]:
    """Probe until no server is "pending" (fail-closed).

    Claude Code 2.1.345 emits system/init right after the SessionStart hooks finish (about 2 s),
    not after the stdio servers have connected, so on a busy machine some are still "pending". No supported option makes ``-p`` wait (MCP_TIMEOUT does not
    help; MCP_CONNECTION_NONBLOCKING only goes the other way). So when every non-connected
    server is "pending", probe again after a short backoff, each probe killed at init (no model
    call). The backoff grows so a loaded machine gets time to settle; the overall ``timeout``
    bounds the whole loop; no retry starts with less than ``MIN_PROBE_WINDOW`` left (it would be
    cut off before init), the last complete probe is reported instead. "failed"/"missing", timeout, or a still-pending server after the last
    attempt fail.
    """
    deadline = time.monotonic() + timeout
    attempts = 0
    backoff = BACKOFF
    previous: dict[str, Any] | None = None
    while True:
        attempts += 1
        result = _probe(data_dir, mcp_config, max(deadline - time.monotonic(), 1.0), claude_bin)
        if not result["mcp_servers"] and previous is not None and previous["mcp_servers"]:
            # Truncated before init: keep the last complete probe's real statuses.
            result = {
                **previous,
                "failures": [
                    *previous["failures"],
                    f"last attempt timed out before system/init (--timeout {timeout:g}s)",
                ],
            }
            result["attempts"] = attempts
            return result
        result["attempts"] = attempts
        servers = result["mcp_servers"]
        bad = (
            [servers[n] for n in REQUIRED_SERVERS if servers.get(n) != "connected"]
            if servers
            else []
        )
        only_pending = bool(bad) and all(status == "pending" for status in bad)
        if (
            not only_pending
            or attempts >= MAX_ATTEMPTS
            or time.monotonic() + backoff >= deadline
        ):
            return result
        # Jitter: concurrent preflights otherwise retry in lockstep and lose the same race.
        time.sleep(backoff * random.uniform(0.5, 1.5))
        backoff = min(backoff * 2, BACKOFF_CAP)
        if deadline - time.monotonic() < MIN_PROBE_WINDOW:
            # Too little time for a full probe (it would be cut off before init and report
            # nothing): report the last complete probe instead.
            result["failures"].append(
                f"timeout reached ({timeout:g}s); reporting the last complete probe"
            )
            return result
        previous = result


def check_validate(command: str | None, timeout: float = DEFAULT_TIMEOUT) -> dict[str, Any]:
    if command is None:
        argv: Sequence[str] | str = [
            shutil.which("python3") or sys.executable,
            str(REPO_ROOT / "scripts" / "validate_config.py"),
        ]
    elif os.name == "nt":
        argv = command
    else:
        argv = shlex.split(command)
    try:
        proc = subprocess.run(
            argv,
            cwd=REPO_ROOT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
        code = proc.returncode
    except subprocess.TimeoutExpired:
        code = 124
    except OSError:
        code = 127
    return {"ok": code == 0, "exit_code": code}


def _pinned_version() -> str | None:
    path = REPO_ROOT / "config" / "runtime" / "dispatcher.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    pinned = (data.get("preflight") or {}).get("pinned_claude_code_version")
    return None if pinned is None else str(pinned)


def run_preflight(
    data_dir: Path,
    mcp_config: Path | None,
    validate_command: str | None,
    timeout: float,
    claude_bin: str | None = None,
) -> dict[str, Any]:
    """``claude_bin``: the claude executable to probe (default: ``claude`` on PATH; a ``.py`` is run with Python)."""
    mcp = check_mcp(data_dir, mcp_config, timeout, claude_bin)
    validate = check_validate(validate_command, timeout)
    failures: list[str] = list(mcp["failures"])
    pinned = _pinned_version()
    version = mcp["claude_code_version"]
    if pinned is not None and version != pinned:  # an unknown version fails too (fail-closed)
        failures.append(f"claude code version {version} differs from pinned {pinned}")
    if not validate["ok"]:
        failures.append(
            f"validate_config failed with exit code {validate['exit_code']}"
        )
    return {
        "ok": not failures,
        "claude_code_version": version,
        "mcp_servers": mcp["mcp_servers"],
        "validate_config": validate,
        "failures": failures,
        "model_called": mcp["model_called"],
        "attempts": mcp.get("attempts", 1),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aios.dispatcher.preflight")
    parser.add_argument(
        "--data-dir", help="data root (default AIOS_DATA_DIR, else <repo>/var)"
    )
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument(
        "--mcp-config", help="test/ops override: use this MCP config only"
    )
    parser.add_argument(
        "--validate-command", help="test/ops override of the validate command"
    )
    args = parser.parse_args(argv)
    raw = args.data_dir or os.environ.get("AIOS_DATA_DIR")
    data_dir = Path(raw).resolve() if raw else REPO_ROOT / "var"
    tenant = os.environ.get("AIOS_TENANT") or DEFAULT_TENANT
    mcp_config = Path(args.mcp_config).resolve() if args.mcp_config else None
    result = run_preflight(data_dir, mcp_config, args.validate_command, args.timeout)
    text = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True)
    out = data_dir / tenant / "dispatcher" / "preflight.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", encoding="utf-8", newline="") as fh:
        fh.write(text + "\n")
    sys.stdout.buffer.write((text + "\n").encode("utf-8"))
    sys.stdout.flush()
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
