"""Break every class of cross-reference and rule; the validator must catch it and say where.

Each case copies the repository config into a temporary directory (``repo_copy``), applies one
deliberate break, and checks that

* ``validate(root)`` reports the expected message (an error, or for W cases a warning) that is
  produced by the declared check site (``Case.site`` is the literal text of the ``err``/``warn``
  call in services/aios/common/config.py; the message must match it) and that was not in the
  report of the unbroken repository;
* the thin shell scripts/validate_config.py and the frozen legacy script print byte-identical
  stdout and return the same exit code (1 for an error class; 0 for a W class, which only adds a
  warning). A rule added on purpose after the baseline names its decision (``Case.added_by``);
  for it the only difference between the two outputs is that one error.

``CASES`` is the registry that tests/unit/test_config_rule_coverage.py checks against the AST of
config.py, so a new rule without a case there fails the build.
"""

from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml
from aios.common.config import Report, validate

REPO = Path(__file__).resolve().parents[2]
LEGACY = Path(__file__).resolve().parent / "legacy" / "validate_config_legacy.py"

T = "config/tenants/demo-tw-mfg/"
APPROVALS = T + "policy/approvals.yaml"
AUTONOMY = T + "policy/autonomy.yaml"
JIRA = T + "adapters/work-tracker.jira.yaml"
O2C = "config/processes/o2c/"
P2P = "config/processes/p2p/"
ROSTER = "config/agents/roster.yaml"
CONSOLE = "config/runtime/console.yaml"
AGENTS = ".claude/agents/"

Mutator = Callable[[Path], None]


# --- mutation helpers (all work on the temporary copy only) ------------------------------------

def _write(rel: str, text: str) -> Mutator:
    def mutate(root: Path) -> None:
        (root / rel).write_text(text, encoding="utf-8", newline="")

    return mutate


def _delete(rel: str) -> Mutator:
    def mutate(root: Path) -> None:
        (root / rel).unlink()

    return mutate


def _text(rel: str, old: str, new: str) -> Mutator:
    def mutate(root: Path) -> None:
        path = root / rel
        text = path.read_text(encoding="utf-8")
        assert old in text, f"{old!r} not found in {rel}"
        path.write_text(text.replace(old, new, 1), encoding="utf-8", newline="")

    return mutate


def _regex(rel: str, pattern: str, new: str) -> Mutator:
    def mutate(root: Path) -> None:
        path = root / rel
        text = path.read_text(encoding="utf-8")
        out, n = re.subn(pattern, new, text, count=1, flags=re.MULTILINE)
        assert n == 1, f"{pattern!r} not found in {rel}"
        path.write_text(out, encoding="utf-8", newline="")

    return mutate


def _yaml(rel: str, edit: Callable[[dict], None]) -> Mutator:
    def mutate(root: Path) -> None:
        path = root / rel
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        edit(doc)
        path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="")

    return mutate


def _json(rel: str, edit: Callable[[dict], None]) -> Mutator:
    def mutate(root: Path) -> None:
        path = root / rel
        doc = json.loads(path.read_text(encoding="utf-8"))
        edit(doc)
        path.write_text(json.dumps(doc, indent=2), encoding="utf-8", newline="")

    return mutate


def _all(*mutators: Mutator) -> Mutator:
    def mutate(root: Path) -> None:
        for m in mutators:
            m(root)

    return mutate


def _step(doc: dict, sid: str) -> dict:
    return next(s for s in doc["steps"] if s["id"] == sid)


def _agent(doc: dict, aid: str) -> dict:
    return next(a for a in doc["agents"] if a["id"] == aid)


def _add_unused_action(doc: dict) -> None:
    doc["actions"]["zz.unused"] = copy.deepcopy(doc["actions"]["message.send"])


def _clone_gate_and_grant_as(doc: dict, key: str) -> None:
    doc[key]["zz.unused"] = copy.deepcopy(doc[key]["message.send"])


def _no_tbd(doc: dict) -> None:
    for i, field in enumerate(doc["fields"].values()):
        if "TBD" in str(field.get("jira", "")):
            field["jira"] = f"customfield_{10000 + i}"


def _one_tbd(doc: dict) -> None:
    _no_tbd(doc)
    doc["fields"]["tenant_id"]["jira"] = "customfield_TBD_tenant"


def _sod_both(doc: dict) -> None:
    proposer = next(a for a in doc["agents"] if "supplier_payment.propose" in a["actions"])
    proposer["actions"].append("supplier_payment.authorize")


