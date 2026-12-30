"""Shared helpers for X3 AIOS Claude Code hooks. Standard library only.

Hooks are the deterministic layer around the agents: they run on every tool call,
cannot be talked out of anything, and write to a spool that the evidence service ingests.
In build mode (AIOS_MODE not runtime/assurance) nothing is spooled (XAIOS-15, XAIOS-12).

AIOS_MODE is compared case-sensitively. Unset means build. Any value other than exactly
build, runtime or assurance (wrong case, empty, padded, "dev", ...) is invalid: the guard
then applies the strictest rules (runtime lockdown plus the build-mode G5) and nothing is
spooled (decision D27, XAIOS-28).
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
from pathlib import Path

PROJECT_DIR = Path(os.environ.get("CLAUDE_PROJECT_DIR") or Path(__file__).resolve().parents[2])
TENANT = os.environ.get("AIOS_TENANT", "demo-tw-mfg")
MODE = os.environ.get("AIOS_MODE", "build")  # build | runtime | assurance (case-sensitive)
VALID_MODES = ("build", "runtime", "assurance")
LOCKED_MODES = ("runtime", "assurance")
MODE_INVALID = MODE not in VALID_MODES  # D27: treated with the strictest rules, never spooled
RUN_ID = os.environ.get("AIOS_RUN_ID", "adhoc")
CASE_ID = os.environ.get("AIOS_CASE_ID", "_platform")

AIOS_SERVERS = ("tracker", "erp", "gateway", "evidence")
MCP_RE = re.compile(r"^mcp__(?P<server>[A-Za-z0-9-]+)__(?P<tool>.+)$")
# Call arguments kept in `tool_call` and `tool_intent` records; rule R5 matches records by them.
KEY_NAMES = (
    "case_id", "item_id", "step_item_id", "action_id", "action_type", "to_status", "doc_type", "doc_id", "subagent_type",
)


def now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds")


def parse_mcp(tool_name: str):
    """Return (server, tool) for an MCP tool name, else (None, None)."""
    m = MCP_RE.match(tool_name or "")
    return (m.group("server"), m.group("tool")) if m else (None, None)


def call_keys(tool_input: dict) -> dict:
    return {k: tool_input.get(k) for k in KEY_NAMES if k in tool_input}


def load_roster() -> dict:
    """Parse config/agents/roster.yaml into {agent_id: {"kind", "actions"}}.

    Uses PyYAML when available; otherwise a minimal parser for the flow-style
    layout used in this repository. A roster that cannot be read yields {} and the
    guard then fails closed in runtime mode.
    """
    path = PROJECT_DIR / "config" / "agents" / "roster.yaml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        import yaml  # type: ignore

        doc = yaml.safe_load(text) or {}
        out = {}
        for kind in ("orchestrators", "agents", "verifiers"):
            for entry in doc.get(kind, []) or []:
                out[entry["id"]] = {"kind": kind, "actions": list(entry.get("actions") or [])}
        return out
    except ImportError:
        out, current, kind = {}, None, None
        for line in text.splitlines():
            s = line.strip()
            if s in ("orchestrators:", "agents:", "verifiers:"):
                kind = s[:-1]
            elif s.startswith("- id:"):
                current = s.split(":", 1)[1].strip()
                out[current] = {"kind": kind, "actions": []}
            elif s.startswith("actions:") and current:
                inner = s.split("[", 1)[1].split("]", 1)[0] if "[" in s else ""
                out[current]["actions"] = [a.strip() for a in inner.split(",") if a.strip()]
        return out


def spool_dir() -> Path:
    data_root = os.environ.get("AIOS_DATA_DIR")  # same data root as services/aios/common/context.py
    d = (Path(data_root) if data_root else PROJECT_DIR / "var") / TENANT / "spool"
    d.mkdir(parents=True, exist_ok=True)
    return d


def digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()


def spool(kind: str, hook_input: dict, summary: str, data: dict) -> None:
    """Append one record to the per-run spool file. The evidence service turns spool
    lines into hash-chained evidence records (docs/specs/evidence-service.md).

    Only when AIOS_MODE is exactly runtime or assurance. In build mode (unset or build)
    and for an invalid value (empty, wrong case, any other value; D27) this is a no-op,
    so parallel worktrees never share a spool.
    """
    if MODE not in ("runtime", "assurance"):
        return
    agent = hook_input.get("agent_type")
    record = {
        "ts": now(),
        "tenant_id": TENANT,
        "case_id": CASE_ID,
        "run_id": RUN_ID,
        "actor": {
            "type": "agent" if agent else "service",
            "id": agent or "main-session",
            "session_id": hook_input.get("session_id"),
        },
        "kind": kind,
        "summary": summary[:500],
        "data": data,
    }
    with open(spool_dir() / f"{RUN_ID}.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
