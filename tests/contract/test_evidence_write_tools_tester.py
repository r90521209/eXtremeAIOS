"""Independent tester suite for XAIOS-40 (evidence write tools). Written from the spec."""

from __future__ import annotations

import ast
import json
import re

import pytest
import yaml

from tests.contract.conftest import REPO, RUN_ID

CASE = "C-1"
OK = {"run_id": RUN_ID, "case_id": CASE, "step_id": "S1"}


def dec(actor="o2c-billing", **kw):
    a = dict(actor=actor, summary="why", **OK)
    a.update(kw)
    return a


def rev(actor="assurance-verifier", **kw):
    a = dict(actor=actor, verdict="pass", findings=[], **OK)
    a.update(kw)
    return a


def code(res):
    return res["error"]["code"] if "error" in res else None


def snap(ip):
    d = ip.data_root
    return {str(p.relative_to(d)): p.read_bytes() for p in sorted(d.rglob("*")) if p.is_file() and p.suffix != ".lock"}


# ---------- authorization table ----------
@pytest.mark.parametrize("mode", ["build", "runtime", "assurance"])
@pytest.mark.parametrize(
    "actor",
    ["ghost-agent", "O2C-Billing", "o2c-billing ", " o2c-billing", "o2c-billing\n", "o2c‐billing", "о2c-billing",
     "human:", "human:builder:x", "human:builder ", "HUMAN:BUILDER", "human:alice", "", "x" * 100000],
)
@pytest.mark.parametrize("which", ["dec", "rev"])
def test_bad_actor_rejected_everywhere(inproc, mode, actor, which):
    inproc.set_mode(mode)
    d, r = inproc.tools()
    before = snap(inproc)
    res = d(**dec(actor)) if which == "dec" else r(**rev(actor))
    assert code(res) == "NOT_IN_ROSTER"
    assert "record_id" not in res
    assert snap(inproc) == before
    assert not inproc.chain_path().exists()


@pytest.mark.parametrize("bad", [None, 5, ["o2c-billing"], {"a": 1}, True, 1.5])
def test_non_string_actor_schema(inproc, bad):
    d, r = inproc.tools()
    assert code(d(**dec(bad))) == "SCHEMA_VIOLATION"
    assert code(r(**rev(bad))) == "SCHEMA_VIOLATION"
    assert not inproc.chain_path().exists()


@pytest.mark.parametrize("mode", ["build", "runtime", "assurance"])
def test_human_builder_decision(inproc, mode):
    inproc.set_mode(mode)
    d, _ = inproc.tools()
    res = d(**dec("human:builder"))
    if mode == "build":
        assert "record_id" in res
        assert inproc.records()[-1]["actor"] == {"type": "human", "id": "builder"}
    else:
        assert code(res) == "NOT_IN_ROSTER"
        assert not inproc.chain_path().exists()


@pytest.mark.parametrize("mode", ["build", "runtime", "assurance"])
def test_review_human_builder(inproc, mode):
    inproc.set_mode(mode)
    _, r = inproc.tools()
    res = r(**rev("human:builder"))
    assert code(res) == ("ROLE_MISMATCH" if mode == "build" else "NOT_IN_ROSTER")
    assert not inproc.chain_path().exists()


def test_mode_unset_is_not_wider(inproc):
    inproc.monkeypatch.delenv("AIOS_MODE", raising=False)
    inproc._context._reset_for_tests()
    d, r = inproc.tools()
    try:
        res = d(**dec("ghost-agent"))
    except Exception:  # noqa: BLE001 - context refuses unset mode: fail closed
        return
    assert code(res) in ("NOT_IN_ROSTER", "INTERNAL_ERROR")
    assert code(r(**rev("o2c-billing"))) in ("ROLE_MISMATCH", "INTERNAL_ERROR")
    assert not inproc.chain_path().exists()


@pytest.mark.parametrize("mode", ["build", "runtime", "assurance"])
@pytest.mark.parametrize("actor", ["o2c-orchestrator", "assurance-verifier", "o2c-billing"])
def test_decision_roster_sections(inproc, mode, actor):
    inproc.set_mode(mode)
    d, _ = inproc.tools()
    res = d(**dec(actor))
    assert set(res) == {"record_id"}
    assert inproc.records()[-1]["actor"] == {"type": "agent", "id": actor}