def _gate_off(doc: dict) -> None:
    doc["gates"]["credit.decide"]["mode"] = "off"
    doc["gates"]["credit.decide"].pop("when", None)


def _clone_gate_and_grant(doc: dict, key: str) -> None:
    doc[key]["no.such.action"] = copy.deepcopy(doc[key]["message.send"])


# --- the case registry -------------------------------------------------------------------------

@dataclass(frozen=True)
class Case:
    id: str
    site: str  # literal text of the err()/warn() call this case must reach
    fragment: str  # literal text that must be in the reported line
    mutate: Mutator
    kind: str = "error"  # "error" or "warn"
    tokens: tuple[str, ...] = ()  # concrete values (pid, step, ...) that must be in the same line
    added_by: str = ""  # decision (docs/decisions.md) of an error rule the legacy script does not have


CASES: list[Case] = []


def case(
    cid: str, site: str, fragment: str, mutate: Mutator, kind: str = "error", *tokens: str, added_by: str = ""
) -> None:
    assert all(c.id != cid for c in CASES), f"duplicate case id {cid}"
    CASES.append(Case(cid, site, fragment, mutate, kind, tokens, added_by))


# loading
_MISSING = "missing file: {}"
_PARSE = "cannot parse {}: {}"
case("load.missing_roster", _MISSING, "missing file: config/agents/roster.yaml", _delete(ROSTER))
case("load.unparsable_yaml", _PARSE, "cannot parse", _write(ROSTER, "a: [unclosed\n"), "error", ROSTER)
case("load.schema_violation", "{}: schema violation at {}: {}", "schema violation at",
     _yaml(ROSTER, lambda d: d.update(schema_version=2)), "error", "config/agents/roster.yaml", "schema_version")
case("load.no_frontmatter", "{}: no YAML frontmatter", "no YAML frontmatter",
     _write(AGENTS + "o2c-sales.md", "no frontmatter here\n"), "error", "o2c-sales.md")
case("load.bad_frontmatter", "{}: bad frontmatter: {}", "bad frontmatter",
     _write(AGENTS + "o2c-sales.md", "---\nname: [oops\n---\nbody\n"), "error", "o2c-sales.md")

# platform
case("platform.server_name", "contracts/{}.tools.yaml: server name mismatch", "server name mismatch",
     _yaml("contracts/gateway.tools.yaml", lambda d: d.update(server="wrong")), "error", "contracts/gateway.tools.yaml")
case("platform.mcp_server_missing", ".mcp.json: server '{}' from platform.yaml is not configured",
     ".mcp.json: server 'erp'", _json(".mcp.json", lambda d: d["mcpServers"].pop("erp")))

# process
case("process.cycle", "{}: dependency cycle through '{}'", "dependency cycle",
     _yaml(O2C + "process.yaml", lambda d: _step(d, "inquiry").update(depends_on=["quote"])), "error", "o2c")
case("process.id_mismatch", "{}: process_id mismatch between platform.yaml, process.yaml, actions.yaml",
     "process_id mismatch", _yaml(O2C + "actions.yaml", lambda d: d.update(process_id="x2c")), "error", "config/processes/o2c")
case("process.duplicate_step_ids", "{}: duplicate step ids", "duplicate step ids",
     _yaml(O2C + "process.yaml", lambda d: d["steps"][1].update(id="inquiry")), "error", "o2c")
case("process.seq_gap", "{}: step seq must be 1..N without gaps", "step seq must be 1..N",
     _yaml(O2C + "process.yaml", lambda d: d["steps"][2].update(seq=99)), "error", "o2c")
case("process.depends_on_unknown", "{}.{}: depends_on unknown step '{}'", "depends_on unknown step",
     _yaml(O2C + "process.yaml", lambda d: _step(d, "quote").update(depends_on=["no_such_step"])), "error", "o2c.quote", "'no_such_step'")
case("process.unknown_action", "{}.{}: unknown action '{}'", "unknown action",
     _yaml(O2C + "process.yaml", lambda d: _step(d, "inquiry").update(actions=["no.such.action"])), "error", "o2c.inquiry", "'no.such.action'")
case("process.waits_for_unknown_event", "{}.{}: waits_for unknown event '{}'", "waits_for unknown event",
     _yaml(O2C + "process.yaml", lambda d: _step(d, "quote")["waits_for"].update(events=["no.such.event"])), "error", "o2c.quote", "'no.such.event'")
case("process.produced_fact_not_in_schema", "{}.{}: produced fact '{}' is not in the facts schema", "produced fact",
     _yaml(O2C + "process.yaml", lambda d: _step(d, "inquiry")["produces_facts"].append("inquiry.no_such_fact")), "error",
     "o2c.inquiry", "'inquiry.no_such_fact'")
