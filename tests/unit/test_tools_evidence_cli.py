"""aios.tools.evidence show / verify / argument handling (XAIOS-33)."""

from __future__ import annotations

import itertools
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from aios.common import clock
from aios.evidence import chain
from aios.evidence.chain import append

REPO = Path(__file__).resolve().parents[2]
ACTOR = {"type": "agent", "id": "a1"}
CASE_RE_BAD = ["../x", "a/b", "-x", "", "x" * 129]


def run_cli(tmp_path, *args, env_extra=None, tenant="t-test"):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    env["PYTHONPATH"] = str(REPO / "services")
    env.pop("PYTHONIOENCODING", None)
    if tenant is not None:
        env["AIOS_TENANT"] = tenant
    env["AIOS_DATA_DIR"] = str(tmp_path)
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, "-m", "aios.tools.evidence", *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        check=False,
    )


@pytest.fixture
def build(evidence_env, monkeypatch):
    """Return build(case_id, specs) creating a chain with fixed ids and times."""
    counter = itertools.count(1)
    monkeypatch.setattr(chain, "new_ulid", lambda: f"01ID{next(counter):022d}")

    def make(case_id="C-1", count=5, summaries=None):
        with clock.use_clock(clock.FixedClock(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))):
            for i in range(count):
                append(
                    case_id,
                    "decision" if i % 2 == 0 else "tool_call",
                    ACTOR,
                    (summaries or {}).get(i, f"步驟 {i}"),
                    data={"n": i, "文": "字"},
                    step_id="invoice" if i < 2 else "pay",
                    action_id="act" if i == 1 else None,
                    refs=[{"type": "work_item", "id": "W-1"}] if i == 0 else None,
                )
        return evidence_env / "evidence" / f"{case_id}.jsonl"

    return make


def ids(path):
    import json

    return [json.loads(line)["record_id"] for line in path.read_bytes().split(b"\n") if line]


def test_show_exact_bytes(build, tmp_path):
    path = build(count=2)
    a, b = ids(path)
    proc = run_cli(tmp_path, "show", "C-1")
    expected = (
        "case=C-1 tenant=t-test records=2\n"
        f"2026-01-02T03:04:05.000000Z decision agent:a1 step=invoice action=- id={a}\n"
        "  summary: 步驟 0\n"
        "  refs: work_item:W-1\n"
        '  data: {"n":0,"文":"字"}\n'
        f"2026-01-02T03:04:05.000000Z tool_call agent:a1 step=invoice action=act id={b}\n"
        "  summary: 步驟 1\n"
        "  refs: -\n"
        '  data: {"n":1,"文":"字"}\n'
    ).encode()
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == expected
    assert proc.stderr == b""


def test_show_step_filter(build, tmp_path):
    build()
    proc = run_cli(tmp_path, "show", "C-1", "--step", "pay")
    assert proc.returncode == 0
    assert proc.stdout.startswith(b"case=C-1 tenant=t-test records=3\n")
    none = run_cli(tmp_path, "show", "C-1", "--step", "pa")
    assert none.returncode == 0
    assert none.stdout == b"case=C-1 tenant=t-test records=0\n"


def test_show_escapes_controls_and_encoding_is_utf8(build, tmp_path):
    build(count=2, summaries={0: "a\x1b[31m\nb\rc\x7f"})
    plain = run_cli(tmp_path, "show", "C-1")
    cp = run_cli(tmp_path, "show", "C-1", env_extra={"PYTHONIOENCODING": "cp1252"})
    assert plain.returncode == 0
    assert plain.stdout == cp.stdout
    assert b"\r" not in plain.stdout
    text = plain.stdout.decode("utf-8")
    assert "步驟 1" in text
    assert "a\\x1b[31m\\nb\\rc\\x7f" in text
    assert len(text.split("\n")) == 1 + 2 * 4 + 1  # header, 4 lines per record, trailing empty


def test_show_escapes_c1_in_data(build, tmp_path, evidence_env):
    append("C-2", "decision", ACTOR, "s", data={"k": "x\u0085y"})
    proc = run_cli(tmp_path, "show", "C-2")
    assert b"\xc2\x85" not in proc.stdout
    assert b"x\\x85y" in proc.stdout
    assert len(proc.stdout.split(b"\n")) == 6


def test_show_unparsable_chain(build, tmp_path):
    path = build()
    lines = path.read_bytes().split(b"\n")
    lines[2] = lines[2][:20]
    path.write_bytes(b"\n".join(lines))
    proc = run_cli(tmp_path, "show", "C-1")
    assert proc.returncode == 1
    assert proc.stdout == b""
    err = proc.stderr.decode()
    assert "line 3" in err and "verify" in err
    assert "Traceback" not in err and err.count("\n") == 1


