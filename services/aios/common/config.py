"""Validate X3 AIOS configuration: schemas and cross-references.

This module holds every check that used to live in ``scripts/validate_config.py``. The script
is now a thin shell around :func:`validate`; services call :func:`load_for_service` (or
:func:`startup_or_exit`) at startup so that both use the same rules and a service refuses
to start on an invalid configuration (CONSTITUTION sections 4 and 5).

There is no mutable module-level state: every call of :func:`validate` collects its messages
in a fresh :class:`Report`. Message paths are relative to ``root`` in POSIX form.

Public API: ``validate``, ``Report``, ``Config``, ``ConfigInvalid``, ``load_for_service``,
``startup_or_exit``, ``SDLC_AGENTS`` and the check helpers ``load``, ``check_schema``,
``frontmatter``, ``tool_list``, ``check_sdlc_agent``, ``validate_platform``,
``validate_processes``, ``validate_roster``, ``validate_tenant``, ``validate_scenarios``.
Requires: pyyaml, jsonschema.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml
from jsonschema import Draft202012Validator

from aios.common.context import REPO_ROOT, get_context

__all__ = [
    "SDLC_AGENTS",
    "Config",
    "ConfigInvalid",
    "Report",
    "check_schema",
    "check_sdlc_agent",
    "frontmatter",
    "load",
    "load_for_service",
    "startup_or_exit",
    "tool_list",
    "validate",
    "validate_platform",
    "validate_processes",
    "validate_roster",
    "validate_scenarios",
    "validate_tenant",
]

# Agents of the SDLC development framework (they build this repository; they are not runtime
# agents). They are not in the roster, but they must not be able to reach the product.
SDLC_AGENTS = frozenset({"architect", "developer", "reporter", "requirements-analyst", "reviewer", "tester"})


@dataclass
class Report:
    """Validation messages in the order they were found."""

    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class ConfigInvalid(Exception):
    """The configuration has at least one error; the service must not start."""

    def __init__(self, report: Report) -> None:
        super().__init__("; ".join(report.errors) or "invalid configuration")
        self.report = report


class _Check:
    """One validation run: the repository root and the report being filled."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.report = Report()

    def err(self, msg: str) -> None:
        self.report.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.report.warnings.append(msg)


def load(ck: _Check, path: Path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh) if path.suffix == ".json" else yaml.safe_load(fh)
    except FileNotFoundError:
        ck.err(f"missing file: {path.relative_to(ck.root)}")
    except Exception as exc:  # noqa: BLE001
        ck.err(f"cannot parse {path.relative_to(ck.root)}: {exc}")
    return None


def check_schema(ck: _Check, doc, schema_name: str, label: str) -> None:
    schema = load(ck, ck.root / "config" / "schemas" / schema_name)
    if doc is None or schema is None:
        return
    for e in sorted(Draft202012Validator(schema).iter_errors(doc), key=lambda e: list(e.path)):
        loc = "/".join(str(p) for p in e.path) or "<root>"
        ck.err(f"{label}: schema violation at {loc}: {e.message}")