case("process.skip_when_format", "{}.{}: skip_when fact must be case.<group>.<name>", "skip_when fact must be case.",
     _yaml(O2C + "process.yaml", lambda d: _step(d, "contract")["skip_when"]["all"][0].update(fact="quote.amount_twd")), "error", "o2c.contract")
case("process.skip_when_not_in_schema", "{}.{}: skip_when fact '{}' is not in the facts schema", "skip_when fact '",
     _yaml(O2C + "process.yaml", lambda d: _step(d, "contract")["skip_when"]["all"][0].update(fact="case.quote.no_such")), "error",
     "o2c.contract", "case.quote.no_such")
case("process.verify_read_not_erp", "{}: action '{}' verify.read '{}' is not an ERP read tool", "is not an ERP read tool",
     _yaml(O2C + "actions.yaml", lambda d: d["actions"]["message.send"]["verify"].update(read="no_such_tool")), "error",
     "o2c", "'message.send'", "'no_such_tool'")

# process, warnings
case("process.unused_action_W", "{}: action '{}' is not used by any step", "is not used by any step",
     _all(_yaml(O2C + "actions.yaml", _add_unused_action),
          _yaml(APPROVALS, lambda d: _clone_gate_and_grant_as(d, "gates")),
          _yaml(AUTONOMY, lambda d: _clone_gate_and_grant_as(d, "grants"))), "warn", "o2c", "'zz.unused'")
case("process.high_risk_no_compensation_W", "{}: high-risk internal action '{}' has no compensation", "has no compensation",
     _yaml(O2C + "actions.yaml", lambda d: d["actions"]["message.send"].update(risk="high", external_effect=False, compensation=None)),
     "warn", "o2c", "'message.send'")


# roster
case("roster.sdlc_agent_in_roster", "roster: '{}' is an SDLC development agent and must not be in the runtime roster",
     "must not be in the runtime roster",
     _yaml(ROSTER, lambda d: d["agents"].append({"id": "reviewer", "role": "zz", "process_id": "o2c", "actions": []})), "error", "'reviewer'")
case("roster.duplicate_agent_id", "roster: duplicate agent id '{}'", "duplicate agent id",
     _yaml(ROSTER, lambda d: d["agents"].append(copy.deepcopy(_agent(d, "o2c-sales")))), "error", "'o2c-sales'")
case("roster.agent_has_no_file", "roster: agent '{}' has no file .claude/agents/{}.md", "has no file",
     _yaml(ROSTER, lambda d: d["agents"].append({"id": "o2c-ghost", "role": "ghost", "process_id": "o2c", "actions": []})), "error", "'o2c-ghost'")
case("roster.name_differs_from_file", ".claude/agents/{}.md: frontmatter name must equal the file name", "name must equal the file name",
     _text(AGENTS + "o2c-sales.md", "name: o2c-sales\n", "name: o2c-salesx\n"), "error", "o2c-sales.md")
case("roster.agent_file_not_in_roster", ".claude/agents/{}.md: agent is not in the roster", "agent is not in the roster",
     _all(_text(AGENTS + "o2c-credit.md", "name: o2c-credit\n", "name: o2c-extra\n"), lambda r: shutil.copy(
         r / AGENTS / "o2c-credit.md", r / AGENTS / "o2c-extra.md")), "error", "o2c-extra.md")
case("roster.no_tools", ".claude/agents/{}.md: `tools` allowlist is required (never inherit all tools)", "allowlist is required",
     _regex(AGENTS + "o2c-credit.md", r"^tools: .*\n", ""), "error", "o2c-credit.md")
for _bad in ("Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch", "PowerShell", "Monitor"):
    case(f"roster.forbidden_tool_{_bad}", ".claude/agents/{}.md: runtime agents must not have tool '{}'", "must not have tool",
         _text(AGENTS + "o2c-credit.md", "tools: Read, ", f"tools: Read, {_bad}, "), "error", "o2c-credit.md", f"'{_bad}'",
         added_by="XAIOS-71" if _bad in ("PowerShell", "Monitor") else "")
case("roster.agent_tool_not_orchestrator", ".claude/agents/{}.md: only orchestrators may have the Agent tool", "only orchestrators",
     _text(AGENTS + "o2c-credit.md", "tools: Read, ", "tools: Read, Agent(o2c-sales), "), "error", "o2c-credit.md")
