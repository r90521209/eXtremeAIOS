"""Gateway startup checks, runtime downgrade state and suspend flag (XAIOS-58).

Every case breaks one thing in a temporary copy of the repository configuration (``repo_copy``)
and asserts the reason on stderr and that no actions.sqlite was created. The "removal" tests
disable the one rule or check that reports the reason and show that the same broken copy then
starts: nothing else would catch it, so removing the check makes these tests fail.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from aios.common import config as config_module
from aios.common import context
from aios.common.config import validate
from aios.common.errors import ToolError
from aios.gateway import engine, policy

TENANT = "demo-tw-mfg"
T = f"config/tenants/{TENANT}/"
APPROVALS = T + "policy/approvals.yaml"
AUTONOMY = T + "policy/autonomy.yaml"
RULES = T + "policy/business-rules.yaml"
O2C_ACTIONS = "config/processes/o2c/actions.yaml"
ROSTER = "config/agents/roster.yaml"
WRITE_TOOLS = ["submit_action", "execute_action", "cancel_action"]
READ_TOOLS = ["list_actions", "simulate_action", "get_action"]


class StubErp:
    """Stands in for the ERP adapter."""


class StubTracker:
    """Stands in for the tracker rules layer."""


@pytest.fixture(autouse=True)
def tenant_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path / "data" / TENANT
    context._reset_for_tests()


def _start(root: Path) -> engine.Gateway:
    return engine.start(erp=StubErp(), tracker=StubTracker(), root=root)


def _refused(root: Path, capsys: pytest.CaptureFixture[str], tenant_dir: Path) -> str:
    """Start must exit 1 without creating the store; returns the ERROR lines of stderr.

    Warnings are dropped: a rule weakened to a warning must not satisfy these tests.
    """
    capsys.readouterr()
    with pytest.raises(SystemExit) as info:
        engine.start_or_exit(erp=StubErp(), tracker=StubTracker(), root=root)
    assert info.value.code == 1
    assert not (tenant_dir / "gateway" / "actions.sqlite").exists()
    captured = capsys.readouterr()
    assert captured.out == ""
    errors = [line for line in captured.err.splitlines() if line.startswith("ERROR ")]
    return "\n".join(errors).replace("\\", "/")


def _yaml(rel: str, change: Callable[[dict[str, Any]], Any]) -> Callable[[Path], None]:
    def mutate(root: Path) -> None:
        path = root / rel
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        change(doc)
        path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8", newline="")

    return mutate


def _empty(rel: str) -> Callable[[Path], None]:
    def mutate(root: Path) -> None:
        (root / rel).write_text("", encoding="utf-8", newline="")

    return mutate


def _payables_also_authorizes(roster: dict[str, Any]) -> None:
    agent = next(a for a in roster["agents"] if a["id"] == "p2p-payables")
    agent["actions"].append("supplier_payment.authorize")


# (break, text that must appear on stderr)
VIOLATIONS = {
    "actions-schema": (
        _yaml(O2C_ACTIONS, lambda d: d["actions"]["quote.issue"].update(surprise=1)),
        "config/processes/o2c/actions.yaml: schema violation",
    ),
    "roster-schema": (
        _yaml(ROSTER, lambda d: d["agents"][0].update(surprise=1)),
        "config/agents/roster.yaml: schema violation",
    ),
    "approvals-schema": (
        _yaml(APPROVALS, lambda d: d["defaults"].update(surprise=1)),
        f"tenant {TENANT}: approvals: schema violation",
    ),
    "autonomy-schema": (
        _yaml(AUTONOMY, lambda d: d["grants"]["quote.issue"].update(surprise=1)),
        f"tenant {TENANT}: autonomy: schema violation",
    ),
    "rules-missing": (lambda root: (root / RULES).unlink(), f"missing file: {RULES}"),
    "value-from": (
        _yaml(RULES, lambda d: d["contract"].pop("skip_when_amount_twd_lte")),
        "contract.skip_when_amount_twd_lte' not found in business rules",
    ),
    "no-gate": (
        _yaml(APPROVALS, lambda d: d["gates"].pop("quote.issue")),
        "no approval gate for action 'quote.issue'",
    ),
    "no-grant": (
        _yaml(AUTONOMY, lambda d: d["grants"].pop("quote.issue")),
        "no autonomy grant for action 'quote.issue'",
    ),
    "gate-mode": (
        _yaml(AUTONOMY, lambda d: d["grants"]["stock.reserve"].update(level=3)),
        "gate 'stock.reserve' mode 'off' is not permitted at autonomy level 3",
    ),
    "autonomy-cap": (
        _yaml(AUTONOMY, lambda d: d["grants"]["supplier_payment.authorize"].update(level=3)),
        "level 3 exceeds the action's autonomy_cap 2",
    ),
    "separation-of-duties": (
        _yaml(ROSTER, _payables_also_authorizes),
        "(separation of duties)",
    ),
}


def test_current_configuration_starts(repo_copy: Path, tenant_dir: Path) -> None:
    gateway = _start(repo_copy)
    assert {"quote.issue", "supplier_payment.authorize", "period.lock"} <= set(gateway.actions)
    assert "quote.issue" in gateway.roster["o2c-sales"]["actions"]
    assert gateway.approvals["gates"]["quote.issue"]["mode"] == "conditional"
    assert gateway.autonomy["grants"]["quote.issue"]["level"] == 3
    assert gateway.business_rules["contract"]["skip_when_amount_twd_lte"] == 200000
    assert isinstance(gateway.erp, StubErp)
    assert isinstance(gateway.tracker, StubTracker)
    assert gateway.store.path == tenant_dir / "gateway" / "actions.sqlite"
    assert gateway.store.path.is_file()


@pytest.mark.parametrize("name", VIOLATIONS)
def test_violation_refuses_to_start(
    name: str, repo_copy: Path, tenant_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    mutate, reason = VIOLATIONS[name]
    mutate(repo_copy)
    assert reason in _refused(repo_copy, capsys, tenant_dir)


def _drop_rule(monkeypatch: pytest.MonkeyPatch, *fragments: str) -> None:
    """Disable the validator rules whose message contains one of ``fragments``."""
    original = config_module._Check.err

    def err(self, message: str) -> None:
        if not any(fragment in message.replace("\\", "/") for fragment in fragments):
            original(self, message)

    monkeypatch.setattr(config_module._Check, "err", err)


# Not listed: these stay refused by a second line (the gateway's mode check for gate-mode,
# no-gate and no-grant; value_from for rules-missing). test_violation_refuses_to_start still
# fails without their rule for all but gate-mode, because the asserted reason disappears.
SOLE_RULE = [
    "actions-schema",
    "roster-schema",
    "approvals-schema",
    "autonomy-schema",
    "value-from",
    "autonomy-cap",
    "separation-of-duties",
]


@pytest.mark.parametrize("name", SOLE_RULE)
def test_without_the_rule_the_broken_copy_would_start(
    name: str, repo_copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mutate, reason = VIOLATIONS[name]
    mutate(repo_copy)
    _drop_rule(monkeypatch, reason)
    _start(repo_copy)


def _unenforced_ceiling(root: Path) -> None:
    _yaml(T + "tenant.yaml", lambda d: d["autonomy"].update(enforce_ceiling=False))(root)
    VIOLATIONS["gate-mode"][0](root)


def test_gate_mode_is_checked_even_when_the_ceiling_is_not_enforced(
    repo_copy: Path, tenant_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _unenforced_ceiling(repo_copy)
    assert validate(repo_copy, TENANT).errors == []  # validate_config behaves as before
    assert VIOLATIONS["gate-mode"][1] in _refused(repo_copy, capsys, tenant_dir)


def test_without_the_gateway_mode_check_the_unenforced_copy_would_start(
    repo_copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _unenforced_ceiling(repo_copy)
    monkeypatch.setattr(engine, "_check_gate_modes", lambda config: [])
    _start(repo_copy)


EMPTY_FILES = {
    "roster": (ROSTER, "roster: missing or empty"),
    "approvals": (APPROVALS, "approval gates: missing or empty"),
    "autonomy": (AUTONOMY, "autonomy grants: missing or empty"),
}


@pytest.mark.parametrize("name", EMPTY_FILES)
def test_empty_document_refuses_to_start(
    name: str, repo_copy: Path, tenant_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The validator accepts these empty files (it skips the checks), so the gateway must not."""
    rel, reason = EMPTY_FILES[name]
    _empty(rel)(repo_copy)
    assert validate(repo_copy, TENANT).errors == []
    assert reason in _refused(repo_copy, capsys, tenant_dir)