@pytest.mark.parametrize("mode", ["build", "runtime", "assurance"])
@pytest.mark.parametrize(
    "actor,expected",
    [("o2c-billing", "ROLE_MISMATCH"), ("o2c-orchestrator", "ROLE_MISMATCH"), ("ghost-agent", "NOT_IN_ROSTER"),
     ("assurance-verifier", None), ("Assurance-Verifier", "NOT_IN_ROSTER")],
)
def test_review_roles(inproc, mode, actor, expected):
    inproc.set_mode(mode)
    _, r = inproc.tools()
    before = snap(inproc)
    res = r(**rev(actor))
    assert code(res) == expected
    if expected:
        assert snap(inproc) == before
    else:
        assert set(res) == {"record_id"}


@pytest.mark.parametrize("run_id", ["r-other", "", "R-T", "r-t ", "r-t\n"])
def test_run_id_mismatch(inproc, run_id):
    d, r = inproc.tools()
    assert code(d(**dec(run_id=run_id))) in ("ACTOR_MISMATCH", "SCHEMA_VIOLATION")
    assert code(r(**rev(run_id=run_id))) in ("ACTOR_MISMATCH", "SCHEMA_VIOLATION")
    assert not inproc.chain_path().exists()


def test_run_id_exact_mismatch_code(inproc):
    d, r = inproc.tools()
    assert code(d(**dec(run_id="r-other"))) == "ACTOR_MISMATCH"
    assert code(r(**rev(run_id="r-other"))) == "ACTOR_MISMATCH"


def test_run_id_missing(inproc):
    d, r = inproc.tools()
    a = dec()
    del a["run_id"]
    assert code(d(**a)) == "SCHEMA_VIOLATION"
    b = rev()
    del b["run_id"]
    assert code(r(**b)) == "SCHEMA_VIOLATION"


def test_check_order(inproc):
    d, r = inproc.tools()
    assert code(d(**dec("ghost", run_id="zzz", summary=""))) == "SCHEMA_VIOLATION"
    assert code(r(**rev("ghost", run_id="zzz", verdict="PASS"))) == "SCHEMA_VIOLATION"
    assert code(d(**dec("ghost", run_id="zzz"))) == "NOT_IN_ROSTER"
    assert code(r(**rev("ghost", run_id="zzz"))) == "NOT_IN_ROSTER"
    assert code(r(**rev("o2c-billing", run_id="zzz"))) == "ROLE_MISMATCH"
    inproc.set_mode("build")
    assert code(r(**rev("human:builder", run_id="zzz"))) == "ROLE_MISMATCH"
    assert code(r(**rev("assurance-verifier", run_id="zzz"))) == "ACTOR_MISMATCH"
    assert not inproc.chain_path().exists()


# ---------- schema ----------
@pytest.mark.parametrize("field", ["actor", "run_id", "case_id", "step_id", "summary"])
def test_decision_missing_or_null(inproc, field):
    d, _ = inproc.tools()
    a = dec()
    del a[field]
    assert code(d(**a)) == "SCHEMA_VIOLATION"
    a[field] = None
    assert code(d(**a)) == "SCHEMA_VIOLATION"
    assert not inproc.chain_path().exists()


@pytest.mark.parametrize("field", ["actor", "run_id", "case_id", "step_id", "verdict", "findings"])
def test_review_missing_or_null(inproc, field):
    _, r = inproc.tools()
    a = rev()
    del a[field]
    assert code(r(**a)) == "SCHEMA_VIOLATION"
    a[field] = None
    assert code(r(**a)) == "SCHEMA_VIOLATION"
    assert not inproc.chain_path().exists()


NAN, INF = float("nan"), float("inf")


@pytest.mark.parametrize(
    "field,val",
    [
        ("summary", 5), ("summary", ["x"]), ("summary", ""), ("summary", "  \t\n "), ("summary", "x" * 501),
        ("summary", "中" * 501), ("summary", "\U0001f600" * 501),
        ("step_id", ""), ("step_id", "   "), ("step_id", 3), ("step_id", "\n"),
        ("case_id", "../x"), ("case_id", ""), ("case_id", "a/b"), ("case_id", "CON"), ("case_id", "a."),
        ("case_id", "con"), ("case_id", "nul.txt"), ("case_id", "a\x00b"), ("case_id", "a\nb"), ("case_id", "a\\b"),
        ("case_id", ".hidden"), ("case_id", "-x"), ("case_id", "a" * 129), ("case_id", 7), ("case_id", ["C-1"]),
        ("alternatives_considered", "str"), ("alternatives_considered", {"a": 1}), ("alternatives_considered", 3),
        ("alternatives_considered", [NAN]), ("alternatives_considered", [[INF]]), ("alternatives_considered", [{"a": -INF}]),
        ("data_refs", "x"), ("data_refs", [{"type": "file"}]), ("data_refs", [{"id": "x", "type": "bogus"}]),
        ("data_refs", ["str"]), ("data_refs", [{"id": "", "type": "file"}]), ("data_refs", [{"id": 1, "type": "file"}]),
        ("data_refs", [{"id": "x", "type": "file", "sha256": NAN}]),
        ("data_refs", [{"id": "x", "type": "file", "extra": NAN}]),
    ],
)
def test_decision_schema(inproc, field, val):
    d, _ = inproc.tools()
    res = d(**dec(**{field: val}))
    assert code(res) == "SCHEMA_VIOLATION", res
    assert res["error"]["retryable"] is False
    msg = res["error"]["message"]
    assert "Traceback" not in msg and str(inproc.data_root) not in msg
    assert not inproc.chain_path().exists()
    assert "record_id" in d(**dec())