case("roster.agent_list_differs", ".claude/agents/{}.md: Agent(...) list differs from roster may_spawn", "differs from roster may_spawn",
     _text(AGENTS + "o2c-orchestrator.md", "Agent(o2c-sales, ", "Agent("), "error", "o2c-orchestrator.md")
case("roster.may_spawn_unknown_agent", "roster: orchestrator '{}' may_spawn unknown agent '{}'", "may_spawn unknown agent",
     _yaml(ROSTER, lambda d: d["orchestrators"][0]["may_spawn"].append("o2c-ghost")), "error", "'o2c-orchestrator'", "'o2c-ghost'")
case("roster.unknown_mcp_server", ".claude/agents/{}.md: tool '{}' uses unknown MCP server", "unknown MCP server",
     _text(AGENTS + "o2c-credit.md", "tools: Read, ", "tools: Read, mcp__nosuch__thing, "), "error", "o2c-credit.md", "'mcp__nosuch__thing'")
case("roster.tool_not_in_contract", ".claude/agents/{}.md: tool '{}' is not in contracts/{}.tools.yaml", "is not in contracts/",
     _text(AGENTS + "o2c-credit.md", "tools: Read, ", "tools: Read, mcp__tracker__no_such_tool, "), "error",
     "o2c-credit.md", "'mcp__tracker__no_such_tool'", "contracts/tracker.tools.yaml")
case("roster.gateway_write_without_actions", ".claude/agents/{}.md: has gateway write tools but no actions in the roster",
     "gateway write tools", _yaml(ROSTER, lambda d: _agent(d, "o2c-credit").update(actions=[])), "error", "o2c-credit.md")
case("roster.preloaded_skill_missing", ".claude/agents/{}.md: preloaded skill '{}' does not exist", "preloaded skill",
     _text(AGENTS + "o2c-credit.md", "  - step-protocol\n", "  - no-such-skill\n"), "error", "o2c-credit.md", "'no-such-skill'")
case("roster.lists_unknown_action", "roster: agent '{}' lists unknown action '{}'", "lists unknown action",
     _yaml(ROSTER, lambda d: _agent(d, "o2c-credit")["actions"].append("no.such.action")), "error", "'o2c-credit'", "'no.such.action'")
case("roster.sod_unknown_action", "{}: action '{}' separation_of_duties lists unknown action '{}'", "separation_of_duties lists unknown",
     _yaml(O2C + "actions.yaml", lambda d: d["actions"]["message.send"].update(separation_of_duties=["no.such.action"])), "error",
     "o2c", "'message.send'", "'no.such.action'")
case("roster.sod_both_ends_one_agent", "roster: agent(s) {} hold both '{}' and '{}' (separation of duties)", "(separation of duties)",
     _yaml(ROSTER, _sod_both), "error", "'supplier_payment.authorize'", "'supplier_payment.propose'")
case("roster.step_role_without_agent", "{}.{}: no agent in the roster has role '{}'", "no agent in the roster has role",
     _yaml(ROSTER, lambda d: _agent(d, "o2c-credit").update(role="creditx")), "error", "o2c.credit_check", "'credit'")
case("roster.role_held_by_two", "{}: role '{}' is held by more than one agent", "held by more than one agent",
     _yaml(ROSTER, lambda d: _agent(d, "o2c-billing").update(role="sales")), "error", "o2c", "'sales'")
case("roster.action_not_granted", "{}.{}: agent '{}' is not granted action '{}'", "is not granted action",
     _yaml(ROSTER, lambda d: _agent(d, "o2c-sales")["actions"].remove("quote.issue")), "error", "o2c.quote", "'o2c-sales'", "'quote.issue'")

# SDLC agents (validate() level; tests/sdlc_integration covers the same rules end to end)
case("sdlc.star_tools", "{}: SDLC agent needs an explicit `tools` allowlist (never `*`, never inherit all tools)", "SDLC agent",
     _regex(AGENTS + "developer.md", r"^tools: .*$", 'tools: "*"'), "error", ".claude/agents/developer.md", "explicit `tools` allowlist")
case("sdlc.no_tools", "{}: SDLC agent needs an explicit `tools` allowlist (never `*`, never inherit all tools)", "SDLC agent",
     _regex(AGENTS + "developer.md", r"^tools: .*\n", ""), "error", ".claude/agents/developer.md", "explicit `tools` allowlist")
case("sdlc.mcp_tool", "{}: SDLC agent must not have MCP tool '{}'", "SDLC agent must not have MCP tool",
     _text(AGENTS + "developer.md", "tools: Read, ", "tools: Read, mcp__tracker__get_case, "), "error",
     ".claude/agents/developer.md", "'mcp__tracker__get_case'")
