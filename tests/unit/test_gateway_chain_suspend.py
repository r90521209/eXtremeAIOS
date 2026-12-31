"""The gateway suspends itself on a broken evidence chain (XAIOS-250, D65): one test per criterion."""

# ruff: noqa: F811  (the fixtures `sub` and `env` are imported and used as arguments)
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from aios.common.errors import ToolError
from aios.evidence import chain
from aios.gateway import downgrade, engine
from aios.tools import gate
from test_gateway_execute import _call, _decide, _install, _ready
from test_gateway_simulate import NOW, SALES
from test_gateway_submit_action import AGENT_RUN, S, env, sub  # noqa: F401 - fixtures


def _chain_file(sub: S, case_id: str) -> Path:
    return sub.data_dir / "evidence" / f"{case_id}.jsonl"


def _flag(sub: S) -> Path:
    return sub.data_dir / "gateway" / "suspended.json"


def _tamper(path: Path) -> None:
    """Change the second line, so the chain is broken in the middle."""
    lines = path.read_bytes().split(b"\n")
    assert len(lines) > 3
    lines[1] = lines[1].replace(b'"summary":"', b'"summary":"x', 1)
    path.write_bytes(b"\n".join(lines))


def _restart(sub: S) -> engine.Gateway:
    return engine.start(erp=sub.erp, tracker=sub.tracker.rules)


def _platform(kind: str) -> list[dict[str, Any]]:
    return chain.read("_platform", kinds=[kind])


def _refused(call: Any) -> None:
    with pytest.raises(ToolError) as caught:
        call()
    assert caught.value.code == "SUSPENDED"


def test_ac1_broken_chain_at_start_suspends_once_with_evidence(sub):
    action_id = _ready(sub)
    path = _chain_file(sub, sub.case_id)
    _tamper(path)
    broken = path.read_bytes()

    gateway = _restart(sub)

    flag = json.loads(_flag(sub).read_text(encoding="utf-8"))
    (found,) = flag["breaks"]
    assert flag["at"] and flag["reason"] == "evidence_chain_broken"
    assert (found["case_id"], found["break_line"], found["reason"]) == (sub.case_id, 2, "hash_mismatch")
    assert found["first_break_at"]
    _refused(lambda: gateway.submit_action(SALES, AGENT_RUN, action_id, "again"))
    _refused(lambda: gateway.execute_action(SALES, AGENT_RUN, action_id))
    _refused(lambda: gateway.cancel_action(SALES, AGENT_RUN, action_id, "no"))
    (record,) = [r for r in _platform("exception") if r["data"]["exception_type"] == "evidence_chain_broken"]
    assert record["actor"] == {"type": "service", "id": "gateway"} and record["data"]["case_id"] == sub.case_id
    (item,) = sub.adapter.search(type="exception")
    assert (item["case_id"], item["exception_type"], item["owner_role"]) == (sub.case_id, "other", "ops_duty")
    assert path.read_bytes() == broken

    records = chain.read("_platform")
    _flag(sub).unlink()  # removed without a repair
    sub.base.clock.advance(timedelta(hours=1))
    gateway = _restart(sub)

    _refused(lambda: gateway.execute_action(SALES, AGENT_RUN, action_id))
    assert chain.read("_platform") == records
    assert [i["id"] for i in sub.adapter.search(type="exception")] == [item["id"]]
    assert path.read_bytes() == broken

    flagged = _flag(sub).read_bytes()
    sub.base.clock.advance(timedelta(hours=1))
    _restart(sub)
    assert _flag(sub).read_bytes() == flagged  # an existing flag keeps its first reason


