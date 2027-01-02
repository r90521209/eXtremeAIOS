"""Launch ONE real run of an orchestrator agent (milestone D1 infrastructure).

Arguments and environment come only from ``config/runtime/dispatcher.yaml`` ``launch``
(docs/specs/dispatcher.md sections 2-3); nothing is invented here. Around the run:

- Cost ledger ``experiments/d1/ledger.jsonl`` (created on first run). Before launching, the
  run is refused with exit code 3 when the cumulative cost is already >= ``STOP_USD`` or
  when ``cumulative + per-run max budget > CAP_USD``; the claude executable is not invoked.
- ``AIOS_DATA_DIR`` is always set in the child environment, so the MCP servers started by
  claude from ``.mcp.json`` (which inherit the environment) write under the given data root.
- After the run the evidence spool of the run is ingested with ``final=True`` and a
  ``record.json`` is written to ``experiments/d1/runs/<UTC timestamp>/``.

The claude executable can be overridden with ``--claude`` or the ``AIOS_CLAUDE_BIN``
environment variable (tests use a fake). A path ending in ``.py`` is run with the current
Python interpreter, which is how a fake works on every platform (a Windows ``.cmd`` shim
would cut the multi-line prompt at the first newline).
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
DISPATCHER_YAML = REPO_ROOT / "config" / "runtime" / "dispatcher.yaml"
SCHEMA_PATH = REPO_ROOT / "config" / "runtime" / "run-result.schema.json"
DEFAULT_LEDGER = REPO_ROOT / "experiments" / "d1" / "ledger.jsonl"
DEFAULT_RUNS_DIR = REPO_ROOT / "experiments" / "d1" / "runs"
DEFAULT_TENANT = "demo-tw-mfg"
CLAUDE_BIN_ENV = "AIOS_CLAUDE_BIN"
STOP_USD = 40.0
CAP_USD = 50.0
EXIT_REFUSED = 3
STOP_INGEST_TIMEOUT = 10.0  # the evidence ingest of a run that is being stopped; less than the stop grace time (15 s)
_IN_USE_SECONDS = 5.0  # a reader of the console is through long before; only a file that stays open gets this far

_INGEST = """\
import json, sys
from aios.evidence import chain, spool
run_id, case_id = sys.argv[1], sys.argv[2]
spool.ingest(run_id, final=True)
records = chain.read(case_id, kinds=["guard_denial"])
print(json.dumps({"guard_denials": sum(1 for r in records if r.get("run_id") == run_id)}))
"""


def load_launch_config(path: Path = DISPATCHER_YAML) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {"launch": data["launch"], "orchestrators": data["orchestrators"]}


def _arg_after(args: Sequence[str], flag: str) -> str:
    return str(list(args)[list(args).index(flag) + 1])


def cumulative_usd(ledger: Path, *, case_id: str | None = None, cap_usd: float = CAP_USD) -> float:
    """Sum of the ledger (only the lines of ``case_id`` when given).

    An unreadable line counts as the whole cap ``cap_usd`` (fail closed, refuse).
    """
    if not ledger.is_file():
        return 0.0
    total = 0.0
    for line in ledger.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                entry = json.loads(line)
                value = float(entry["total_cost_usd"])
                line_case = entry.get("case_id")
            except (ValueError, KeyError, TypeError, AttributeError):
                return cap_usd
            if not math.isfinite(value) or value < 0:
                return cap_usd  # NaN, infinity or a negative cost would disable the stop rule
            if case_id is None or line_case == case_id:
                total += value
    return total


def _while_read(action: Callable[[], None]) -> None:
    """Do ``action``; on Windows try again for a while when another process is just reading the file.

    The console reads the dispatcher's files all the time, and Windows refuses to replace or delete an open file.
    Without this the dispatcher would end, and every real-agent case with it.
    """
    deadline = time.monotonic() + _IN_USE_SECONDS
    while True:
        try:
            return action()
        except PermissionError:
            if sys.platform != "win32" or time.monotonic() >= deadline:
                raise
            time.sleep(0.02)


def replace_file(temp: Path, path: Path) -> None:
    """``os.replace`` for a file the console may be reading."""
    _while_read(lambda: os.replace(temp, path))


def remove_file(path: Path) -> None:
    """Delete a file the console may be reading; nothing when it is gone."""
    _while_read(lambda: path.unlink(missing_ok=True))


def running_path(data_dir: Path, tenant: str) -> Path:
    """The marker of the run in progress: written before claude starts, removed once its cost is in the ledger."""
    return Path(data_dir) / tenant / "dispatcher" / "running.json"


def _write_running(path: Path, run_id: str, case_id: str, budget: float, ledger: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    entry = {"run_id": run_id, "case_id": case_id, "max_budget_usd": budget, "ledger": str(ledger.resolve())}
    temp.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    replace_file(temp, path)


def _in_ledger(ledger: Path, run_id: str) -> bool:
    if not ledger.is_file():
        return False
    for line in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            if json.loads(line).get("run_id") == run_id:
                return True
        except (ValueError, AttributeError):
            continue
    return False


def settle_leftover(path: Path, ledger: Path, per_run_usd: float) -> float | None:
    """Charge a run whose process was killed before it wrote its ledger line; the amount added, else ``None``.

    The whole budget of that run is charged (what it spent is unknown). An unreadable marker counts as a full
    ``per_run_usd``. A run that already has its ledger line is not charged again. The marker is removed last.
    """
    if not path.is_file():
        return None
    run_id, case_id, budget = None, None, per_run_usd
    try:
        entry = json.loads(path.read_text(encoding="utf-8"))
        run_id, case_id, value = entry["run_id"], entry["case_id"], float(entry["max_budget_usd"])
        if math.isfinite(value) and value > 0:
            budget = value
    except (OSError, ValueError, KeyError, TypeError):
        pass
    added: float | None = None
    if not (isinstance(run_id, str) and _in_ledger(ledger, run_id)):
        before = cumulative_usd(ledger)
        ledger.parent.mkdir(parents=True, exist_ok=True)
        line = {"time": _utc_now().isoformat(), "run_id": run_id, "case_id": case_id,
                "total_cost_usd": budget, "cumulative_usd": before + budget, "settled_leftover": True}  # fmt: skip
        with ledger.open("a", encoding="utf-8", newline="") as fh:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        added = budget
    remove_file(path)
    return added


def _ingest_spool(run_id: str, case_id: str, env: Mapping[str, str], timeout: float | None) -> int | None:
    """Ingest the run's evidence spool with ``final=True``; the guard denials of the run, ``None`` when it failed."""
    ingest_env = dict(env)
    ingest_env["PYTHONPATH"] = str(REPO_ROOT / "services")
    try:
        ingest = subprocess.run(
            [sys.executable, "-c", _INGEST, run_id, case_id], capture_output=True, text=True, encoding="utf-8",
            env=ingest_env, cwd=REPO_ROOT, check=False, stdin=subprocess.DEVNULL, timeout=timeout,
        )  # fmt: skip
        if ingest.returncode == 0:
            return int(json.loads(ingest.stdout.strip().splitlines()[-1])["guard_denials"])
        print(f"WARNING: evidence ingest failed: {ingest.stderr.strip()}", file=sys.stderr)
    except (OSError, ValueError, TypeError, IndexError, KeyError, subprocess.TimeoutExpired) as exc:
        print(f"WARNING: evidence ingest failed: {exc}", file=sys.stderr)
    return None