case("sdlc.agent_tool", "{}: SDLC agent must not have the Agent tool", "SDLC agent must not have the Agent tool",
     _text(AGENTS + "developer.md", "tools: Read, ", "tools: Read, Agent, "), "error", ".claude/agents/developer.md")
case("sdlc.mcp_servers", "{}: SDLC agent must not define `{}` in its frontmatter", "SDLC agent must not define",
     _text(AGENTS + "developer.md", "---\n", "---\nmcpServers: {}\n"), "error", ".claude/agents/developer.md", "`mcpServers`")
case("sdlc.hooks", "{}: SDLC agent must not define `{}` in its frontmatter", "SDLC agent must not define",
     _text(AGENTS + "developer.md", "---\n", "---\nhooks: {}\n"), "error", ".claude/agents/developer.md", "`hooks`")

# tenant
case("tenant.id_differs_from_dir", "tenant {}: tenant.id must equal the directory name", "must equal the directory name",
     _yaml(T + "tenant.yaml", lambda d: d["tenant"].update(id="other-tenant")), "error", "tenant demo-tw-mfg")
case("tenant.value_from_not_found", "tenant {}: {}.{} skip_when value_from '{}' not found in business rules", "not found in business rules",
     _yaml(O2C + "process.yaml", lambda d: _step(d, "contract")["skip_when"]["all"][0].update(value_from="rules.no.such.path")), "error",
     "o2c.contract", "'rules.no.such.path'")
case("tenant.no_approval_gate", "tenant {}: no approval gate for action '{}'", "no approval gate for action",
     _yaml(APPROVALS, lambda d: d["gates"].pop("message.send")), "error", "'message.send'")
case("tenant.no_autonomy_grant", "tenant {}: no autonomy grant for action '{}'", "no autonomy grant for action",
     _yaml(AUTONOMY, lambda d: d["grants"].pop("message.send")), "error", "'message.send'")
case("tenant.approver_role_not_human_role", "tenant {}: gate '{}' approver_role '{}' is not a tenant human role", "approver_role",
     _yaml(APPROVALS, lambda d: d["gates"]["contract.finalize"].update(approver_role="nobody")), "error", "'contract.finalize'", "'nobody'")
case("tenant.mode_above_autonomy_level", "tenant {}: gate '{}' mode '{}' is not permitted at autonomy level {}",
     "is not permitted at autonomy level", _yaml(APPROVALS, lambda d: d["gates"]["contract.finalize"].update(mode="off")), "error",
     "'contract.finalize'", "mode 'off'", "level 2")
case("tenant.level_exceeds_autonomy_cap", "tenant {}: grant '{}' level {} exceeds the action's autonomy_cap {}", "exceeds the action's autonomy_cap",
     _yaml(AUTONOMY, lambda d: d["grants"]["supplier_payment.authorize"].update(level=3)), "error", "'supplier_payment.authorize'", "level 3", "autonomy_cap 2")
case("tenant.certification_without_ref", "tenant {}: grant '{}' basis certification needs certification_ref", "needs certification_ref",
     _yaml(AUTONOMY, lambda d: d["grants"]["message.send"].update(basis="certification")), "error", "'message.send'")
case("tenant.demo_seed_in_production", "tenant {}: grant '{}' uses demo_seed in a production tenant", "uses demo_seed in a production tenant",
     _yaml(T + "tenant.yaml", lambda d: d["tenant"].update(environment="production")), "error", "'message.send'")
case("tenant.gate_uses_undeclared_fact", "tenant {}: gate '{}' uses fact '{}' that the action does not declare",
     "that the action does not declare",
     _yaml(APPROVALS, lambda d: d["gates"]["quote.issue"]["when"]["any"][0].update(fact="derived.no_such_fact")), "error",
     "'quote.issue'", "'derived.no_such_fact'")
case("tenant.off_gate_with_escalations", "tenant {}: gate '{}' mode 'off' must not declare escalations",
     "must not declare escalations",
     _yaml(APPROVALS, lambda d: d["gates"]["stock.reserve"].update(
         escalations=[{"when": {"any": [{"fact": "case.quote.amount_twd", "op": "gt", "value": 1}]},
                       "approver_role": "finance_manager"}])),
     "error", "'stock.reserve'", added_by="D30")
case("tenant.escalation_role_not_human_role",
     "tenant {}: gate '{}' escalation approver_role '{}' is not a tenant human role", "escalation approver_role",
     _yaml(APPROVALS, lambda d: d["gates"]["quote.issue"]["escalations"][0].update(approver_role="nobody")), "error",
     "'quote.issue'", "'nobody'", added_by="D30")