def test_verify_ok(build, tmp_path):
    path = build()
    last = ids(path)[-1]
    proc = run_cli(tmp_path, "verify", "C-1")
    assert proc.returncode == 0
    assert proc.stdout == f"OK case=C-1 records=5 last_record={last}\n".encode()


def test_verify_modified_line(build, tmp_path):
    path = build()
    all_ids = ids(path)
    lines = path.read_bytes().split(b"\n")
    lines[2] = lines[2].replace("步驟 2".encode(), "步驟 9".encode())
    path.write_bytes(b"\n".join(lines))
    proc = run_cli(tmp_path, "verify", "C-1")
    assert proc.returncode == 1
    assert proc.stdout == (
        f"BROKEN case=C-1 line=3 record={all_ids[2]} reason=hash_mismatch valid_before=2\n"
    ).encode()


def test_verify_blob_missing(evidence_env, tmp_path):
    append("C-1", "decision", ACTOR, "big", data={"x": "y" * 10000})
    blobs = evidence_env / "evidence" / "blobs"
    for blob in blobs.iterdir():
        blob.unlink()
    proc = run_cli(tmp_path, "verify", "C-1")
    assert proc.returncode == 1
    assert proc.stdout.startswith(b"BROKEN case=C-1 line=1 record=")
    assert b"reason=blob_missing valid_before=0" in proc.stdout


@pytest.mark.parametrize("command", ["show", "verify"])
def test_missing_chain_exit_3_and_no_files(evidence_env, tmp_path, command):
    proc = run_cli(tmp_path, command, "C-9")
    assert proc.returncode == 3
    assert proc.stdout == b""
    assert proc.stderr == b"no evidence for case C-9 in tenant t-test\n"
    assert not (evidence_env).exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == []


@pytest.mark.parametrize("tenant", [None, "Bad_Tenant"])
@pytest.mark.parametrize("command", ["show", "verify", "export"])
def test_tenant_only_from_context(tmp_path, tenant, command):
    extra = ["--out", str(tmp_path / "o.html")] if command == "export" else []
    proc = run_cli(tmp_path, command, "C-1", *extra, tenant=tenant)
    assert proc.returncode == 4
    assert proc.stdout == b""
    assert b"AIOS_TENANT" in proc.stderr
    assert b"Traceback" not in proc.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["show", "C-1", "--tenant", "t-other"],
        ["verify", "C-1", "--tenant", "t-other"],
        ["export", "C-1"],
        ["export", "C-1", "--out", "x.html", "--tenant", "t"],
        ["show"],
        ["bogus", "C-1"],
        [],
        ["show", "C-1", "--limit", "3"],
        *[["verify", bad] for bad in CASE_RE_BAD],
    ],
)
def test_usage_errors_exit_2_without_touching_disk(tmp_path, args):
    proc = run_cli(tmp_path, *args)
    assert proc.returncode == 2
    assert proc.stdout == b""
    assert proc.stderr.count(b"\n") == 1
    assert b"Traceback" not in proc.stderr
    assert list(tmp_path.iterdir()) == []


def test_usage_error_wins_over_bad_tenant(tmp_path):
    assert run_cli(tmp_path, "show", "../x", tenant=None).returncode == 2


def test_lock_timeout_exit_4(build, tmp_path, monkeypatch, capsys):
    from aios.common.filelock import LockTimeout
    from aios.tools import evidence as tool

    build()

    def boom(*_a, **_k):
        raise LockTimeout("lock busy")

    monkeypatch.setattr(tool, "verify", boom)
    assert tool.main(["verify", "C-1"]) == 4
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "Traceback" not in err


def snapshot(root: Path):
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and not p.name.endswith(".lock")
    }


def test_read_only_guarantee(build, evidence_env, tmp_path):
    path = build()
    append("C-2", "decision", ACTOR, "big", data={"x": "y" * 10000})
    lines = path.read_bytes().split(b"\n")
    broken = evidence_env / "evidence" / "C-3.jsonl"
    broken.write_bytes(b"\n".join([lines[0], lines[1][:30]]))
    before = snapshot(evidence_env)
    names_before = {p.relative_to(evidence_env).as_posix() for p in evidence_env.rglob("*")}
    out = tmp_path / "report.html"
    for args in (
        ["show", "C-1"],
        ["show", "C-1", "--step", "pay"],
        ["verify", "C-1"],
        ["verify", "C-3"],
        ["show", "C-3"],
        ["export", "C-2", "--out", str(out)],
        ["export", "C-3", "--out", str(out)],
        ["show", "C-9"],
        ["verify", "C-9"],
    ):
        run_cli(tmp_path, *args)
    assert snapshot(evidence_env) == before
    after = {p.relative_to(evidence_env).as_posix() for p in evidence_env.rglob("*")}
    assert {n for n in after - names_before if not n.endswith(".lock")} == set()
    assert not (evidence_env / "spool").exists()