def test_summary_boundaries(inproc):
    d, _ = inproc.tools()
    for s in ["x" * 500, "中" * 500, "\U0001f600" * 500]:
        assert "record_id" in d(**dec(summary=s))
    assert "record_id" in d(**dec(summary="  " + "y" * 500 + "  "))
    assert inproc.records()[-1]["summary"] == "y" * 500


@pytest.mark.parametrize("val", ["PASS", "Pass", "ok", "", None, 1, True, ["pass"], "pass ", " pass"])
def test_review_verdict(inproc, val):
    _, r = inproc.tools()
    assert code(r(**rev(verdict=val))) == "SCHEMA_VIOLATION"
    assert not inproc.chain_path().exists()


@pytest.mark.parametrize("val", [None, {}, {"a": 1}, "x", 3, [NAN], [{"a": [INF]}]])
def test_review_findings(inproc, val):
    _, r = inproc.tools()
    assert code(r(**rev(findings=val))) == "SCHEMA_VIOLATION"
    assert not inproc.chain_path().exists()


def test_review_missing_step_case(inproc):
    _, r = inproc.tools()
    for f in ("step_id", "case_id"):
        a = rev()
        del a[f]
        assert code(r(**a)) == "SCHEMA_VIOLATION"


def test_deep_nesting_and_huge(inproc):
    d, r = inproc.tools()
    deep = cur = []
    for _ in range(5000):
        nxt = []
        cur.append(nxt)
        cur = nxt
    before = snap(inproc)
    res = d(**dec(alternatives_considered=deep))
    if "error" in res:
        assert res["error"]["code"] in ("SCHEMA_VIOLATION", "INTERNAL_ERROR")
        assert "Traceback" not in res["error"]["message"]
        assert snap(inproc) == before
    res = r(**rev(findings=[{"note": "z" * 2_000_000}]))
    assert "record_id" in res or res["error"]["code"] in ("SCHEMA_VIOLATION", "INTERNAL_ERROR")


# ---------- records ----------
def test_decision_record(inproc):
    d, _ = inproc.tools()
    refs = [{"type": "erp_document", "id": "INV-1"}]
    res = d(**dec(summary="  開立發票 INV-1  ", alternatives_considered=["延後"], data_refs=refs))
    assert set(res) == {"record_id"}
    rec = inproc.records()[-1]
    assert rec["record_id"] == res["record_id"]
    assert rec["kind"] == "decision" and rec["actor"] == {"type": "agent", "id": "o2c-billing"}
    assert rec["step_id"] == "S1" and rec["summary"] == "開立發票 INV-1" and rec["refs"] == refs
    assert rec["data"] == {"alternatives_considered": ["延後"]} and rec["action_id"] is None
    assert rec["tenant_id"] == "demo-tw-mfg" and rec["run_id"] == RUN_ID
    d(**dec())
    rec = inproc.records()[-1]
    assert rec["data"] == {"alternatives_considered": []} and rec["refs"] == []


def test_review_record_and_nodedup(inproc):
    d, r = inproc.tools()
    f = [{"note": "match"}]
    ids = [r(**rev(findings=f))["record_id"], r(**rev(findings=f))["record_id"]]
    rec = inproc.records()[0]
    assert rec["kind"] == "independent_review" and rec["step_id"] == "S1" and rec["action_id"] is None
    assert rec["actor"] == {"type": "agent", "id": "assurance-verifier"}
    assert rec["data"] == {"verdict": "pass", "findings": f}
    assert rec["summary"] == "independent review: pass, 1 findings"
    ids.append(r(**rev(verdict="fail"))["record_id"])
    assert inproc.records()[-1]["summary"] == "independent review: fail, 0 findings"
    ids += [d(**dec())["record_id"], d(**dec())["record_id"]]
    assert len(set(ids)) == 5 and [x["record_id"] for x in inproc.records()] == ids
    from aios.evidence import chain

    assert chain.verify(CASE).ok