case("tenant.escalation_uses_undeclared_fact",
     "tenant {}: gate '{}' escalation uses fact '{}' that the action does not declare", "escalation uses fact",
     _yaml(APPROVALS, lambda d: d["gates"]["quote.issue"]["escalations"][0]["when"]["any"][0].update(
         fact="derived.no_such_fact")), "error", "'quote.issue'", "'derived.no_such_fact'", added_by="D30")
case("tenant.gate_for_unknown_action", "tenant {}: gate for unknown action '{}'", "gate for unknown action",
     _yaml(APPROVALS, lambda d: _clone_gate_and_grant(d, "gates")), "error", "'no.such.action'")
case("tenant.grant_for_unknown_action", "tenant {}: autonomy grant for unknown action '{}'", "autonomy grant for unknown action",
     _yaml(AUTONOMY, lambda d: _clone_gate_and_grant(d, "grants")), "error", "'no.such.action'")
case("tenant.exception_owner_not_human_role", "tenant {}: exception type '{}' owner role '{}' is not a tenant human role", "exception type",
     _yaml(O2C + "process.yaml", lambda d: d["exception_types"][0].update(default_owner_role="nobody")), "error", "'nobody'")
case("tenant.jira_item_type_unmapped", "tenant {}: {} has no mapping for item type '{}'", "no mapping for item type",
     _yaml(JIRA, lambda d: d["item_types"].pop("case")), "error", "work-tracker.jira.yaml", "'case'")
case("tenant.jira_status_unmapped", "tenant {}: {} has no mapping for status {}.{}", "no mapping for status",
     _yaml(JIRA, lambda d: d["statuses"]["step"].pop("done")), "error", "work-tracker.jira.yaml", "step.done")
case("tenant.jira_role_group_missing", "tenant {}: {} has no group for human role '{}'", "no group for human role",
     _yaml(JIRA, lambda d: d["identities"]["human_role_groups"].pop("cfo")), "error", "work-tracker.jira.yaml", "'cfo'")
case("tenant.adapter_config_missing", "tenant {}: work_tracker adapter config '{}' not found", "adapter config",
     _delete(JIRA), "error", "'adapters/work-tracker.jira.yaml'")

# tenant, warnings
case("tenant.gate_off_high_risk_W", "tenant {}: gate for high-risk action '{}' is off", "is off",
     _all(_yaml(AUTONOMY, lambda d: d["grants"]["credit.decide"].update(level=4)), _yaml(APPROVALS, _gate_off)), "warn", "'credit.decide'")
case("tenant.jira_tbd_field_ids_W", "tenant {}: {} still has TBD Jira field ids: {}", "still has TBD Jira field ids",
     _yaml(JIRA, _one_tbd), "warn", "work-tracker.jira.yaml", "ids: tenant_id")

# assurance
SCEN = "assurance/scenarios.p2p.yaml"
case("assurance.unknown_process_id", "{}: unknown process_id '{}'", "unknown process_id",
     _yaml(SCEN, lambda d: d.update(process_id="zzz")), "error", "assurance/scenarios.p2p.yaml", "'zzz'")
case("assurance.duplicate_scenario_ids", "{}: duplicate scenario ids", "duplicate scenario ids",
     _yaml(SCEN, lambda d: d["scenarios"][1].update(id=d["scenarios"][0]["id"])), "error", "assurance/scenarios.p2p.yaml")
case("assurance.unknown_step", "{} {}: unknown step '{}' in {}", "unknown step",
     _yaml(SCEN, lambda d: d["scenarios"][0]["expect"].update(steps_skipped=["no_such_step"])), "error",
     "P01_happy_path", "'no_such_step'", "steps_skipped")
case("assurance.unknown_action", "{} {}: unknown action '{}' in {}", "unknown action",
     _yaml(SCEN, lambda d: d["scenarios"][0]["expect"].update(approvals_requested_for=["no.such.action"])), "error",
     "P01_happy_path", "'no.such.action'", "approvals_requested_for")
case("assurance.human_decisions_unknown_action", "{} {}: human_decisions for unknown action '{}'", "human_decisions for unknown action",
     _yaml(SCEN, lambda d: d["scenarios"][2].update(human_decisions={"no.such.action": "reject"})), "error", "'no.such.action'")
case("assurance.unknown_exception_type", "{} {}: unknown exception type '{}'", "unknown exception type",
     _yaml(SCEN, lambda d: d["scenarios"][2]["expect"].update(open_exception_types=["no_such_exception"])), "error", "'no_such_exception'")