def test_ac2_missing_chain_after_execution_suspends_even_if_flag_cannot_be_written(sub, monkeypatch):
    case_a = sub.adapter.create("case", {"process_id": "o2c", "title": "case-a"}, "case-a").item["id"]
    lease = {"holder": SALES, "run_id": "run-claim", "expires_at": (NOW + timedelta(minutes=20)).isoformat()}
    step_a = sub.adapter.create(
        "step",
        {"case_id": case_a, "process_id": "o2c", "step_id": "quote", "role": "sales",
         "status": "in_progress", "lease": lease},
        "step-a",
    ).item["id"]
    action_a = sub.simulate(case_id=case_a, step_item_id=step_a)
    _install(sub)
    action_b = _ready(sub)
    _decide(sub)
    sub.tracker.open_gateway_exception = sub.tracker.rules.open_gateway_exception  # type: ignore[attr-defined]
    _chain_file(sub, case_a).unlink()
    write = downgrade._write_json
    recorded_before_flag: list[int] = []

    def failing(path: Path, content: Any) -> None:
        if path.name == "suspended.json":
            recorded_before_flag.append(len(_platform("exception")))
            raise PermissionError("read only")
        write(path, content)

    with monkeypatch.context() as patched:
        patched.setattr(downgrade, "_write_json", failing)
        assert _call(sub, action_b)["state"] == "verified"
        assert not _flag(sub).exists()
        assert recorded_before_flag == [0] and _platform("exception")  # the flag is tried first
        _refused(lambda: sub.submit(action_a))
        with pytest.raises(engine.GatewayStartupError, match="flag is not written"):
            _restart(sub)

    _restart(sub)

    (found,) = json.loads(_flag(sub).read_text(encoding="utf-8"))["breaks"]
    assert (found["case_id"], found["reason"]) == (case_a, "missing")
    assert not _chain_file(sub, case_a).exists()


def test_ac3_only_a_person_resumes_and_only_after_the_chain_is_repaired(sub, capsys, monkeypatch):
    _ready(sub)
    path = _chain_file(sub, sub.case_id)
    intact = path.read_bytes()
    _tamper(path)
    _restart(sub)

    def resume(decider: str) -> tuple[int, str]:
        capsys.readouterr()
        code = gate.main(["resume", "--as", decider, "--reason", "chain restored from backup"])
        return code, capsys.readouterr().err

    code, error = resume("human:ops.duty")
    assert code == 1 and "still broken" in error
    code, error = resume(SALES)
    assert code == 1 and "human id" in error
    path.unlink()  # moved away, then started again by another writer: it verifies, but is no repair
    chain.append(sub.case_id, "exception", {"type": "service", "id": "gateway"}, "a later record")
    assert chain.verify(sub.case_id).ok
    code, error = resume("human:ops.duty")
    assert code == 1 and "records lost" in error
    path.write_bytes(b"")  # an emptied file is no repair either
    code, error = resume("human:ops.duty")
    assert code == 1 and "still broken" in error and "missing" in error
    assert _flag(sub).exists() and _platform("config_change") == []

    path.write_bytes(intact)

    def failing(*args: Any, **kwargs: Any) -> None:
        raise ToolError("TIMEOUT", "locked")

    for broken_call in ("append", "verify"):  # no record: no resume; a chain that cannot be read is broken
        with monkeypatch.context() as patched:
            patched.setattr(chain, broken_call, failing)
            assert resume("human:ops.duty")[0] != 0
        assert _flag(sub).exists()

    removed = _flag(sub).read_text(encoding="utf-8")
    assert resume("human:ops.duty")[0] == 0

    assert not _flag(sub).exists()
    (change,) = _platform("config_change")
    assert change["data"] == {
        "decided_by": "human:ops.duty", "reason": "chain restored from backup", "removed_flag": removed}
    _restart(sub).check_not_suspended("submit_action")