@pytest.mark.parametrize("missing", ["erp", "tracker"])
def test_missing_injected_interface_refuses_to_start(
    missing: str, repo_copy: Path, tenant_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    arguments: dict[str, Any] = {"erp": StubErp(), "tracker": StubTracker(), "root": repo_copy}
    del arguments[missing]
    with pytest.raises(SystemExit) as info:
        engine.start_or_exit(**arguments)
    assert info.value.code == 1
    name = {"erp": "ERP adapter", "tracker": "tracker rules layer"}[missing]
    assert f"missing injected interface: {name}" in capsys.readouterr().err
    assert not (tenant_dir / "gateway" / "actions.sqlite").exists()


def test_crash_during_startup_refuses_to_start(
    repo_copy: Path, tenant_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo_copy / "contracts" / "gateway.tools.yaml").write_text("server: gateway\n", encoding="utf-8", newline="")
    assert "ERROR " in _refused(repo_copy, capsys, tenant_dir)


# --- runtime downgrade state -------------------------------------------------------------------


def _state(tenant_dir: Path, content: str) -> Path:
    path = tenant_dir / "gateway" / "autonomy_state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="")
    return path


@pytest.mark.parametrize(
    ("configured", "runtime", "expected"), [(3, 2, 2), (3, 1, 1), (2, 4, 2), (3, None, 3)]
)
def test_effective_level_is_the_lower_one(
    configured: int, runtime: int | None, expected: int, repo_copy: Path, tenant_dir: Path
) -> None:
    action = "quote.issue" if configured == 3 else "contract.finalize"
    if runtime is not None:
        _state(tenant_dir, json.dumps({action: runtime}))
    gateway = _start(repo_copy)
    assert gateway.autonomy["grants"][action]["level"] == configured
    assert gateway.effective_level(action) == expected


def test_downgrade_below_the_gate_mode_still_starts(repo_copy: Path, tenant_dir: Path) -> None:
    _state(tenant_dir, '{"quote.issue": 2}')
    assert _start(repo_copy).effective_level("quote.issue") == 2


BAD_STATES = {
    "not-json": "{not json",
    "empty": "",
    "not-an-object": "[]",
    "level-zero": '{"quote.issue": 0}',
    "level-six": '{"quote.issue": 6}',
    "level-text": '{"quote.issue": "2"}',
    "level-float": '{"quote.issue": 2.0}',
    "level-bool": '{"quote.issue": true}',
    "level-null": '{"quote.issue": null}',
    "unknown-action": '{"no.such": 2}',
    "repeated-key": '{"quote.issue": 1, "quote.issue": 5}',
}


@pytest.mark.parametrize("name", BAD_STATES)
def test_unreadable_downgrade_state_refuses_to_start(
    name: str, repo_copy: Path, tenant_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _state(tenant_dir, BAD_STATES[name])
    err = _refused(repo_copy, capsys, tenant_dir)
    assert "autonomy_state.json" in err


def test_downgrade_state_that_is_not_a_file_refuses_to_start(
    repo_copy: Path, tenant_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tenant_dir / "gateway" / "autonomy_state.json").mkdir(parents=True)
    assert "autonomy_state.json" in _refused(repo_copy, capsys, tenant_dir)


def test_later_downgrade_applies_and_a_broken_file_fails_the_query(
    repo_copy: Path, tenant_dir: Path
) -> None:
    gateway = _start(repo_copy)
    assert gateway.effective_level("quote.issue") == 3
    path = _state(tenant_dir, '{"quote.issue": 2}')
    assert gateway.effective_level("quote.issue") == 2
    _state(tenant_dir, '{"quote.issue": 1}')
    assert gateway.effective_level("quote.issue") == 1
    path.write_text("{", encoding="utf-8", newline="")
    with pytest.raises(policy.AutonomyStateError, match="autonomy_state.json"):
        gateway.effective_level("quote.issue")


def test_effective_level_of_an_unknown_action(repo_copy: Path) -> None:
    with pytest.raises(ToolError) as info:
        _start(repo_copy).effective_level("no.such")
    assert info.value.code == "UNKNOWN_ACTION"


# --- suspend flag ------------------------------------------------------------------------------


def _flag(tenant_dir: Path) -> Path:
    path = tenant_dir / "gateway" / "suspended.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _assert_suspended(gateway: engine.Gateway, tool: str) -> None:
    with pytest.raises(ToolError) as info:
        gateway.check_not_suspended(tool)
    assert info.value.code == "SUSPENDED"
    assert info.value.retryable is False


@pytest.mark.parametrize("content", ['{"reason": "chain broken"}', "", "{broken"])
@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_write_tools_are_refused_while_suspended(
    tool: str, content: str, repo_copy: Path, tenant_dir: Path
) -> None:
    gateway = _start(repo_copy)  # the flag appears after startup
    gateway.check_not_suspended(tool)
    _flag(tenant_dir).write_text(content, encoding="utf-8", newline="")
    _assert_suspended(gateway, tool)


@pytest.mark.parametrize("tool", WRITE_TOOLS)
def test_flag_present_at_startup_does_not_block_startup(
    tool: str, repo_copy: Path, tenant_dir: Path
) -> None:
    _flag(tenant_dir).mkdir()  # anything at that name counts
    _assert_suspended(_start(repo_copy), tool)


def test_read_tools_pass_while_suspended_and_unknown_tools_do_not(
    repo_copy: Path, tenant_dir: Path
) -> None:
    gateway = _start(repo_copy)
    for tool in READ_TOOLS + WRITE_TOOLS:
        gateway.check_not_suspended(tool)
    _flag(tenant_dir).write_text("{}", encoding="utf-8", newline="")
    for tool in READ_TOOLS:
        gateway.check_not_suspended(tool)
    _assert_suspended(gateway, "some_new_tool")


def test_flag_that_cannot_be_checked_counts_as_present(
    repo_copy: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway = _start(repo_copy)
    original = os.lstat

    def lstat(path, *args, **kwargs):
        if str(path).endswith("suspended.json"):
            raise PermissionError("denied")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(engine.os, "lstat", lstat)
    _assert_suspended(gateway, "submit_action")