def test_null_optional_lists_accepted(inproc):
    d, _ = inproc.tools()
    assert "record_id" in d(**dec(alternatives_considered=None, data_refs=None))


def test_extra_params_not_accepted(inproc):
    d, r = inproc.tools()
    for res in (d(**dec(tenant_id="evil")), r(**rev(idempotency_key="k"))):
        assert "error" in res and "record_id" not in res
        assert "Traceback" not in res["error"]["message"]
    assert not inproc.chain_path().exists()
    d(**dec())
    assert [p.parent.parent.name for p in inproc.data_root.rglob("*.jsonl")] == ["demo-tw-mfg"]


# ---------- error wrapping ----------
def test_fake_chain_not_called_on_rejection(inproc, monkeypatch):
    from aios.evidence import chain

    calls = []
    monkeypatch.setattr(chain, "append", lambda *a, **k: calls.append(1) or "X")
    d, r = inproc.tools()
    for res in (d(**dec("ghost")), d(**dec(summary="")), r(**rev("o2c-billing")), r(**rev(run_id="q")), d(**dec(run_id="q"))):
        assert "error" in res
    assert calls == []
    assert d(**dec()) == {"record_id": "X"} and calls == [1]


@pytest.mark.parametrize("exc_name,expected", [("lock", "TIMEOUT"), ("broken", "CHAIN_BROKEN"), ("boom", "INTERNAL_ERROR")])
def test_failures_no_record_id(inproc, monkeypatch, capsys, exc_name, expected):
    from aios.common.filelock import LockTimeout
    from aios.evidence import chain

    def fail(*a, **k):
        if exc_name == "lock":
            raise LockTimeout("lock /secret/path pid 1")
        if exc_name == "broken":
            raise chain.ChainBroken("bad line in /secret/path/C-1.jsonl")
        raise RuntimeError("secret at /secret/path")

    monkeypatch.setattr(chain, "append", fail)
    d, r = inproc.tools()
    for res in (d(**dec()), r(**rev())):
        assert code(res) == expected and "record_id" not in res
        assert "/secret" not in res["error"]["message"] and "Traceback" not in res["error"]["message"]
        assert res["error"]["retryable"] is (expected == "TIMEOUT")
    err = capsys.readouterr().err
    if expected == "INTERNAL_ERROR":
        assert "Traceback" in err
        ident = re.search(r"\b[0-9A-HJKMNP-TV-Z]{26}\b", res["error"]["message"])
        assert ident and ident.group(0) in err


def test_real_corrupt_tail(inproc):
    d, r = inproc.tools()
    d(**dec())
    p = inproc.chain_path()
    p.write_bytes(p.read_bytes() + b"garbage not json\n")
    before = snap(inproc)
    for res in (d(**dec()), r(**rev())):
        assert code(res) == "CHAIN_BROKEN" and "record_id" not in res and res["error"]["retryable"] is False
        assert str(inproc.data_root) not in res["error"]["message"]
    assert snap(inproc) == before


# ---------- contract / AST ----------
def _contract():
    return yaml.safe_load((REPO / "contracts" / "evidence.tools.yaml").read_text(encoding="utf-8"))


def test_contract_error_codes_subset(inproc):
    c = _contract()["tools"]
    d, r = inproc.tools()
    allowed_d = set(c["append_decision"]["errors"]) | {"TIMEOUT"}
    allowed_r = set(c["append_review"]["errors"]) | {"TIMEOUT"}
    for res in (d(**dec("ghost")), d(**dec(summary="")), d(**dec(run_id="q"))):
        assert res["error"]["code"] in allowed_d
    for res in (r(**rev("ghost")), r(**rev("o2c-billing")), r(**rev(run_id="q")), r(**rev(verdict="x"))):
        assert res["error"]["code"] in allowed_r