def _inline_schema() -> dict[str, Any]:
    """The run-result schema as passed to ``--json-schema``.

    Claude Code 2.1.345 rejects the draft 2020-12 ``$schema`` URI ("no schema with key or ref"),
    so the meta-schema pointer is dropped; the constraints themselves are unchanged.
    """
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    schema.pop("$schema", None)
    return schema


def _run_result_from_text(text: str) -> dict[str, Any] | None:
    """The orchestrator's final JSON object when claude returned it as text, not structured_output.

    Observed with Claude Code 2.1.345 (XAIOS-167): the agent ends with the JSON object its prompt
    asks for, inside the result text, and ``structured_output`` is absent. The last ``{...}``
    block that validates against the run-result schema is used; anything else gives None.
    """
    import jsonschema

    schema = _inline_schema()
    end = text.rfind("}")
    while end != -1:
        start = text.rfind("{", 0, end)
        while start != -1:
            try:
                candidate = json.loads(text[start : end + 1])
            except ValueError:
                start = text.rfind("{", 0, start)
                continue
            if isinstance(candidate, dict):
                try:
                    jsonschema.validate(candidate, schema)
                except jsonschema.ValidationError:
                    return None
                return candidate
            start = text.rfind("{", 0, start)
        end = text.rfind("}", 0, end)
    return None