case("assurance.certification_unknown_scenario", "assurance/{} {}: unknown scenario '{}'", "unknown scenario",
     _yaml("assurance/certification.p2p.yaml", lambda d: d["criteria"]["level_2"]["required_scenarios_pass"].append("NO_SUCH")), "error",
     "certification.p2p.yaml level_2", "'NO_SUCH'")
case("assurance.no_scenarios_file", "assurance: no scenarios file for process '{}'", "no scenarios file for process",
     _delete(SCEN), "error", "'p2p'")

# console and runtime
case("console.step_label_missing", "console.yaml: step_labels.{} has no label for step '{}'", "has no label for step",
     _yaml(CONSOLE, lambda d: d["step_labels"]["o2c"].pop("quote")), "error", "step_labels.o2c", "'quote'")
case("console.step_label_unknown_step", "console.yaml: step_labels.{} has unknown step '{}'", "has unknown step",
     _yaml(CONSOLE, lambda d: d["step_labels"]["o2c"].update(no_such_step="x")), "error", "step_labels.o2c", "'no_such_step'")
case("console.alert_unknown_exception_type", "console.yaml: process_views.{} alerts on unknown exception type '{}'",
     "alerts on unknown exception type",
     _yaml(CONSOLE, lambda d: d["process_views"]["o2c"].update(alert_on_exception_types=["no_such_exception"])), "error",
     "process_views.o2c", "'no_such_exception'")
case("console.role_label_missing", "console.yaml: role_labels.{} has no label for role '{}'", "has no label for role",
     _yaml(CONSOLE, lambda d: d["role_labels"]["o2c"].pop("sales")), "error", "role_labels.o2c", "'sales'")
case("runtime.settings_unparsable", _PARSE, "cannot parse config/runtime/settings.runtime.json",
     _write("config/runtime/settings.runtime.json", "{not json"), "error")
case("runtime.settings_deny_missing_powershell", "config/runtime/settings.runtime.json: permissions.deny must include '{}'",
     "permissions.deny must include", _json("config/runtime/settings.runtime.json",
                                            lambda d: d["permissions"]["deny"].remove("PowerShell")), "error", "'PowerShell'",
     added_by="XAIOS-71")


# --- the runner --------------------------------------------------------------------------------

def site_regex(template: str) -> re.Pattern[str]:
    return re.compile(".*".join(re.escape(part) for part in template.split("{}")), re.DOTALL)


@pytest.fixture(scope="module")
def baseline() -> Report:
    report = validate(REPO)
    assert report.errors == []
    return report


@pytest.fixture
def both(repo_copy: Path) -> Path:
    shutil.copy(LEGACY, repo_copy / "scripts" / "validate_config_legacy.py")
    return repo_copy


def _start(script: Path) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-I", str(script)], cwd=script.parents[1], stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )


def _finish(proc: subprocess.Popen[bytes]) -> tuple[int, bytes]:
    try:
        out, _ = proc.communicate(timeout=180)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    return proc.returncode, out


_SUMMARY = re.compile(r"(\d+) error\(s\), (\d+) warning\(s\)")


def non_message_difference(text: str, legacy: str) -> str:
    """Compare everything except the ERROR/WARN lines of an ``added_by`` case (those are sorted-compared).

    The remaining lines (blank line, summary, anything extra) must equal the legacy ones in order; the
    summary must say exactly one more error than legacy and the same warnings. Returns "" when they
    match, else a description of the first difference. An unparsable summary is a difference, not a skip.
    """

    def split(output: str) -> tuple[list[str], list[re.Match[str]]]:
        rest = [line for line in output.split("\n") if not line.startswith(("ERROR ", "WARN  "))]
        found = [m for m in (_SUMMARY.fullmatch(line) for line in rest) if m]
        return [_SUMMARY.sub("<summary>", line) if _SUMMARY.fullmatch(line) else line for line in rest], found

    new_rest, new_sum = split(text)
    old_rest, old_sum = split(legacy)
    if len(new_sum) != 1 or len(old_sum) != 1:
        return f"summary line not found exactly once (new {len(new_sum)}, legacy {len(old_sum)})"
    if new_rest != old_rest:
        return f"non-ERROR/WARN lines differ: {new_rest!r} != {old_rest!r}"
    want = (int(old_sum[0].group(1)) + 1, int(old_sum[0].group(2)))
    got = (int(new_sum[0].group(1)), int(new_sum[0].group(2)))
    if got != want:
        return f"summary (errors, warnings) is {got}, expected {want}"
    return ""