def test_xaios293_a_break_after_a_resume_has_its_own_evidence_and_item(sub):
    _ready(sub)
    path = _chain_file(sub, sub.case_id)
    intact = path.read_bytes()

    def broken_evidence() -> list[dict[str, Any]]:
        return [r for r in _platform("exception") if r["data"]["exception_type"] == "evidence_chain_broken"]

    _tamper(path)
    _restart(sub)
    assert len(broken_evidence()) == 1 and len(sub.adapter.search(type="exception")) == 1
    path.write_bytes(intact)  # repaired, then a person resumes
    reason = "chain restored from backup " + "x" * chain.BLOB_THRESHOLD_BYTES  # long: the record becomes a blob
    assert gate.main(["resume", "--as", "human:ops.duty", "--reason", reason]) == 0
    assert "_blob" in _platform("config_change")[0]["data"] and not _flag(sub).exists()

    _tamper(path)  # the same place breaks for the same reason
    _restart(sub)

    assert _flag(sub).exists()
    first, second = broken_evidence()
    assert first["data"] == second["data"] and first["record_id"] != second["record_id"]
    assert len(sub.adapter.search(type="exception")) == 2
    chain.append(  # a change that is no resume (a restored level) does not start a new period
        "_platform", "config_change", {"type": "human", "id": "human:ops.duty"}, "autonomy level restored",
        data={"decided_by": "human:ops.duty"})
    _restart(sub)  # not resumed again: nothing more is written or opened
    assert len(broken_evidence()) == 2 and len(sub.adapter.search(type="exception")) == 2


# --- a person suspends (XAIOS-294) ---------------------------------------------------------------------
def _suspend(decider: str = "human:ops.duty", reason: str = "wrong prices are going out") -> int:
    return gate.main(["suspend", "--as", decider, "--reason", reason])


def test_xaios294_ac1_a_person_stops_a_running_gateway_and_resumes_it(sub):
    _install(sub)
    action_id = _ready(sub)
    _decide(sub)
    gateway = sub.gateway  # never restarted in this test

    assert _suspend() == 0

    _refused(lambda: gateway.submit_action(SALES, AGENT_RUN, action_id, "again"))
    _refused(lambda: gateway.execute_action(SALES, AGENT_RUN, action_id))
    assert gateway.get_action(action_id)["action"]["state"] == "pending_approval"
    (change,) = _platform("config_change")
    assert change["actor"] == {"type": "human", "id": "human:ops.duty"}
    assert change["data"] == {
        "decided_by": "human:ops.duty", "reason": "wrong prices are going out", "already_suspended": False}
    flag = _flag(sub).read_bytes()
    assert json.loads(flag)["reason"] == "suspended_by_human"

    assert _suspend("human:second.duty", "me too") == 0  # the first reason stays, the second call is recorded
    assert _flag(sub).read_bytes() == flag
    assert _platform("config_change")[1]["data"]["already_suspended"] is True

    assert gate.main(["resume", "--as", "human:ops.duty", "--reason", "prices corrected"]) == 0
    assert _call(sub, action_id)["state"] == "verified"


def test_xaios294_ac2_only_a_person_with_a_reason_suspends(sub, monkeypatch):
    listed = "human:listed.in.roster"
    roster = {**gate.load_for_service().roster, listed: {}}
    monkeypatch.setattr(gate, "load_for_service", lambda: SimpleNamespace(roster=roster))
    before = chain.read("_platform")
    for decider, reason in ((SALES, "stop"), (listed, "stop"), ("ops.duty", "stop"), ("human:", "stop"),
                            ("human:ops.duty", "  ")):
        assert _suspend(decider, reason) == 1
        assert not _flag(sub).exists() and chain.read("_platform") == before


def test_xaios294_ac3_the_stop_stands_when_evidence_and_records_are_unusable(sub, capsys):
    database = sub.data_dir / "gateway" / gate.DB_NAME
    database.unlink(missing_ok=True)
    _chain_file(sub, "_platform").parent.mkdir(parents=True, exist_ok=True)
    _chain_file(sub, "_platform").write_bytes(b"not a chain")

    assert _suspend() == 4

    error = capsys.readouterr().err
    assert "IS suspended" in error and "evidence was not written" in error
    assert json.loads(_flag(sub).read_text(encoding="utf-8"))["decided_by"] == "human:ops.duty"
    assert not database.exists()