def _fill(text: str, values: Mapping[str, str]) -> str:
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _claude_command(claude: str | None) -> list[str]:
    """The claude command prefix; a ``.py`` override is run with this interpreter."""
    chosen = claude or os.environ.get(CLAUDE_BIN_ENV) or shutil.which("claude")
    if not chosen:
        raise FileNotFoundError("claude executable not found (set AIOS_CLAUDE_BIN or --claude)")
    return [sys.executable, chosen] if chosen.endswith(".py") else [chosen]


def launch_run(
    case_id: str,
    *,
    process_id: str = "o2c",
    wake_reason: str = "new_case",
    tenant: str = DEFAULT_TENANT,
    data_dir: Path,
    ledger: Path = DEFAULT_LEDGER,
    runs_dir: Path = DEFAULT_RUNS_DIR,
    claude: str | None = None,
    adjustments: str = "無",
    run_id: str | None = None,
    config_path: Path = DISPATCHER_YAML,
    max_budget_usd: float | None = None,
    stop_usd: float = STOP_USD,
    cap_usd: float = CAP_USD,
) -> tuple[int, Path | None]:
    """Run once; return (exit code, record.json path or None when refused).

    ``max_budget_usd`` overrides the per-run budget of the config; ``stop_usd`` / ``cap_usd`` are the ledger
    thresholds (D1 values by default; the D3 dispatcher passes the ones of its ``budget`` section).
    """
    config = load_launch_config(config_path)
    launch = config["launch"]
    per_run = float(_arg_after(launch["args"], "--max-budget-usd")) if max_budget_usd is None else max_budget_usd
    before = cumulative_usd(ledger, cap_usd=cap_usd)
    if before >= stop_usd or before + per_run > cap_usd:
        print(
            f"REFUSED: cumulative cost {before:.2f} USD, per-run budget {per_run:.2f} USD "
            f"(stop at {stop_usd:.0f}, cap {cap_usd:.0f}). The lead must open a HUMAN-INPUT "
            "ticket and wait for the owner; no claude process was started.",
            file=sys.stderr,
        )
        return EXIT_REFUSED, None

    run_id = run_id or "d1-" + _utc_now().strftime("%Y%m%dT%H%M%S%fZ")
    values = {
        "tenant_id": tenant,
        "case_id": case_id,
        "run_id": run_id,
        "wake_reason": wake_reason,
        "orchestrator": config["orchestrators"][process_id],
        "run_result_schema_json": json.dumps(_inline_schema(), separators=(",", ":")),
    }
    values["prompt"] = _fill(launch["prompt_template"], values)
    exe = _claude_command(claude)
    command = [*exe, *(_fill(str(a), values) for a in launch["args"])]
    command[command.index("--max-budget-usd") + 1] = f"{per_run:g}"
    env = dict(os.environ)
    env.update({k: _fill(str(v), values) for k, v in launch["env"].items()})
    env["AIOS_DATA_DIR"] = str(Path(data_dir).resolve())

    version = subprocess.run(
        [*exe, "--version"], capture_output=True, text=True, encoding="utf-8",
        env=env, cwd=REPO_ROOT, check=False, stdin=subprocess.DEVNULL,  # never the dispatcher's own stdin
    ).stdout.strip()  # fmt: skip
    running = running_path(data_dir, tenant)
    _write_running(running, run_id, case_id, per_run, ledger)  # before claude starts: a killed process must not lose it
    result: dict[str, Any] = {}
    out_text, err_text = "", ""
    stamp = started = _utc_now()
    cost: float = per_run  # until a result says otherwise, assume the per-run cap was spent
    denials: int | None = None
    stopped = True  # until the run and its ledger line are through
    try:
        try:
            try:
                proc = subprocess.run(
                    command, capture_output=True, text=True, encoding="utf-8", env=env, cwd=REPO_ROOT,
                    timeout=float(launch["wall_clock_timeout_minutes"]) * 60, check=False, stdin=subprocess.DEVNULL,
                )  # fmt: skip
                out_text, err_text = proc.stdout or "", proc.stderr or ""
                parsed = json.loads(proc.stdout)
                if isinstance(parsed, dict):
                    result = parsed
            except (subprocess.TimeoutExpired, ValueError):
                result = {}
            reported = result.get("total_cost_usd")
            if (
                not isinstance(reported, bool)
                and isinstance(reported, int | float)
                and math.isfinite(reported)
                and reported >= 0
            ):
                cost = float(reported)
        finally:
            # The ledger line is written whatever happens after claude was started (crash,
            # interrupt, unparseable output), so the next launch always sees the money spent.
            stamp = _utc_now()
            ledger.parent.mkdir(parents=True, exist_ok=True)
            line = {
                "time": stamp.isoformat(),
                "run_id": run_id,
                "case_id": case_id,
                "total_cost_usd": cost,
                "cumulative_usd": before + cost,
            }
            with ledger.open("a", encoding="utf-8", newline="") as fh:
                fh.write(json.dumps(line, ensure_ascii=False) + "\n")
            remove_file(running)
        stopped = False
    finally:
        # The evidence is ingested on every way out, also when the dispatcher is being stopped (SIGTERM). A stop that
        # arrives during the ingest kills it: it is run once more (it appends each record only once).
        try:
            denials = _ingest_spool(run_id, case_id, env, STOP_INGEST_TIMEOUT if stopped else None)
        except BaseException:
            _ingest_spool(run_id, case_id, env, STOP_INGEST_TIMEOUT)
            raise
    structured = result.get("structured_output")
    if not isinstance(structured, dict) and result.get("is_error") is False:
        structured = _run_result_from_text(str(result.get("result") or ""))
    outcome = structured.get("outcome") if isinstance(structured, dict) else None

    record = {
        "run_id": run_id,
        "case_id": case_id,
        "wake_reason": wake_reason,
        "claude_code_version": version,
        "model": _arg_after(launch["args"], "--model"),
        "num_turns": result.get("num_turns"),
        "total_cost_usd": cost,
        "is_error": bool(result.get("is_error", True)),
        "subtype": result.get("subtype"),
        "outcome": outcome,
        "guard_denials": denials,
        "adjustments": adjustments,
        "started_at": started.isoformat(),
        "duration_seconds": round((stamp - started).total_seconds(), 1),
    }
    target = runs_dir / stamp.strftime("%Y%m%dT%H%M%S%fZ")
    target.mkdir(parents=True, exist_ok=True)
    path = target / "record.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # Raw claude output, so a failed or unparseable run can be diagnosed without paying again.
    (target / "claude.stdout.txt").write_text(out_text, encoding="utf-8")
    (target / "claude.stderr.txt").write_text(err_text, encoding="utf-8")
    return 0, path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m aios.dispatcher.launch")
    parser.add_argument("case_id")
    parser.add_argument("--process-id", default="o2c")
    parser.add_argument("--wake-reason", default="new_case")
    parser.add_argument("--tenant", default=os.environ.get("AIOS_TENANT") or DEFAULT_TENANT)
    parser.add_argument("--data-dir", required=True, help="data root for all AIOS services")
    parser.add_argument("--ledger", default=str(DEFAULT_LEDGER))
    parser.add_argument("--runs-dir", default=str(DEFAULT_RUNS_DIR))
    parser.add_argument("--claude", help=f"claude executable (default ${CLAUDE_BIN_ENV}, else PATH)")
    parser.add_argument("--adjustments", default="無")
    args = parser.parse_args(argv)
    code, path = launch_run(
        args.case_id,
        process_id=args.process_id,
        wake_reason=args.wake_reason,
        tenant=args.tenant,
        data_dir=Path(args.data_dir),
        ledger=Path(args.ledger),
        runs_dir=Path(args.runs_dir),
        claude=args.claude,
        adjustments=args.adjustments,
    )
    if path is not None:
        print(path)
    return code


if __name__ == "__main__":
    sys.exit(main())