_LEGACY_OUT = "WARN  w1\nERROR e1\n\n1 error(s), 1 warning(s)\n"
_NEW_OUT = "WARN  w1\nERROR e1\nERROR e2\n\n2 error(s), 1 warning(s)\n"


def test_non_message_difference_accepts_the_expected_form() -> None:
    assert non_message_difference(_NEW_OUT, _LEGACY_OUT) == ""


def test_non_message_difference_rejects_an_extra_line() -> None:
    extra = _NEW_OUT.replace("\n\n2 error", "\nnote: extra\n\n2 error")
    assert non_message_difference(extra, _LEGACY_OUT) != ""
    assert non_message_difference(_NEW_OUT.replace("\n\n2 error", "\n\n\n2 error"), _LEGACY_OUT) != ""


@pytest.mark.parametrize("summary", ["1 error(s), 1 warning(s)", "3 error(s), 1 warning(s)", "2 error(s), 2 warning(s)"])
def test_non_message_difference_rejects_a_wrong_summary(summary: str) -> None:
    assert non_message_difference(_NEW_OUT.replace("2 error(s), 1 warning(s)", summary), _LEGACY_OUT) != ""


def test_non_message_difference_fails_on_an_unparsable_summary() -> None:
    assert non_message_difference(_NEW_OUT.replace("error(s)", "errors"), _LEGACY_OUT) != ""
    assert non_message_difference(_NEW_OUT, _LEGACY_OUT.replace("error(s)", "errors")) != ""


@pytest.mark.parametrize("c", CASES, ids=[c.id for c in CASES])
def test_break_is_caught(c: Case, both: Path, baseline: Report) -> None:
    c.mutate(both)
    # The two scripts and the in-process validate are independent read-only runs of the same
    # mutated tree: start both scripts first so the three take turns on different cores.
    procs = [_start(both / "scripts" / "validate_config.py"), _start(both / "scripts" / "validate_config_legacy.py")]
    try:
        report = validate(both)
        new, old = (_finish(p) for p in procs)
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
            try:
                p.communicate()  # always: closes both pipes, also of a child that already exited
            except (OSError, ValueError):
                pass
    is_error = c.kind == "error"
    lines = report.errors if is_error else report.warnings
    known = baseline.errors if is_error else baseline.warnings
    rx = site_regex(c.site)
    # config.py builds paths with Path.relative_to, so on Windows they contain backslashes (the module
    # docstring promises POSIX form; changing that is outside XAIOS-36). Match on the POSIX form.
    hits = [
        line
        for line in lines
        if line not in known
        and rx.fullmatch(line.replace("\\", "/"))
        and c.fragment in line.replace("\\", "/")
        and all(t in line.replace("\\", "/") for t in c.tokens)
    ]
    assert hits, f"{c.id}: no new {c.kind} from site {c.site!r} with {c.fragment!r} {c.tokens}; got {lines}"

    code, out = new
    text = out.decode("utf-8").replace("\r\n", "\n")
    if c.added_by:
        # A rule added on purpose after the frozen baseline: the legacy script accepts the break,
        # and the only difference is this one error (every other message is unchanged).
        def messages(output: str) -> list[str]:
            return [line for line in output.split("\n") if line.startswith(("ERROR ", "WARN  "))]

        legacy = old[1].decode("utf-8").replace("\r\n", "\n")
        assert old[0] == 0
        assert sorted(messages(text)) == sorted([*messages(legacy), f"ERROR {hits[0]}"])
        assert non_message_difference(text, legacy) == "", "output outside ERROR/WARN lines differs from legacy"
    else:
        assert new == old, "shell and legacy script differ"
    if is_error:
        assert code == 1
        assert f"ERROR {hits[0]}\n" in text
    else:
        assert report.errors == [], "a W case must only add a warning"
        assert code == 0
        assert f"WARN  {hits[0]}\n" in text


def test_only_the_d30_escalation_rules_differ_from_the_legacy_script() -> None:
    """Another rule may leave the byte-identical comparison only by changing this list."""
    assert {c.id: c.added_by for c in CASES if c.added_by} == {
        "tenant.off_gate_with_escalations": "D30",
        "tenant.escalation_role_not_human_role": "D30",
        "tenant.escalation_uses_undeclared_fact": "D30",
        "roster.forbidden_tool_PowerShell": "XAIOS-71",
        "roster.forbidden_tool_Monitor": "XAIOS-71",
        "runtime.settings_deny_missing_powershell": "XAIOS-71",
    }
