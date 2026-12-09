"""Independent tester cases for XAIOS-58: attempts to get around the startup and store controls.

Everything lives in tmp_path; configuration is broken only in the ``repo_copy`` copy.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from aios.common import context
from aios.common.errors import ToolError
from aios.gateway import engine, policy
from aios.gateway.store import ActionStore, IllegalTransition

TENANT = "demo-tw-mfg"
POLICY = f"config/tenants/{TENANT}/policy/"
DOCUMENTS = [
    "config/processes/o2c/actions.yaml",
    "config/agents/roster.yaml",
    POLICY + "approvals.yaml",
    POLICY + "autonomy.yaml",
    POLICY + "business-rules.yaml",
]


@pytest.fixture(autouse=True)
def tenant_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path / "data" / TENANT
    context._reset_for_tests()


def _start(root: Path) -> engine.Gateway:
    return engine.start(erp=object(), tracker=object(), root=root)


def _assert_refused(root: Path, tenant_dir: Path) -> str:
    with pytest.raises(engine.GatewayStartupError) as info:
        _start(root)
    assert info.value.reasons
    assert not (tenant_dir / "gateway" / "actions.sqlite").exists()
    return "\n".join(info.value.reasons).replace("\\", "/")


@pytest.mark.parametrize("content", ["", "# only a comment\n", "{}\n", "[]\n", "a: [unclosed\n"])
@pytest.mark.parametrize("rel", DOCUMENTS)
def test_empty_or_malformed_document_refuses_to_start(
    rel: str, content: str, repo_copy: Path, tenant_dir: Path
) -> None:
    (repo_copy / rel).write_text(content, encoding="utf-8", newline="")
    _assert_refused(repo_copy, tenant_dir)


@pytest.mark.parametrize("rel", DOCUMENTS)
def test_missing_document_refuses_to_start(rel: str, repo_copy: Path, tenant_dir: Path) -> None:
    (repo_copy / rel).unlink()
    assert f"missing file: {rel}" in _assert_refused(repo_copy, tenant_dir)


def test_no_declared_process_refuses_to_start(repo_copy: Path, tenant_dir: Path) -> None:
    path = repo_copy / "config" / "platform.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    doc["processes"] = []
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8", newline="")
    _assert_refused(repo_copy, tenant_dir)


@pytest.mark.parametrize("tenant", [None, "no-such-tenant", "../demo-tw-mfg"])
def test_unusable_tenant_refuses_to_start(
    tenant: str | None, repo_copy: Path, tenant_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if tenant is None:
        monkeypatch.delenv("AIOS_TENANT")
    else:
        monkeypatch.setenv("AIOS_TENANT", tenant)
    context._reset_for_tests()
    with pytest.raises(engine.GatewayStartupError):
        _start(repo_copy)
    assert list(tenant_dir.parent.rglob("actions.sqlite")) == []


def test_corrupt_action_store_refuses_to_start_and_is_left_alone(
    repo_copy: Path, tenant_dir: Path
) -> None:
    path = tenant_dir / "gateway" / "actions.sqlite"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"this is not a database" * 100)
    with pytest.raises(engine.GatewayStartupError):
        _start(repo_copy)
    assert path.read_bytes() == b"this is not a database" * 100


UNREADABLE = {
    "whitespace": b"  \n",
    "bom": b'\xef\xbb\xbf{"quote.issue": 2}',
    "not-utf8": b"\xff\xfe\x00",
    "null": b"null",
    "nan": b'{"quote.issue": NaN}',
    "negative": b'{"quote.issue": -1}',
    "nested": b'{"quote.issue": {"level": 2}}',
    "trailing-data": b'{"quote.issue": 2} {}',
    "deeply-nested": b"[" * 100_000,
    "huge-integer": b'{"quote.issue": ' + b"9" * 10_000 + b"}",
    "one-good-one-bad": b'{"quote.issue": 2, "no.such": 1}',
}


@pytest.mark.parametrize("name", UNREADABLE)
def test_state_gone_bad_after_startup_never_falls_back_to_the_configured_level(
    name: str, repo_copy: Path, tenant_dir: Path
) -> None:
    gateway = _start(repo_copy)
    path = tenant_dir / "gateway" / "autonomy_state.json"
    path.write_bytes(UNREADABLE[name])
    # Asked for the broken entry or for another action: the whole file is untrusted.
    for action_type in ("quote.issue", "stock.reserve"):
        with pytest.raises(policy.AutonomyStateError, match="autonomy_state.json"):
            gateway.effective_level(action_type)
    with pytest.raises(engine.GatewayStartupError, match="autonomy_state.json"):
        _start(repo_copy)


def test_suspend_flag_follows_the_file_and_belongs_to_one_tenant(
    repo_copy: Path, tenant_dir: Path
) -> None:
    gateway = _start(repo_copy)
    other = tenant_dir.parent / "another" / "gateway" / "suspended.json"
    other.parent.mkdir(parents=True)
    other.write_text("{}", encoding="utf-8", newline="")
    gateway.check_not_suspended("submit_action")
    flag = tenant_dir / "gateway" / "suspended.json"
    for _ in range(2):
        flag.write_text("{}", encoding="utf-8", newline="")
        with pytest.raises(ToolError, match="suspended"):
            gateway.check_not_suspended("submit_action")
        flag.unlink()
        gateway.check_not_suspended("submit_action")


@pytest.mark.parametrize("tool", ["", "SUBMIT_ACTION", "Get_Action", "get_action ", "mcp__gateway__get_action"])
def test_only_the_exact_read_tool_names_pass_while_suspended(
    tool: str, repo_copy: Path, tenant_dir: Path
) -> None:
    gateway = _start(repo_copy)
    (tenant_dir / "gateway" / "suspended.json").write_bytes(b"")
    with pytest.raises(ToolError) as info:
        gateway.check_not_suspended(tool)
    assert info.value.code == "SUSPENDED"


def _record(**extra: Any) -> dict[str, Any]:
    record = {
        "action_id": "A1",
        "tenant_id": TENANT,
        "case_id": "C-1",
        "step_item_id": "S-1",
        "action_type": "quote.issue",
        "actor": "o2c-sales",
        "state": "simulated",
        "payload": {"lines": [{"qty": 1}]},
        "payload_hash": "hash-1",
        "created_at": "2026-12-08T09:00:00+00:00",
        "policy_version": "v1",
    }
    record.update(extra)
    return record


_AT = "2026-12-09T09:00:00+00:00"


def test_bound_content_is_not_reachable_through_shared_objects() -> None:
    store = ActionStore()
    record = _record()
    created = store.create(record)
    record["payload"]["lines"][0]["qty"] = 999
    created["payload"]["lines"][0]["qty"] = 999
    store.get("A1")["payload"]["lines"][0]["qty"] = 999
    changes = {"gate": {"mode": "required"}, "approval": {"item_id": "AP-1"}}
    result = store.transition("A1", "simulated", "pending_approval", changes)
    assert result["payload"] == {"lines": [{"qty": 1}]}
    assert store.get("A1")["payload"] == {"lines": [{"qty": 1}]}


@pytest.mark.parametrize(
    ("winner", "loser"),
    [
        ("expired", "approved"),  # cancelled first: a late approval must not revive it
        ("pending_approval", "approved"),  # sent to a human first: no auto approval afterwards
        ("approved", "expired"),
    ],
)
def test_second_caller_with_a_stale_state_changes_nothing(winner: str, loser: str) -> None:
    first, second = ActionStore(), ActionStore()
    first.create(_record(gate={"mode": "off", "approval_required": False}))
    assert second.get("A1")["state"] == "simulated"
    auto = {"item_id": None, "decided_by": "policy", "decision": "auto_by_policy", "decided_at": _AT}
    won = {
        "approved": {"approval": auto},
        "pending_approval": {"approval": {"item_id": "AP-1"}},
    }.get(winner)
    first.transition("A1", "simulated", winner, won)
    before = (first.get("A1"), first.history("A1"))
    with pytest.raises(IllegalTransition):
        second.transition("A1", "simulated", loser, {"approval": {"decision": "auto_by_policy"}})
    assert (first.get("A1"), first.history("A1")) == before
