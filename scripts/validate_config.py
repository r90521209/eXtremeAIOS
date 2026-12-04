#!/usr/bin/env python3
"""Validate X3 AIOS configuration: schemas and cross-references.

Run from the repository root:

    python3 scripts/validate_config.py            # all tenants
    python3 scripts/validate_config.py --tenant demo-tw-mfg

Exit code 0 = consistent. Non-zero = at least one ERROR (printed).
This is the first acceptance gate for ANY change to config/, contracts/ or .claude/agents/.
Requires: pyyaml, jsonschema.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
# Agents of the SDLC development framework (they build this repository; they are not runtime
# agents). They are not in the roster, but they must not be able to reach the product.
SDLC_AGENTS = {"architect", "developer", "reporter", "requirements-analyst", "reviewer", "tester"}
errors: list[str] = []
warnings: list[str] = []


def err(msg: str) -> None:
    errors.append(msg)


def warn(msg: str) -> None:
    warnings.append(msg)


def load(path: Path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh) if path.suffix == ".json" else yaml.safe_load(fh)
    except FileNotFoundError:
        err(f"missing file: {path.relative_to(ROOT)}")
    except Exception as exc:  # noqa: BLE001
        err(f"cannot parse {path.relative_to(ROOT)}: {exc}")
    return None


def check_schema(doc, schema_name: str, label: str) -> None:
    schema = load(ROOT / "config" / "schemas" / schema_name)
    if doc is None or schema is None:
        return
    for e in sorted(Draft202012Validator(schema).iter_errors(doc), key=lambda e: list(e.path)):
        loc = "/".join(str(p) for p in e.path) or "<root>"
        err(f"{label}: schema violation at {loc}: {e.message}")


def frontmatter(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    m = re.match(r"^---\n(.*?)\n---\n", text, re.S)
    if not m:
        err(f"{path.relative_to(ROOT)}: no YAML frontmatter")
        return {}
    try:
        return yaml.safe_load(m.group(1)) or {}
    except Exception as exc:  # noqa: BLE001
        err(f"{path.relative_to(ROOT)}: bad frontmatter: {exc}")
        return {}


def tool_list(fm: dict) -> list[str]:
    tools = fm.get("tools", "")
    if isinstance(tools, list):
        return [str(t).strip() for t in tools]
    # split on commas that are not inside parentheses
    return [t.strip() for t in re.split(r",\s*(?![^()]*\))", str(tools)) if t.strip()]


def check_sdlc_agent(stem: str, fm: dict) -> None:
    """An SDLC development agent: not a runtime agent, and no way into the product."""
    where = f".claude/agents/{stem}.md"
    tools = tool_list(fm)
    if not tools or "*" in tools:
        err(f"{where}: SDLC agent needs an explicit `tools` allowlist (never `*`, never inherit all tools)")
    for t in tools:
        if t.startswith("mcp__"):
            err(f"{where}: SDLC agent must not have MCP tool '{t}'")
        if t == "Agent" or t.startswith("Agent("):
            err(f"{where}: SDLC agent must not have the Agent tool")
    for key in ("mcpServers", "hooks"):
        if key in fm:
            err(f"{where}: SDLC agent must not define `{key}` in its frontmatter")


def validate_platform():
    platform = load(ROOT / "config" / "platform.yaml") or {}
    contracts = {}
    for server in (platform.get("mcp_servers") or {}):
        doc = load(ROOT / "contracts" / f"{server}.tools.yaml")
        if doc:
            if doc.get("server") != server:
                err(f"contracts/{server}.tools.yaml: server name mismatch")
            contracts[server] = set((doc.get("tools") or {}).keys())
    mcp = load(ROOT / ".mcp.json") or {}
    for server in contracts:
        if server not in (mcp.get("mcpServers") or {}):
            err(f".mcp.json: server '{server}' from platform.yaml is not configured")
    return platform, contracts


def validate_processes(platform: dict):
    processes = {}
    for p in platform.get("processes") or []:
        base = ROOT / p["path"]
        proc = load(base / "process.yaml")
        actions = load(base / "actions.yaml")
        check_schema(proc, "process.schema.yaml", f"{p['path']}/process.yaml")
        check_schema(actions, "actions.schema.yaml", f"{p['path']}/actions.yaml")
        if not proc or not actions:
            continue
        pid = proc["process_id"]
        if pid != p["id"] or actions.get("process_id") != pid:
            err(f"{p['path']}: process_id mismatch between platform.yaml, process.yaml, actions.yaml")
        steps = {s["id"]: s for s in proc["steps"]}
        if len(steps) != len(proc["steps"]):
            err(f"{pid}: duplicate step ids")
        seqs = [s["seq"] for s in proc["steps"]]
        if sorted(seqs) != list(range(1, len(seqs) + 1)):
            err(f"{pid}: step seq must be 1..N without gaps")
        event_ids = {e["id"] for e in proc["events"]}
        action_ids = set(actions["actions"].keys())
        used_actions = set()
        facts_schema = load(ROOT / proc["case"]["facts_schema"]) or {}
        fact_roots = set((facts_schema.get("properties") or {}).keys())
        for s in proc["steps"]:
            for d in s["depends_on"]:
                if d not in steps:
                    err(f"{pid}.{s['id']}: depends_on unknown step '{d}'")
            for a in s["actions"]:
                used_actions.add(a)
                if a not in action_ids:
                    err(f"{pid}.{s['id']}: unknown action '{a}'")
            for ev in (s.get("waits_for") or {}).get("events", []):
                if ev not in event_ids:
                    err(f"{pid}.{s['id']}: waits_for unknown event '{ev}'")
            for f in s["produces_facts"]:
                root, _, leaf = f.partition(".")
                props = ((facts_schema.get("properties") or {}).get(root) or {}).get("properties") or {}
                if root not in fact_roots or leaf not in props:
                    err(f"{pid}.{s['id']}: produced fact '{f}' is not in the facts schema")
            for clause in next(iter((s.get("skip_when") or {"all": []}).values())):
                parts = clause["fact"].split(".")
                if parts[0] != "case" or len(parts) != 3:
                    err(f"{pid}.{s['id']}: skip_when fact must be case.<group>.<name>")
                else:
                    props = ((facts_schema.get("properties") or {}).get(parts[1]) or {}).get("properties") or {}
                    if parts[2] not in props:
                        err(f"{pid}.{s['id']}: skip_when fact '{clause['fact']}' is not in the facts schema")
        # acyclic
        state: dict[str, int] = {}

        def visit(n: str) -> None:
            if state.get(n) == 1:
                err(f"{pid}: dependency cycle through '{n}'")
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
        for a in action_ids - used_actions:
            warn(f"{pid}: action '{a}' is not used by any step")
        erp_reads = set()
        erp_contract = load(ROOT / "contracts" / "erp.tools.yaml") or {}
        erp_reads = set((erp_contract.get("tools") or {}).keys())
        for aid, a in actions["actions"].items():
            if a["verify"]["read"] not in erp_reads:
                err(f"{pid}: action '{aid}' verify.read '{a['verify']['read']}' is not an ERP read tool")
            if a["risk"] == "high" and a["compensation"] is None and not a["external_effect"]:
                warn(f"{pid}: high-risk internal action '{aid}' has no compensation")
        processes[pid] = {"proc": proc, "steps": steps, "actions": actions["actions"]}
    return processes


def validate_roster(processes: dict, contracts: dict):
    roster = load(ROOT / "config" / "agents" / "roster.yaml")
    check_schema(roster, "roster.schema.yaml", "config/agents/roster.yaml")
    if not roster:
        return {}
    by_id = {}
    for kind in ("orchestrators", "agents", "verifiers"):
        for a in roster.get(kind) or []:
            if a["id"] in SDLC_AGENTS:
                err(f"roster: '{a['id']}' is an SDLC development agent and must not be in the runtime roster")
            if a["id"] in by_id:
                err(f"roster: duplicate agent id '{a['id']}'")
            by_id[a["id"]] = dict(a, kind=kind)
    agents_dir = ROOT / ".claude" / "agents"
    files = {p.stem: p for p in agents_dir.glob("*.md")}
    for aid in by_id:
        if aid not in files:
            err(f"roster: agent '{aid}' has no file .claude/agents/{aid}.md")
    for stem, path in files.items():
        fm = frontmatter(path)
        if fm.get("name") != stem:
            err(f".claude/agents/{stem}.md: frontmatter name must equal the file name")
        if stem in SDLC_AGENTS:
            check_sdlc_agent(stem, fm)
            continue
        if stem not in by_id:
            err(f".claude/agents/{stem}.md: agent is not in the roster")
            continue
        entry = by_id[stem]
        tools = tool_list(fm)
        if not tools:
            err(f".claude/agents/{stem}.md: `tools` allowlist is required (never inherit all tools)")
        for forbidden in ("Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch"):
            if forbidden in tools:
                err(f".claude/agents/{stem}.md: runtime agents must not have tool '{forbidden}'")
        spawn = [t for t in tools if t.startswith("Agent")]
        if entry["kind"] != "orchestrators" and spawn:
            err(f".claude/agents/{stem}.md: only orchestrators may have the Agent tool")
        if entry["kind"] == "orchestrators":
            m = re.match(r"^Agent\((.*)\)$", spawn[0]) if spawn else None
            listed = {x.strip() for x in m.group(1).split(",")} if m else set()
            if listed != set(entry["may_spawn"]):
                err(f".claude/agents/{stem}.md: Agent(...) list differs from roster may_spawn")
            for target in entry["may_spawn"]:
                if target not in by_id:
                    err(f"roster: orchestrator '{stem}' may_spawn unknown agent '{target}'")
        gateway_write = {"submit_action", "execute_action", "cancel_action"}
        for t in tools:
            m = re.match(r"^mcp__([A-Za-z0-9-]+)__(.+)$", t)
            if not m:
                continue
            server, tool = m.groups()
            if server not in contracts:
                err(f".claude/agents/{stem}.md: tool '{t}' uses unknown MCP server")
            elif tool != "*" and tool not in contracts[server]:
                err(f".claude/agents/{stem}.md: tool '{t}' is not in contracts/{server}.tools.yaml")
            if server == "gateway" and (tool == "*" or tool in gateway_write) and not entry["actions"]:
                err(f".claude/agents/{stem}.md: has gateway write tools but no actions in the roster")
        for skill in fm.get("skills") or []:
            if not (ROOT / ".claude" / "skills" / skill / "SKILL.md").exists():
                err(f".claude/agents/{stem}.md: preloaded skill '{skill}' does not exist")
    # roles and actions against processes
    all_actions = {a for p in processes.values() for a in p["actions"]}
    roles = {}
    for a in roster.get("agents") or []:
        roles.setdefault((a["process_id"], a["role"]), []).append(a)
        for act in a["actions"]:
            if act not in all_actions:
                err(f"roster: agent '{a['id']}' lists unknown action '{act}'")
    # separation of duties: no agent may hold both an action and an action it must be separated from
    holders_of = {}
    for a in roster.get("agents") or []:
        for act in a["actions"]:
            holders_of.setdefault(act, set()).add(a["id"])
    for pid, p in processes.items():
        for aid, adef in p["actions"].items():
            for other in adef.get("separation_of_duties") or []:
                if other not in p["actions"]:
                    err(f"{pid}: action '{aid}' separation_of_duties lists unknown action '{other}'")
                both = holders_of.get(aid, set()) & holders_of.get(other, set())
                if both:
                    err(f"roster: agent(s) {sorted(both)} hold both '{aid}' and '{other}' (separation of duties)")
    for pid, p in processes.items():
        for s in p["steps"].values():
            holders = roles.get((pid, s["role"]))
            if not holders:
                err(f"{pid}.{s['id']}: no agent in the roster has role '{s['role']}'")
                continue
            if len(holders) > 1:
                err(f"{pid}: role '{s['role']}' is held by more than one agent")
            for act in s["actions"]:
                if act not in holders[0]["actions"]:
                    err(f"{pid}.{s['id']}: agent '{holders[0]['id']}' is not granted action '{act}'")
    return by_id


def validate_tenant(tenant_dir: Path, processes: dict, tracker_contract: dict):
    tid = tenant_dir.name
    tenant = load(tenant_dir / "tenant.yaml")
    if not tenant:
        return
    if tenant["tenant"]["id"] != tid:
        err(f"tenant {tid}: tenant.id must equal the directory name")
    human_roles = {r["id"] for r in tenant.get("human_roles") or []}
    approvals = load(tenant_dir / tenant["policy"]["approvals"])
    autonomy = load(tenant_dir / tenant["policy"]["autonomy"])
    check_schema(approvals, "approvals.schema.yaml", f"tenant {tid}: approvals")
    check_schema(autonomy, "autonomy.schema.yaml", f"tenant {tid}: autonomy")
    rules_doc = load(tenant_dir / tenant["policy"]["business_rules"]) or {}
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
                    err(f"tenant {tid}: {pid}.{s['id']} skip_when value_from '{ref}' not found in business rules")
    if approvals and autonomy:
        gates, grants = approvals["gates"], autonomy["grants"]
        rules = autonomy["level_rules"]
        for pid, p in processes.items():
            for aid, adef in p["actions"].items():
                if aid not in gates:
                    err(f"tenant {tid}: no approval gate for action '{aid}'")
                    continue
                if aid not in grants:
                    err(f"tenant {tid}: no autonomy grant for action '{aid}'")
                    continue
                gate, grant = gates[aid], grants[aid]
                if gate["approver_role"] not in human_roles:
                    err(f"tenant {tid}: gate '{aid}' approver_role '{gate['approver_role']}' is not a tenant human role")
                allowed = rules[str(grant["level"])]["allowed_gate_modes"]
                if tenant.get("autonomy", {}).get("enforce_ceiling", True) and gate["mode"] not in allowed:
                    err(f"tenant {tid}: gate '{aid}' mode '{gate['mode']}' is not permitted at autonomy level {grant['level']}")
                cap = adef.get("autonomy_cap")
                if cap is not None and grant["level"] > cap:
                    err(f"tenant {tid}: grant '{aid}' level {grant['level']} exceeds the action's autonomy_cap {cap}")
                if grant["basis"] == "certification" and not grant["certification_ref"]:
                    err(f"tenant {tid}: grant '{aid}' basis certification needs certification_ref")
                if tenant["tenant"]["environment"] == "production" and grant["basis"] == "demo_seed":
                    err(f"tenant {tid}: grant '{aid}' uses demo_seed in a production tenant")
                declared = {f"derived.{d}" for d in adef["derived"]} | {f"payload.{x}" for x in adef["payload"]}
                for clause in next(iter((gate.get("when") or {"any": []}).values())):
                    f = clause["fact"]
                    if not f.startswith("case.") and f not in declared:
                        err(f"tenant {tid}: gate '{aid}' uses fact '{f}' that the action does not declare")
                if gate["mode"] == "off" and adef["risk"] == "high":
                    warn(f"tenant {tid}: gate for high-risk action '{aid}' is off")
        known = {a for p in processes.values() for a in p["actions"]}
        for aid in set(gates) - known:
            err(f"tenant {tid}: gate for unknown action '{aid}'")
        for aid in set(grants) - known:
            err(f"tenant {tid}: autonomy grant for unknown action '{aid}'")
    # exception owner roles
    for pid, p in processes.items():
        for et in p["proc"]["exception_types"]:
            if et["default_owner_role"] not in human_roles:
                err(f"tenant {tid}: exception type '{et['id']}' owner role '{et['default_owner_role']}' is not a tenant human role")
    # work-tracker adapter mappings
    model = (tracker_contract or {}).get("model") or {}
    for mapping_path in sorted((tenant_dir / "adapters").glob("work-tracker.*.yaml")):
        mapping = load(mapping_path)
        if not mapping or mapping.get("adapter") != "jira":
            continue
        for itype in model.get("item_types", []):
            if itype not in (mapping.get("item_types") or {}):
                err(f"tenant {tid}: {mapping_path.name} has no mapping for item type '{itype}'")
            for st in model.get("statuses", {}).get(itype, []):
                if st not in ((mapping.get("statuses") or {}).get(itype) or {}):
                    err(f"tenant {tid}: {mapping_path.name} has no mapping for status {itype}.{st}")
        for role in human_roles:
            if role not in ((mapping.get("identities") or {}).get("human_role_groups") or {}):
                err(f"tenant {tid}: {mapping_path.name} has no group for human role '{role}'")
        tbd = [k for k, v in (mapping.get("fields") or {}).items() if "TBD" in str(v.get("jira", ""))]
        if tbd:
            warn(f"tenant {tid}: {mapping_path.name} still has TBD Jira field ids: {', '.join(tbd)}")
    cfg = tenant["adapters"]["work_tracker"]["config"]
    if not (tenant_dir / cfg).exists():
        err(f"tenant {tid}: work_tracker adapter config '{cfg}' not found")


def validate_scenarios(processes: dict):
    """assurance/scenarios.yaml + certification.yaml (o2c) and scenarios.<p>.yaml + certification.<p>.yaml."""
    seen_processes = set()
    for path in sorted((ROOT / "assurance").glob("scenarios*.yaml")):
        doc = load(path)
        if not doc:
            continue
        label = f"assurance/{path.name}"
        pid = doc.get("process_id")
        seen_processes.add(pid)
        p = processes.get(pid)
        if not p:
            err(f"{label}: unknown process_id '{pid}'")
            continue
        ids = [s["id"] for s in doc.get("scenarios") or []]
        if len(ids) != len(set(ids)):
            err(f"{label}: duplicate scenario ids")
        known_ex = {e["id"] for e in p["proc"]["exception_types"]}
        for s in doc["scenarios"]:
            exp = s.get("expect") or {}
            for key in ("steps_done", "steps_skipped"):
                for step in exp.get(key, []):
                    if step not in p["steps"]:
                        err(f"{label} {s['id']}: unknown step '{step}' in {key}")
            for key in ("approvals_requested_for", "approvals_requested_for_includes", "approvals_not_requested_for"):
                for a in exp.get(key, []):
                    if a not in p["actions"]:
                        err(f"{label} {s['id']}: unknown action '{a}' in {key}")
            for a in (s.get("human_decisions") or {}) if isinstance(s.get("human_decisions"), dict) else []:
                if a not in p["actions"]:
                    err(f"{label} {s['id']}: human_decisions for unknown action '{a}'")
            for key in ("open_exception_types", "open_exception_types_includes"):
                for e in exp.get(key, []):
                    if e not in known_ex:
                        err(f"{label} {s['id']}: unknown exception type '{e}'")
        cert_path = path.with_name(path.name.replace("scenarios", "certification"))
        cert = load(cert_path)
        if cert:
            for level, c in (cert.get("criteria") or {}).items():
                for key in ("required_scenarios_pass", "required_scenarios_pass_additional"):
                    for sid in c.get(key, []) if isinstance(c, dict) else []:
                        if sid not in ids:
                            err(f"assurance/{cert_path.name} {level}: unknown scenario '{sid}'")
    for pid in processes:
        if pid not in seen_processes:
            err(f"assurance: no scenarios file for process '{pid}'")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tenant")
    args = ap.parse_args()
    platform, contracts = validate_platform()
    processes = validate_processes(platform)
    validate_roster(processes, contracts)
    tracker_contract = load(ROOT / "contracts" / "tracker.tools.yaml")
    tenants_dir = ROOT / (platform.get("tenancy") or {}).get("tenants_dir", "config/tenants")
    tenant_dirs = [tenants_dir / args.tenant] if args.tenant else sorted(d for d in tenants_dir.iterdir() if d.is_dir())
    for d in tenant_dirs:
        validate_tenant(d, processes, tracker_contract)
    validate_scenarios(processes)
    for sj in (".claude/settings.json", "config/runtime/settings.runtime.json", "config/runtime/run-result.schema.json"):
        load(ROOT / sj)
    load(ROOT / "config" / "runtime" / "dispatcher.yaml")
    console = load(ROOT / "config" / "runtime" / "console.yaml") or {}
    for pid, p in processes.items():
        labels = (console.get("step_labels") or {}).get(pid) or {}
        for sid in p["steps"]:
            if sid not in labels:
                err(f"console.yaml: step_labels.{pid} has no label for step '{sid}'")
        for sid in labels:
            if sid not in p["steps"]:
                err(f"console.yaml: step_labels.{pid} has unknown step '{sid}'")
        view = (console.get("process_views") or {}).get(pid) or {}
        known_ex = {e["id"] for e in p["proc"]["exception_types"]}
        for et in view.get("alert_on_exception_types") or []:
            if et not in known_ex:
                err(f"console.yaml: process_views.{pid} alerts on unknown exception type '{et}'")
        role_labels = (console.get("role_labels") or {}).get(pid) or {}
        for s in p["steps"].values():
            if view.get("column_groups") == "by_role" and s["role"] not in role_labels:
                err(f"console.yaml: role_labels.{pid} has no label for role '{s['role']}'")
    for w in warnings:
        print(f"WARN  {w}")
    for e in errors:
        print(f"ERROR {e}")
    print(f"\n{len(errors)} error(s), {len(warnings)} warning(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