def frontmatter(ck: _Check, path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    if not m:
        ck.err(f"{path.relative_to(ck.root)}: no YAML frontmatter")
        return {}
    try:
        return yaml.safe_load(m.group(1)) or {}
    except Exception as exc:  # noqa: BLE001
        ck.err(f"{path.relative_to(ck.root)}: bad frontmatter: {exc}")
        return {}


def tool_list(fm: dict) -> list[str]:
    tools = fm.get("tools", "")
    if isinstance(tools, list):
        return [str(t).strip() for t in tools]
    # split on commas that are not inside parentheses
    return [t.strip() for t in re.split(r",\s*(?![^()]*\))", str(tools)) if t.strip()]


def check_sdlc_agent(ck: _Check, stem: str, fm: dict) -> None:
    """An SDLC development agent: not a runtime agent, and no way into the product."""
    where = f".claude/agents/{stem}.md"
    tools = tool_list(fm)
    if not tools or "*" in tools:
        ck.err(f"{where}: SDLC agent needs an explicit `tools` allowlist (never `*`, never inherit all tools)")
    for t in tools:
        if t.startswith("mcp__"):
            ck.err(f"{where}: SDLC agent must not have MCP tool '{t}'")
        if t == "Agent" or t.startswith("Agent("):
            ck.err(f"{where}: SDLC agent must not have the Agent tool")
    for key in ("mcpServers", "hooks"):
        if key in fm:
            ck.err(f"{where}: SDLC agent must not define `{key}` in its frontmatter")


def validate_platform(ck: _Check):
    platform = load(ck, ck.root / "config" / "platform.yaml") or {}
    contracts = {}
    for server in (platform.get("mcp_servers") or {}):
        doc = load(ck, ck.root / "contracts" / f"{server}.tools.yaml")
        if doc:
            if doc.get("server") != server:
                ck.err(f"contracts/{server}.tools.yaml: server name mismatch")
            contracts[server] = set((doc.get("tools") or {}).keys())
    mcp = load(ck, ck.root / ".mcp.json") or {}
    for server in contracts:
        if server not in (mcp.get("mcpServers") or {}):
            ck.err(f".mcp.json: server '{server}' from platform.yaml is not configured")
    return platform, contracts


def _check_acyclic(ck: _Check, pid: str, steps: dict) -> None:
    state: dict[str, int] = {}

    def visit(n: str) -> None:
        if state.get(n) == 1:
            ck.err(f"{pid}: dependency cycle through '{n}'")
            return
        if state.get(n) == 2:
            return
        state[n] = 1
        for d in steps[n]["depends_on"]:
            if d in steps:
                visit(d)
        state[n] = 2

    for n in steps:
        visit(n)


def _fact_in_schema(path: Any, facts_schema: dict) -> bool:
    parts = path.split(".") if isinstance(path, str) else []
    if len(parts) != 3 or parts[0] != "case":
        return False
    props = ((facts_schema.get("properties") or {}).get(parts[1]) or {}).get("properties") or {}
    return parts[2] in props


def _check_erp_check(ck: _Check, where: str, clause: dict, facts_schema: dict, erp_inputs: dict) -> None:
    """D51: every skip_when clause names the ERP read that confirms the fact the tracker is about to trust."""
    check = clause.get("erp_check")
    if not isinstance(check, dict):
        ck.err(f"{where}: skip_when clause on '{clause.get('fact')}' has no erp_check (D51)")
        return
    read, args = check.get("read"), check.get("args")
    if read not in erp_inputs:
        ck.err(f"{where}: erp_check read '{read}' is not an ERP tool in contracts/erp.tools.yaml")
    if not isinstance(args, dict) or not isinstance(check.get("field"), str) or not check["field"]:
        ck.err(f"{where}: erp_check needs args (a mapping) and field (a path in the read result)")
        return
    for name, value in args.items():
        if read in erp_inputs and name not in erp_inputs[read]:
            ck.err(f"{where}: erp_check arg '{name}' is not an input of ERP tool '{read}'")
        if isinstance(value, dict) and not (set(value) == {"fact"} and _fact_in_schema(value["fact"], facts_schema)):
            ck.err(f"{where}: erp_check arg '{name}' must be a literal or {{fact: case.<group>.<name>}} in the facts schema")


def _check_complete_check(ck: _Check, step: str, index: int, check: Any, facts_schema: dict, erp_inputs: dict) -> None:
    """D70: a completion check reads the ERP and compares one field with exactly one expected value."""
    where = f"{step}: complete_check[{index}]"
    if not isinstance(check, dict):
        ck.err(f"{where} must be a mapping (D70)")
        return
    read, args = check.get("read"), check.get("args")
    if read not in erp_inputs:
        ck.err(f"{where} read '{read}' is not an ERP tool in contracts/erp.tools.yaml (D70)")
    if not isinstance(args, dict) or not isinstance(check.get("field"), str) or not check["field"]:
        ck.err(f"{where} needs args (a mapping) and field (a path in the read result) (D70)")
    else:
        for name, value in args.items():
            if read in erp_inputs and name not in erp_inputs[read]:
                ck.err(f"{where} arg '{name}' is not an input of ERP tool '{read}' (D70)")
            if isinstance(value, dict) and not (
                set(value) == {"fact"} and _fact_in_schema(value["fact"], facts_schema)
            ):
                ck.err(f"{where} arg '{name}' must be a literal or {{fact: case.<group>.<name>}} in the facts schema (D70)")
    if ("equals" in check) == ("equals_case_id" in check):
        ck.err(f"{where} needs exactly one of equals and equals_case_id (D70)")


def _check_invariant_exception(
    ck: _Check, step: dict, where: str, declared: Any, actions: dict, exception_types: set[str]
) -> None:
    """D55 (5): which exception a rejection by one invariant of one of the step's actions calls for."""
    if not isinstance(declared, dict):
        ck.err(f"{where} must be a mapping")
        return
    action, invariant = declared.get("action"), declared.get("invariant")
    if action not in (step.get("actions") or []) or action not in actions:
        ck.err(f"{where} action '{action}' is not an action of the step")
    elif invariant not in {entry.get("id") for entry in actions[action].get("invariants") or []}:
        ck.err(f"{where} invariant '{invariant}' is not an invariant of {action} in the action catalog")
    if declared.get("exception_type") not in exception_types:
        ck.err(f"{where} exception type '{declared.get('exception_type')}' is not declared in exception_types")
    if "derived_fact" in declared and declared["derived_fact"] not in (actions.get(action) or {}).get("derived", []):
        ck.err(f"{where} derived fact '{declared['derived_fact']}' is not a derived fact of {action}")


def validate_processes(ck: _Check, platform: dict):
    processes = {}
    for p in platform.get("processes") or []:
        base = ck.root / p["path"]
        proc = load(ck, base / "process.yaml")
        actions = load(ck, base / "actions.yaml")
        check_schema(ck, proc, "process.schema.yaml", f"{p['path']}/process.yaml")
        check_schema(ck, actions, "actions.schema.yaml", f"{p['path']}/actions.yaml")
        if not proc or not actions:
            continue
        pid = proc["process_id"]
        if pid != p["id"] or actions.get("process_id") != pid:
            ck.err(f"{p['path']}: process_id mismatch between platform.yaml, process.yaml, actions.yaml")
        steps = {s["id"]: s for s in proc["steps"]}
        if len(steps) != len(proc["steps"]):
            ck.err(f"{pid}: duplicate step ids")
        seqs = [s["seq"] for s in proc["steps"]]
        if sorted(seqs) != list(range(1, len(seqs) + 1)):
            ck.err(f"{pid}: step seq must be 1..N without gaps")
        event_ids = {e["id"] for e in proc["events"]}
        action_ids = set(actions["actions"].keys())
        used_actions = set()
        facts_schema = load(ck, ck.root / proc["case"]["facts_schema"]) or {}
        fact_roots = set((facts_schema.get("properties") or {}).keys())
        erp_inputs = {
            name: set((tool.get("input") or {}) if isinstance(tool, dict) else ())
            for name, tool in ((load(ck, ck.root / "contracts" / "erp.tools.yaml") or {}).get("tools") or {}).items()
        }
        for fixed in proc["case"].get("case_facts_fixed_at_creation") or []:
            fparts = fixed.split(".")
            fprops = ((facts_schema.get("properties") or {}).get(fparts[0]) or {}).get("properties") or {}
            # ``group.name`` of an object group, or a top-level fact of the schema (D77 ``handler``)
            if not (len(fparts) == 1 and fparts[0] in fact_roots) and (len(fparts) != 2 or fparts[1] not in fprops):
                ck.err(f"{pid}: case_facts_fixed_at_creation path '{fixed}' is not in the facts schema")
        for s in proc["steps"]:
            for d in s["depends_on"]:
                if d not in steps:
                    ck.err(f"{pid}.{s['id']}: depends_on unknown step '{d}'")
            for a in s["actions"]:
                used_actions.add(a)
                if a not in action_ids:
                    ck.err(f"{pid}.{s['id']}: unknown action '{a}'")
            for ev in (s.get("waits_for") or {}).get("events", []):
                if ev not in event_ids:
                    ck.err(f"{pid}.{s['id']}: waits_for unknown event '{ev}'")
            for f in s["produces_facts"]:
                root, _, leaf = f.partition(".")
                props = ((facts_schema.get("properties") or {}).get(root) or {}).get("properties") or {}
                if root not in fact_roots or leaf not in props:
                    ck.err(f"{pid}.{s['id']}: produced fact '{f}' is not in the facts schema")
            for clause in next(iter((s.get("skip_when") or {"all": []}).values())):
                parts = clause["fact"].split(".")
                if parts[0] != "case" or len(parts) != 3:
                    ck.err(f"{pid}.{s['id']}: skip_when fact must be case.<group>.<name>")
                else:
                    props = ((facts_schema.get("properties") or {}).get(parts[1]) or {}).get("properties") or {}
                    if parts[2] not in props:
                        ck.err(f"{pid}.{s['id']}: skip_when fact '{clause['fact']}' is not in the facts schema")
                _check_erp_check(ck, f"{pid}.{s['id']}", clause, facts_schema, erp_inputs)
            for index, check in enumerate(s.get("complete_check") or []):
                _check_complete_check(ck, f"{pid}.{s['id']}", index, check, facts_schema, erp_inputs)
            for index, declared in enumerate(s.get("invariant_exceptions") or []):
                _check_invariant_exception(
                    ck, s, f"{pid}.{s['id']}: invariant_exceptions[{index}]", declared, actions["actions"],
                    {e.get("id") for e in proc["exception_types"]},
                )
        _check_acyclic(ck, pid, steps)
        for a in action_ids - used_actions:
            ck.warn(f"{pid}: action '{a}' is not used by any step")
        erp_reads = set()
        erp_contract = load(ck, ck.root / "contracts" / "erp.tools.yaml") or {}
        erp_reads = set((erp_contract.get("tools") or {}).keys())
        for aid, a in actions["actions"].items():
            if a["verify"]["read"] not in erp_reads:
                ck.err(f"{pid}: action '{aid}' verify.read '{a['verify']['read']}' is not an ERP read tool")
            if a["risk"] == "high" and a["compensation"] is None and not a["external_effect"]:
                ck.warn(f"{pid}: high-risk internal action '{aid}' has no compensation")
        processes[pid] = {
            "proc": proc,
            "steps": steps,
            "actions": actions["actions"],
            "facts_schema": facts_schema,
        }
    return processes


def validate_roster(ck: _Check, processes: dict, contracts: dict):
    roster = load(ck, ck.root / "config" / "agents" / "roster.yaml")
    check_schema(ck, roster, "roster.schema.yaml", "config/agents/roster.yaml")
    if not roster:
        return {}
    by_id = {}
    for kind in ("orchestrators", "agents", "verifiers"):
        for a in roster.get(kind) or []:
            if a["id"] in SDLC_AGENTS:
                ck.err(f"roster: '{a['id']}' is an SDLC development agent and must not be in the runtime roster")
            if a["id"] in by_id:
                ck.err(f"roster: duplicate agent id '{a['id']}'")
            by_id[a["id"]] = dict(a, kind=kind)
    agents_dir = ck.root / ".claude" / "agents"
    files = {p.stem: p for p in agents_dir.glob("*.md")}
    for aid in by_id:
        if aid not in files:
            ck.err(f"roster: agent '{aid}' has no file .claude/agents/{aid}.md")
    for stem, path in files.items():
        fm = frontmatter(ck, path)
        if fm.get("name") != stem:
            ck.err(f".claude/agents/{stem}.md: frontmatter name must equal the file name")
        if stem in SDLC_AGENTS:
            check_sdlc_agent(ck, stem, fm)
            continue
        if stem not in by_id:
            ck.err(f".claude/agents/{stem}.md: agent is not in the roster")
            continue
        entry = by_id[stem]
        tools = tool_list(fm)
        if not tools:
            ck.err(f".claude/agents/{stem}.md: `tools` allowlist is required (never inherit all tools)")
        for forbidden in ("Bash", "PowerShell", "Monitor", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch"):
            if forbidden in tools:
                ck.err(f".claude/agents/{stem}.md: runtime agents must not have tool '{forbidden}'")
        spawn = [t for t in tools if t.startswith("Agent")]
        if entry["kind"] != "orchestrators" and spawn:
            ck.err(f".claude/agents/{stem}.md: only orchestrators may have the Agent tool")
        if entry["kind"] == "orchestrators":
            m = re.match(r"^Agent\((.*)\)$", spawn[0]) if spawn else None
            listed = {x.strip() for x in m.group(1).split(",")} if m else set()
            if listed != set(entry["may_spawn"]):
                ck.err(f".claude/agents/{stem}.md: Agent(...) list differs from roster may_spawn")
            for target in entry["may_spawn"]:
                if target not in by_id:
                    ck.err(f"roster: orchestrator '{stem}' may_spawn unknown agent '{target}'")
        gateway_write = {"submit_action", "execute_action", "cancel_action"}
        for t in tools:
            m = re.match(r"^mcp__([A-Za-z0-9-]+)__(.+)$", t)
            if not m:
                continue
            server, tool = m.groups()
            if server not in contracts:
                ck.err(f".claude/agents/{stem}.md: tool '{t}' uses unknown MCP server")
            elif tool != "*" and tool not in contracts[server]:
                ck.err(f".claude/agents/{stem}.md: tool '{t}' is not in contracts/{server}.tools.yaml")
            if server == "gateway" and (tool == "*" or tool in gateway_write) and not entry["actions"]:
                ck.err(f".claude/agents/{stem}.md: has gateway write tools but no actions in the roster")
        for skill in fm.get("skills") or []:
            if not (ck.root / ".claude" / "skills" / skill / "SKILL.md").exists():
                ck.err(f".claude/agents/{stem}.md: preloaded skill '{skill}' does not exist")
    # roles and actions against processes
    all_actions = {a for p in processes.values() for a in p["actions"]}
    roles = {}
    for a in roster.get("agents") or []:
        roles.setdefault((a["process_id"], a["role"]), []).append(a)
        for act in a["actions"]:
            if act not in all_actions:
                ck.err(f"roster: agent '{a['id']}' lists unknown action '{act}'")
    # separation of duties: no agent may hold both an action and an action it must be separated from
    holders_of = {}
    for a in roster.get("agents") or []:
        for act in a["actions"]:
            holders_of.setdefault(act, set()).add(a["id"])
    for pid, p in processes.items():
        for aid, adef in p["actions"].items():
            for other in adef.get("separation_of_duties") or []:
                if other not in p["actions"]:
                    ck.err(f"{pid}: action '{aid}' separation_of_duties lists unknown action '{other}'")
                both = holders_of.get(aid, set()) & holders_of.get(other, set())
                if both:
                    ck.err(f"roster: agent(s) {sorted(both)} hold both '{aid}' and '{other}' (separation of duties)")
    for pid, p in processes.items():
        for s in p["steps"].values():
            holders = roles.get((pid, s["role"]))
            if not holders:
                ck.err(f"{pid}.{s['id']}: no agent in the roster has role '{s['role']}'")
                continue
            if len(holders) > 1:
                ck.err(f"{pid}: role '{s['role']}' is held by more than one agent")
            for act in s["actions"]:
                if act not in holders[0]["actions"]:
                    ck.err(f"{pid}.{s['id']}: agent '{holders[0]['id']}' is not granted action '{act}'")
    return by_id


def _check_escalations(ck: _Check, tid: str, aid: str, gate: dict, human_roles: set, declared: set) -> None:
    """Cross checks of a gate's ``escalations`` (D30); their shape is the schema's job."""
    if "escalations" not in gate:
        return
    if gate["mode"] == "off":
        ck.err(f"tenant {tid}: gate '{aid}' mode 'off' must not declare escalations")
    escalations = gate["escalations"]
    for escalation in escalations if isinstance(escalations, list) else []:
        if not isinstance(escalation, dict):
            continue
        role = escalation.get("approver_role")
        if isinstance(role, str) and role not in human_roles:
            ck.err(f"tenant {tid}: gate '{aid}' escalation approver_role '{role}' is not a tenant human role")
        when = escalation.get("when")
        for clauses in when.values() if isinstance(when, dict) else []:
            for clause in clauses if isinstance(clauses, list) else []:
                f = clause.get("fact") if isinstance(clause, dict) else None
                if isinstance(f, str) and not f.startswith("case.") and f not in declared:
                    ck.err(f"tenant {tid}: gate '{aid}' escalation uses fact '{f}' that the action does not declare")


def validate_tenant(ck: _Check,tenant_dir: Path, processes: dict, tracker_contract: dict):
    tid = tenant_dir.name
    tenant = load(ck, tenant_dir / "tenant.yaml")
    if not tenant:
        return
    if tenant["tenant"]["id"] != tid:
        ck.err(f"tenant {tid}: tenant.id must equal the directory name")
    human_roles = {r["id"] for r in tenant.get("human_roles") or []}
    approvals = load(ck, tenant_dir / tenant["policy"]["approvals"])
    autonomy = load(ck, tenant_dir / tenant["policy"]["autonomy"])
    check_schema(ck, approvals, "approvals.schema.yaml", f"tenant {tid}: approvals")
    check_schema(ck, autonomy, "autonomy.schema.yaml", f"tenant {tid}: autonomy")
    rules_doc = load(ck, tenant_dir / tenant["policy"]["business_rules"]) or {}
    if "r2r" in processes:  # D57: whether statements are compared is a tenant decision; there is no default
        close = rules_doc.get("close")
        comparison = close.get("comparison") if isinstance(close, dict) else None
        if comparison not in ("none", "prior_period", "prior_year_same_period"):
            ck.err(f"tenant {tid}: business rules close.comparison must be none, prior_period or prior_year_same_period, "
                   f"got {comparison!r}")
    for pid, p in processes.items():
        for s in p["steps"].values():
            for clause in next(iter((s.get("skip_when") or {"all": []}).values())):
                ref = clause.get("value_from")
                if not ref:
                    continue
                node = rules_doc
                for part in ref.split(".")[1:]:
                    node = node.get(part) if isinstance(node, dict) else None
                if node is None or isinstance(node, dict):
                    ck.err(f"tenant {tid}: {pid}.{s['id']} skip_when value_from '{ref}' not found in business rules")
    if approvals and autonomy:
        gates, grants = approvals["gates"], autonomy["grants"]
        rules = autonomy["level_rules"]
        for pid, p in processes.items():
            for aid, adef in p["actions"].items():
                if aid not in gates:
                    ck.err(f"tenant {tid}: no approval gate for action '{aid}'")
                    continue
                if aid not in grants:
                    ck.err(f"tenant {tid}: no autonomy grant for action '{aid}'")
                    continue
                gate, grant = gates[aid], grants[aid]
                if gate["approver_role"] not in human_roles:
                    ck.err(f"tenant {tid}: gate '{aid}' approver_role '{gate['approver_role']}' is not a tenant human role")
                allowed = rules[str(grant["level"])]["allowed_gate_modes"]
                if tenant.get("autonomy", {}).get("enforce_ceiling", True) and gate["mode"] not in allowed:
                    ck.err(f"tenant {tid}: gate '{aid}' mode '{gate['mode']}' is not permitted at autonomy level {grant['level']}")
                cap = adef.get("autonomy_cap")
                if cap is not None and grant["level"] > cap:
                    ck.err(f"tenant {tid}: grant '{aid}' level {grant['level']} exceeds the action's autonomy_cap {cap}")
                if grant["basis"] == "certification" and not grant["certification_ref"]:
                    ck.err(f"tenant {tid}: grant '{aid}' basis certification needs certification_ref")
                if tenant["tenant"]["environment"] == "production" and grant["basis"] == "demo_seed":
                    ck.err(f"tenant {tid}: grant '{aid}' uses demo_seed in a production tenant")
                declared = {f"derived.{d}" for d in adef["derived"]} | {f"payload.{x}" for x in adef["payload"]}
                for clause in next(iter((gate.get("when") or {"any": []}).values())):
                    f = clause["fact"]
                    if not f.startswith("case.") and f not in declared:
                        ck.err(f"tenant {tid}: gate '{aid}' uses fact '{f}' that the action does not declare")
                _check_escalations(ck, tid, aid, gate, human_roles, declared)
                if gate["mode"] == "off" and adef["risk"] == "high":
                    ck.warn(f"tenant {tid}: gate for high-risk action '{aid}' is off")
        known = {a for p in processes.values() for a in p["actions"]}
        for aid in set(gates) - known:
            ck.err(f"tenant {tid}: gate for unknown action '{aid}'")
        for aid in set(grants) - known:
            ck.err(f"tenant {tid}: autonomy grant for unknown action '{aid}'")
    # exception owner roles
    for pid, p in processes.items():
        for et in p["proc"]["exception_types"]:
            if et["default_owner_role"] not in human_roles:
                ck.err(f"tenant {tid}: exception type '{et['id']}' owner role '{et['default_owner_role']}' is not a tenant human role")
    # work-tracker adapter mappings
    model = (tracker_contract or {}).get("model") or {}
    for mapping_path in sorted((tenant_dir / "adapters").glob("work-tracker.*.yaml")):
        mapping = load(ck, mapping_path)
        if not mapping or mapping.get("adapter") != "jira":
            continue
        for itype in model.get("item_types", []):
            if itype not in (mapping.get("item_types") or {}):
                ck.err(f"tenant {tid}: {mapping_path.name} has no mapping for item type '{itype}'")
            for st in model.get("statuses", {}).get(itype, []):
                if st not in ((mapping.get("statuses") or {}).get(itype) or {}):
                    ck.err(f"tenant {tid}: {mapping_path.name} has no mapping for status {itype}.{st}")
        for role in human_roles:
            if role not in ((mapping.get("identities") or {}).get("human_role_groups") or {}):
                ck.err(f"tenant {tid}: {mapping_path.name} has no group for human role '{role}'")
        tbd = [k for k, v in (mapping.get("fields") or {}).items() if "TBD" in str(v.get("jira", ""))]
        if tbd:
            ck.warn(f"tenant {tid}: {mapping_path.name} still has TBD Jira field ids: {', '.join(tbd)}")
    cfg = tenant["adapters"]["work_tracker"]["config"]
    if not (tenant_dir / cfg).exists():
        ck.err(f"tenant {tid}: work_tracker adapter config '{cfg}' not found")


def validate_scenarios(ck: _Check, processes: dict):
    """assurance/scenarios.yaml + certification.yaml (o2c) and scenarios.<p>.yaml + certification.<p>.yaml."""
    seen_processes = set()
    for path in sorted((ck.root / "assurance").glob("scenarios*.yaml")):
        doc = load(ck, path)
        if not doc:
            continue
        label = f"assurance/{path.name}"
        pid = doc.get("process_id")
        seen_processes.add(pid)
        p = processes.get(pid)
        if not p:
            ck.err(f"{label}: unknown process_id '{pid}'")
            continue
        ids = [s["id"] for s in doc.get("scenarios") or []]
        if len(ids) != len(set(ids)):
            ck.err(f"{label}: duplicate scenario ids")
        known_ex = {e["id"] for e in p["proc"]["exception_types"]}
        for s in doc["scenarios"]:
            exp = s.get("expect") or {}
            for key in ("steps_done", "steps_skipped"):
                for step in exp.get(key, []):
                    if step not in p["steps"]:
                        ck.err(f"{label} {s['id']}: unknown step '{step}' in {key}")
            for key in ("approvals_requested_for", "approvals_requested_for_includes", "approvals_not_requested_for"):
                for a in exp.get(key, []):
                    if a not in p["actions"]:
                        ck.err(f"{label} {s['id']}: unknown action '{a}' in {key}")
            for a in (s.get("human_decisions") or {}) if isinstance(s.get("human_decisions"), dict) else []:
                if a not in p["actions"]:
                    ck.err(f"{label} {s['id']}: human_decisions for unknown action '{a}'")
            for key in ("open_exception_types", "open_exception_types_includes"):
                for e in exp.get(key, []):
                    if e not in known_ex:
                        ck.err(f"{label} {s['id']}: unknown exception type '{e}'")
        cert_path = path.with_name(path.name.replace("scenarios", "certification"))
        cert = load(ck, cert_path)
        if cert:
            for level, c in (cert.get("criteria") or {}).items():
                for key in ("required_scenarios_pass", "required_scenarios_pass_additional"):
                    for sid in c.get(key, []) if isinstance(c, dict) else []:
                        if sid not in ids:
                            ck.err(f"assurance/{cert_path.name} {level}: unknown scenario '{sid}'")
    for pid in processes:
        if pid not in seen_processes:
            ck.err(f"assurance: no scenarios file for process '{pid}'")




def _run(root: Path, tenant: str | None) -> tuple[_Check, dict, dict, dict, dict]:
    ck = _Check(root)
    platform, contracts = validate_platform(ck)
    processes = validate_processes(ck, platform)
    roster = validate_roster(ck, processes, contracts)
    tracker_contract = load(ck, root / "contracts" / "tracker.tools.yaml")
    tenants_dir = root / (platform.get("tenancy") or {}).get("tenants_dir", "config/tenants")
    tenant_dirs = [tenants_dir / tenant] if tenant else sorted(d for d in tenants_dir.iterdir() if d.is_dir())
    for d in tenant_dirs:
        validate_tenant(ck, d, processes, tracker_contract)
    validate_scenarios(ck, processes)
    for sj in (".claude/settings.json", "config/runtime/settings.runtime.json", "config/runtime/run-result.schema.json"):
        doc = load(ck, root / sj)
        if sj.endswith("settings.runtime.json") and doc is not None:
            deny = (doc.get("permissions") or {}).get("deny") if isinstance(doc, dict) else None
            for tool in ("Bash", "PowerShell", "Monitor", "Write", "Edit", "NotebookEdit"):
                if not isinstance(deny, list) or tool not in deny:
                    ck.err(f"config/runtime/settings.runtime.json: permissions.deny must include '{tool}'")
    load(ck, root / "config" / "runtime" / "dispatcher.yaml")
    console = load(ck, root / "config" / "runtime" / "console.yaml") or {}
    for pid, p in processes.items():
        labels = (console.get("step_labels") or {}).get(pid) or {}
        for sid in p["steps"]:
            if sid not in labels:
                ck.err(f"console.yaml: step_labels.{pid} has no label for step '{sid}'")
        for sid in labels:
            if sid not in p["steps"]:
                ck.err(f"console.yaml: step_labels.{pid} has unknown step '{sid}'")
        view = (console.get("process_views") or {}).get(pid) or {}
        known_ex = {e["id"] for e in p["proc"]["exception_types"]}
        for et in view.get("alert_on_exception_types") or []:
            if et not in known_ex:
                ck.err(f"console.yaml: process_views.{pid} alerts on unknown exception type '{et}'")
        role_labels = (console.get("role_labels") or {}).get(pid) or {}
        for s in p["steps"].values():
            if view.get("column_groups") == "by_role" and s["role"] not in role_labels:
                ck.err(f"console.yaml: role_labels.{pid} has no label for role '{s['role']}'")
    return ck, platform, contracts, processes, roster


def validate(root: Path, tenant: str | None = None) -> Report:
    """Run every check against the repository at ``root``; ``tenant`` limits the tenant checks."""
    return _run(root, tenant)[0].report


@dataclass(frozen=True, slots=True)
class Config:
    """The validated configuration a service starts with (read-only views)."""

    platform: Mapping[str, Any]
    contracts: Mapping[str, frozenset[str]]
    processes: Mapping[str, Mapping[str, Any]]
    roster: Mapping[str, Any]
    tenant: Mapping[str, Any]


def load_for_service(root: Path | None = None) -> Config:
    """Validate the configuration for the context's tenant and return it.

    The tenant comes only from the run context (``AIOS_TENANT``); there is no tenant
    parameter. Warnings go to stderr. Raises :class:`ConfigInvalid` if there is any error.
    """
    base = REPO_ROOT if root is None else root
    tenant_id = get_context().tenant
    ck, platform, contracts, processes, roster = _run(base, tenant_id)
    for w in ck.report.warnings:
        print(f"WARN  {w}", file=sys.stderr)
    if ck.report.errors:
        raise ConfigInvalid(ck.report)
    tenants_dir = base / (platform.get("tenancy") or {}).get("tenants_dir", "config/tenants")
    tenant_dir = tenants_dir / tenant_id
    tenant_doc = load(ck, tenant_dir / "tenant.yaml") or {}
    policy = tenant_doc.get("policy") or {}
    tenant = {
        "tenant": tenant_doc,
        "approvals": load(ck, tenant_dir / policy["approvals"]),
        "autonomy": load(ck, tenant_dir / policy["autonomy"]),
        "business_rules": load(ck, tenant_dir / policy["business_rules"]),
    }
    return Config(
        platform=MappingProxyType(platform),
        contracts=MappingProxyType({k: frozenset(v) for k, v in contracts.items()}),
        processes=MappingProxyType(processes),
        roster=MappingProxyType(roster),
        tenant=MappingProxyType(tenant),
    )


def startup_or_exit(root: Path | None = None) -> Config:
    """Return the Config, or write the reasons to stderr and exit with status 1 (fail-closed)."""
    try:
        return load_for_service(root)
    except ConfigInvalid as exc:
        for e in exc.report.errors:
            print(f"ERROR {e}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 - any crash of the validator must stop the service
        print(f"ERROR config validation crashed: {type(exc).__name__}: {exc}", file=sys.stderr)
    raise SystemExit(1)