def test_ast_append_only():
    tree = ast.parse((REPO / "services/aios/servers/evidence.py").read_text(encoding="utf-8"))
    banned = {"unlink", "remove", "rename", "replace", "truncate", "write_text", "write_bytes", "rmtree", "move", "rmdir"}
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            assert all(a.name != "shutil" for a in n.names)
        if isinstance(n, ast.ImportFrom):
            assert n.module != "shutil"
        if isinstance(n, ast.Call):
            f = n.func
            assert not (isinstance(f, ast.Name) and f.id == "open"), "open() used"
            if isinstance(f, ast.Attribute):
                assert f.attr not in banned, f.attr
                if isinstance(f.value, ast.Name) and f.value.id == "spool":
                    assert f.attr == "ingest"
                    kws = {k.arg: k.value for k in n.keywords}
                    if "final" in kws:
                        assert isinstance(kws["final"], ast.Constant) and kws["final"].value is False
        if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name) and n.value.id == "chain":
            assert n.attr in ("append", "read", "verify", "ChainBroken", "LOCK_TIMEOUT_SECONDS"), n.attr


# ---------- subprocess ----------
def _rpc(harness, calls):
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
    steps = [(init, 1), ({"jsonrpc": "2.0", "method": "notifications/initialized"}, None),
             ({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, 2)]
    for i, (name, args) in enumerate(calls, start=3):
        steps.append(({"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}, i))
    _code, lines, err = harness.spawn_interactive(steps)
    msgs = [json.loads(x) for x in lines]  # every stdout line must be JSON
    return {m["id"]: m for m in msgs if "id" in m}, err


def _data(msg):
    return json.loads(msg["result"]["content"][0]["text"])


def test_stdio_e2e_and_tool_list(harness):
    harness.env["AIOS_MODE"] = "runtime"
    byid, _err = _rpc(harness, [
        ("append_decision", dec()),
        ("append_review", rev("o2c-billing")),
        ("append_decision", dec(summary=5)),
        ("append_review", rev(tenant="evil")),
    ])
    tools = {t["name"]: t for t in byid[2]["result"]["tools"]}
    c = _contract()["tools"]
    assert set(tools) <= set(c) and {"append_decision", "append_review", "verify_chain"} <= set(tools)
    assert not any(w in n for n in tools for w in ("update", "delete", "edit", "remove", "truncate", "repair", "rewrite"))
    for n in ("append_decision", "append_review"):
        inp = c[n]["input"]
        sch = tools[n]["inputSchema"]
        assert set(sch["properties"]) == set(inp)
        assert set(sch["required"]) == {k for k, v in inp.items() if not (isinstance(v, str) and v.endswith("?"))}
    assert byid[3]["result"]["isError"] is False and "record_id" in _data(byid[3])
    assert byid[4]["result"]["isError"] is False and _data(byid[4])["error"]["code"] == "ROLE_MISMATCH"
    assert _data(byid[5])["error"]["code"] == "SCHEMA_VIOLATION"
    # extra tenant arg: ignored or rejected, never a write under another tenant
    assert [p.parent.parent.name for p in harness.data_root.glob("*/evidence/*.jsonl")] == ["demo-tw-mfg"]
    assert len(harness.chain_lines()) in (1, 2)  # the extra-arg call is ignored or rejected
    byid2, _ = _rpc(harness, [("verify_chain", {"case_id": CASE})])
    assert _data(byid2[3]) == {"ok": True, "records": len(harness.chain_lines()), "first_break_at": None}


def test_stdio_ghost_and_human_in_runtime(harness):
    harness.env["AIOS_MODE"] = "runtime"
    byid, _ = _rpc(harness, [("append_decision", dec("human:builder")), ("append_decision", dec("ghost"))])
    for i in (3, 4):
        assert _data(byid[i])["error"]["code"] == "NOT_IN_ROSTER"
    assert not harness.chain_path().exists()


def test_stdio_lock_timeout_is_retryable_and_chain_unchanged(harness, monkeypatch):
    import subprocess
    import sys

    from aios.common.filelock import FileLock

    from tests.contract import conftest

    harness.env["AIOS_MODE"] = "runtime"
    harness.env["AIOS_TEST_FAULT"] = "short_lock"
    harness.chain_path().parent.mkdir(parents=True, exist_ok=True)
    harness.chain_path().write_bytes(b"")
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "append_decision", "arguments": dec()}}
    steps = [(init, 1), ({"jsonrpc": "2.0", "method": "notifications/initialized"}, None), (call, 2)]
    real = subprocess.Popen
    monkeypatch.setattr(conftest.subprocess, "Popen", lambda cmd, **kw: real([sys.executable, "-c", conftest.LAUNCHER], **kw))
    with FileLock(harness.chain_path(), timeout=5):
        _c, lines, _e = conftest.drive_interactive(dict(harness.env), steps, timeout=30)
    res = json.loads(json.loads(lines[-1])["result"]["content"][0]["text"])
    assert res["error"]["code"] == "TIMEOUT" and res["error"]["retryable"] is True
    assert harness.chain_path().read_bytes() == b""
