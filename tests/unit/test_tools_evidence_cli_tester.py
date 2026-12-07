"""Independent tester suite for XAIOS-33 (aios.tools.evidence), written from the spec."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from html import escape
from html.parser import HTMLParser
from pathlib import Path

import pytest
from aios.common import clock
from aios.common.ids import canonical_json
from aios.evidence import chain
from aios.evidence.chain import append, verify

REPO = Path(__file__).resolve().parents[2]
ACTOR = {"type": "agent", "id": "a1"}
TENANT = "t-test"
TAGS = {"html", "head", "meta", "title", "style", "body", "h1", "h2", "p", "table",
        "thead", "tbody", "tr", "th", "td", "pre", "span"}  # fmt: skip
ATTRS = {"class", "lang", "charset", "http-equiv", "content"}


def run(tmp_path, *args, env_extra=None, tenant=TENANT):
    env = dict(os.environ)
    env.pop("PYTHONIOENCODING", None)
    env.pop("PYTHONUTF8", None)
    env["PYTHONPATH"] = str(REPO / "services")
    env["AIOS_DATA_DIR"] = str(tmp_path)
    if tenant is not None:
        env["AIOS_TENANT"] = tenant
    else:
        env.pop("AIOS_TENANT", None)
    env.update(env_extra or {})
    return subprocess.run(
        [sys.executable, "-m", "aios.tools.evidence", *args],
        cwd=tmp_path, env=env, capture_output=True, timeout=120, check=False,
    )  # fmt: skip


def snapshot(root: Path):
    snap = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if p.is_dir():
            snap[rel + "/"] = None
        elif not p.name.endswith(".lock"):
            snap[rel] = p.read_bytes()
    return snap


def names(root: Path):
    return sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if not p.name.endswith(".lock")
    )


@pytest.fixture
def five(evidence_env):
    """Chain C-1 with 5 records incl. Chinese text, masked data and steps."""
    ids = []
    with clock.use_clock(clock.FixedClock(datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))):
        for i in range(5):
            ids.append(append(
                "C-1", "decision", ACTOR, f"摘要 {i} 中文",
                data={"說明": "客戶 ✓", "n": i, "api_key": "sekret"},
                step_id="invoice" if i % 2 == 0 else "ship", action_id=f"act{i}" if i else None,
                refs=[{"type": "work_item", "id": f"W{i}"}] if i == 1 else None,
            ))  # fmt: skip
    return evidence_env, ids


def chain_file(env_dir: Path, case="C-1") -> Path:
    return env_dir / "evidence" / f"{case}.jsonl"


def expected_show(case, records):
    lines = [f"case={case} tenant={TENANT} records={len(records)}"]
    for r in records:
        refs = ",".join(f"{x['type']}:{x['id']}" for x in r["refs"]) or "-"
        lines.append(
            f"{r['ts']} {r['kind']} {r['actor']['type']}:{r['actor']['id']} "
            f"step={r['step_id'] or '-'} action={r['action_id'] or '-'} id={r['record_id']}"
        )
        lines.append(f"  summary: {r['summary']}")
        lines.append(f"  refs: {refs}")
        lines.append(f"  data: {canonical_json(r['data'])}")
    return ("\n".join(lines) + "\n").encode("utf-8")


# ---------------- parameters & exit codes ----------------
def test_no_tenant_option_exit2(five, tmp_path):
    r = run(tmp_path, "show", "C-1", "--tenant", "x")
    assert r.returncode == 2 and r.stdout == b"" and b"Traceback" not in r.stderr


@pytest.mark.parametrize("argv", [
    (), ("bogus",), ("show",), ("verify",), ("export", "C-1"), ("show", "C-1", "--limit", "3"),
    ("verify", "C-1", "--json"), ("show", "C-1", "extra"),
])  # fmt: skip
def test_usage_errors_exit2(evidence_env, tmp_path, argv):
    before = names(tmp_path)
    r = run(tmp_path, *argv)
    assert r.returncode == 2 and b"Traceback" not in r.stderr
    assert r.stdout == b"" and len(r.stderr.strip().splitlines()) == 1
    assert names(tmp_path) == before


@pytest.mark.parametrize("case", [
    "../x", "a/b", "a\\b", "", "x" * 129, "中文", ".hidden", "-x", "a b", "a\nb", "C-1/..", "a:b",
])  # fmt: skip
@pytest.mark.parametrize("cmd", ["show", "verify", "export"])
def test_bad_case_ids_exit2_nothing_touched(evidence_env, tmp_path, case, cmd):
    before = names(tmp_path)
    args = [cmd, case] + (
        ["--out", str(tmp_path / "o.html")] if cmd == "export" else []
    )
    r = run(tmp_path, *args)
    assert r.returncode == 2, r.stderr
    assert b"Traceback" not in r.stderr
    assert names(tmp_path) == before
    assert not (tmp_path / "o.html").exists()


@pytest.mark.parametrize("case", ["CON", "NUL", "x" * 128, "_a", "a.b-c", "A"])
def test_valid_odd_case_ids_exit3_when_absent(evidence_env, tmp_path, case):
    r = run(tmp_path, "verify", case)
    assert r.returncode == 3, r.stderr
    assert r.stdout == b""
    assert (
        r.stderr.decode().strip() == f"no evidence for case {case} in tenant {TENANT}"
    )


@pytest.mark.parametrize("cmd", ["show", "verify", "export"])
def test_missing_chain_exit3_creates_nothing(evidence_env, tmp_path, cmd):
    before = names(tmp_path)
    args = [cmd, "C-9"] + (
        ["--out", str(tmp_path / "o.html")] if cmd == "export" else []
    )
    r = run(tmp_path, *args)
    assert r.returncode == 3 and r.stdout == b""
    assert r.stderr == f"no evidence for case C-9 in tenant {TENANT}\n".encode()
    assert names(tmp_path) == before
    assert not (tmp_path / "o.html").exists()


@pytest.mark.parametrize("tenant", [None, "", "BAD_Tenant", "-x", "a/b", "x" * 64])
@pytest.mark.parametrize("cmd", ["show", "verify", "export"])
def test_context_errors_exit4(tmp_path, tenant, cmd):
    args = [cmd, "C-1"] + (
        ["--out", str(tmp_path / "o.html")] if cmd == "export" else []
    )
    r = run(tmp_path, *args, tenant=tenant)
    assert r.returncode == 4, r.stderr
    assert r.stdout == b"" and b"Traceback" not in r.stderr
    assert len(r.stderr.strip().splitlines()) == 1 and r.stderr.strip()
    assert list(tmp_path.iterdir()) == []


def test_bad_aios_mode_exit4(five, tmp_path):
    r = run(tmp_path, "verify", "C-1", env_extra={"AIOS_MODE": "weird"})
    assert r.returncode == 4 and b"Traceback" not in r.stderr


# ---------------- show ----------------
def test_show_byte_exact(five, tmp_path):
    _, ids = five
    recs = chain.read("C-1")
    r = run(tmp_path, "show", "C-1")
    assert r.returncode == 0, r.stderr
    assert r.stdout == expected_show("C-1", recs)
    assert b"\r\n" not in r.stdout
    assert "摘要 3 中文".encode() in r.stdout
    assert r.stdout.splitlines()[1].endswith(f"id={ids[0]}".encode())
    assert r.stdout.count(b"\n") == 1 + 4 * 5
    assert recs[0]["ts"].endswith("Z") and recs[0]["ts"].encode() in r.stdout


def test_show_step_filter(five, tmp_path):
    recs = [x for x in chain.read("C-1") if x["step_id"] == "invoice"]
    r = run(tmp_path, "show", "C-1", "--step", "invoice")
    assert r.returncode == 0
    assert r.stdout == expected_show("C-1", recs)
    assert r.stdout.startswith(b"case=C-1 tenant=t-test records=3\n")


@pytest.mark.parametrize("step", ["inv", "INVOICE", "invoice ", "nope", ""])
def test_show_step_no_match_exact_only(five, tmp_path, step):
    r = run(tmp_path, "show", "C-1", "--step", step)
    assert r.returncode == 0
    assert r.stdout == b"case=C-1 tenant=t-test records=0\n"


def test_show_blob_ref_printed_verbatim(evidence_env, tmp_path):
    append("C-1", "decision", ACTOR, "big", data={"payload": "x" * 20000})
    recs = chain.read("C-1")
    assert "_blob" in recs[0]["data"]
    r = run(tmp_path, "show", "C-1")
    assert r.returncode == 0
    assert r.stdout == expected_show("C-1", recs)
    assert b"xxxxxxxxxx" not in r.stdout


def test_show_empty_refs_dash_and_null_fields(evidence_env, tmp_path):
    append("C-1", "decision", ACTOR, "s")
    lines = run(tmp_path, "show", "C-1").stdout.decode().splitlines()
    assert " step=- action=- id=" in lines[1]
    assert lines[3] == "  refs: -"
    assert lines[4] == "  data: {}"


def test_show_multiple_refs(evidence_env, tmp_path):
    append(
        "C-1",
        "decision",
        ACTOR,
        "s",
        refs=[{"type": "file", "id": "1"}, {"type": "work_item", "id": "2"}],
    )
    assert (
        run(tmp_path, "show", "C-1").stdout.decode().splitlines()[3]
        == "  refs: file:1,work_item:2"
    )


EVIL = "x\x1b[31m\n\r\t\x00\x07\x7f\u0085\u009b\u2028\u2029y"


def _evil_chain():
    append("C-1", "decision", {"type": "agent", "id": "ac\x1b[2Jtor\u2028"}, "sum" + EVIL,
           data={"k\x1b": "v\u0085", "z": EVIL},
           step_id="st\x1b[0m\u0085ep", action_id="ac\rt",
           refs=[{"type": "file", "id": "i\x1bd2028"}])  # fmt: skip


def test_show_terminal_injection_escaped(evidence_env, tmp_path):
    _evil_chain()
    r = run(tmp_path, "show", "C-1")
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert out.count(b"\n") == 5 and b"\r" not in out
    for bad in (
        "\x1b",
        "\x00",
        "\x07",
        "\x7f",
        "\u0085",
        "\u009b",
        "\u2028",
        "\u2029",
        "\t",
    ):
        assert bad.encode() not in out, repr(bad)
    assert b"\\x1b[31m\\n\\r" in out
    assert b"\\x85" in out


def test_show_control_in_step_filter_not_crash(evidence_env, tmp_path):
    append("C-1", "decision", ACTOR, "s")
    r = run(tmp_path, "show", "C-1", "--step", "a\x1b\n")
    assert r.returncode == 0 and r.stdout.count(b"\n") == 1


@pytest.mark.parametrize("env_extra", [
    {"PYTHONIOENCODING": "cp1252"}, {"PYTHONIOENCODING": "ascii"}, {"PYTHONUTF8": "0"},
    {"PYTHONUTF8": "1"}, {"PYTHONIOENCODING": "cp950"}, {"PYTHONIOENCODING": "latin-1:strict"},
])  # fmt: skip
def test_show_encoding_independent(five, tmp_path, env_extra):
    base = run(tmp_path, "show", "C-1")
    r = run(tmp_path, "show", "C-1", env_extra=env_extra)
    assert r.returncode == 0, r.stderr
    assert r.stdout == base.stdout and "中文".encode() in r.stdout
    assert b"\r\n" not in r.stdout
    e = run(tmp_path, "show", "C-9", env_extra=env_extra)
    assert e.returncode == 3 and b"\r\n" not in e.stderr


def test_show_truncated_line3(five, tmp_path):
    env, _ = five
    p = chain_file(env)
    raw = p.read_bytes().split(b"\n")
    raw[2] = raw[2][: len(raw[2]) // 2]
    p.write_bytes(b"\n".join(raw))
    r = run(tmp_path, "show", "C-1")
    assert r.returncode == 1 and r.stdout == b""
    err = r.stderr.decode()
    assert "line 3" in err and "verify" in err and len(err.strip().splitlines()) == 1
    assert "Traceback" not in err


def test_show_unterminated_last_line(five, tmp_path):
    env, _ = five
    p = chain_file(env)
    p.write_bytes(p.read_bytes()[:-1])
    r = run(tmp_path, "show", "C-1")
    assert r.returncode == 1 and "line 5" in r.stderr.decode()


def test_deeply_nested_corrupt_line(five, tmp_path):
    env, _ = five
    p = chain_file(env)
    raw = p.read_bytes().split(b"\n")
    raw[1] = b"[" * 100000
    p.write_bytes(b"\n".join(raw))
    r = run(tmp_path, "show", "C-1")
    assert r.returncode == 1 and b"Traceback" not in r.stderr and b"line 2" in r.stderr
    v = run(tmp_path, "verify", "C-1")
    assert v.returncode == 1 and v.stdout.startswith(b"BROKEN case=C-1 line=2 ")
    t = tmp_path / "r.html"
    e = run(tmp_path, "export", "C-1", "--out", str(t))
    assert e.returncode == 1 and t.exists()


def test_show_non_object_line(five, tmp_path):
    env, _ = five
    p = chain_file(env)
    raw = p.read_bytes().split(b"\n")
    raw[0] = b"[1,2]"
    p.write_bytes(b"\n".join(raw))
    r = run(tmp_path, "show", "C-1")
    assert r.returncode == 1 and b"line 1" in r.stderr


def test_show_empty_chain_file(evidence_env, tmp_path):
    p = chain_file(evidence_env)
    p.parent.mkdir(parents=True)
    p.write_bytes(b"")
    r = run(tmp_path, "show", "C-1")
    assert r.returncode == 0 and r.stdout == b"case=C-1 tenant=t-test records=0\n"


# ---------------- verify ----------------
def test_verify_ok(five, tmp_path):
    _, ids = five
    r = run(tmp_path, "verify", "C-1")
    assert r.returncode == 0 and r.stderr == b""
    assert r.stdout == f"OK case=C-1 records=5 last_record={ids[4]}\n".encode()


def _tamper_line3(env):
    p = chain_file(env)
    lines = p.read_bytes().split(b"\n")
    lines[2] = lines[2].replace("摘要 2".encode(), "摘要 9".encode())
    p.write_bytes(b"\n".join(lines))


def test_verify_tampered_line3(five, tmp_path):
    env, _ = five
    _tamper_line3(env)
    res = verify("C-1")
    r = run(tmp_path, "verify", "C-1")
    assert r.returncode == 1
    assert res.break_line == 3 and res.records == 2 and res.reason == "hash_mismatch"
    assert (
        r.stdout
        == (
            f"BROKEN case=C-1 line=3 record={res.first_break_at} reason={res.reason} valid_before=2\n"
        ).encode()
    )


def test_verify_blob_mismatch_and_missing(evidence_env, tmp_path):
    append("C-1", "decision", ACTOR, "a")
    append("C-1", "decision", ACTOR, "big", data={"p": "y" * 20000})
    blob = next((evidence_env / "evidence" / "blobs").iterdir())
    blob.write_bytes(b"tampered")
    r = run(tmp_path, "verify", "C-1")
    out = r.stdout.decode()
    assert r.returncode == 1 and out.startswith("BROKEN case=C-1 line=2 ")
    assert "reason=blob_mismatch" in out and out.endswith("valid_before=1\n")
    blob.unlink()
    r = run(tmp_path, "verify", "C-1")
    assert r.returncode == 1 and "reason=blob_missing" in r.stdout.decode()


def test_verify_blank_extra_line(five, tmp_path):
    env, _ = five
    p = chain_file(env)
    p.write_bytes(p.read_bytes() + b"\n")
    r = run(tmp_path, "verify", "C-1")
    assert r.returncode == 1 and r.stdout.decode().startswith("BROKEN case=C-1 line=6 ")


def test_other_tenant_sees_nothing(five, tmp_path):
    assert run(tmp_path, "verify", "C-1", tenant="other").returncode == 3


# ---------------- export ----------------
class Audit(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tags, self.attrs, self.style, self._in_style = [], [], "", False

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs += [(tag, k, v) for k, v in attrs]
        self._in_style = tag == "style"

    def handle_endtag(self, tag):
        self._in_style = False

    def handle_data(self, data):
        if self._in_style:
            self.style += data


def audit(path: Path) -> Audit:
    a = Audit()
    a.feed(path.read_bytes().decode("utf-8"))
    a.close()
    assert set(a.tags) <= TAGS, set(a.tags) - TAGS
    assert {k for _, k, _ in a.attrs} <= ATTRS, a.attrs
    assert not any(k.startswith("on") for _, k, _ in a.attrs)
    assert "url(" not in a.style and "@import" not in a.style
    return a


XSS_S = "<script>alert(1)</script>"
XSS_A = '"><img src=x onerror=alert(1)>'


@pytest.fixture
def evil_chain(evidence_env):
    return [append(
        "C-1", "decision", {"type": "agent", "id": XSS_A}, XSS_S,
        data={"</pre><script>": "javascript:alert(1)", "k": '"><svg onload=x>'},
        step_id="<b>st</b>", action_id="<i onclick=1>a</i>",
        refs=[{"type": "file", "id": '"><iframe src=//evil.example>'}],
    )]  # fmt: skip


def test_export_xss_and_structure(evil_chain, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    target = out / "report.html"
    r = run(tmp_path, "export", "C-1", "--out", str(target))
    assert r.returncode == 0, r.stderr
    raw = target.read_bytes()
    assert raw.startswith(b"<!DOCTYPE html>") and b"\r\n" not in raw
    text = raw.decode("utf-8")
    assert '<meta charset="utf-8">' in text
    assert "default-src 'none'; style-src 'unsafe-inline'" in text
    audit(target)
    for field in (XSS_S, XSS_A, "<b>st</b>", "<i onclick=1>a</i>",
                  '"><iframe src=//evil.example>', "</pre><script>", '"><svg onload=x>'):  # fmt: skip
        assert field not in text, field
        assert escape(field, quote=True) in text, field
    assert "http://" not in text and "https://" not in text
    assert evil_chain[0] in text
    assert text.index("case") < text.index("OK") < text.index("<table")
    assert text.count("<tr") == 2


def test_export_columns_and_row_per_record(five, tmp_path):
    t = tmp_path / "r.html"
    assert run(tmp_path, "export", "C-1", "--out", str(t)).returncode == 0
    text = t.read_text("utf-8")
    heads = ["line", "ts", "kind", "actor", "step", "action", "summary", "refs", "data"]
    pos = [text.index(f"<th>{h}</th>") for h in heads]
    assert pos == sorted(pos)
    assert text.count("<tr") == 6 and text.count("<pre>") == 5
    assert "摘要 4 中文" in text and "last_record" in text


def test_export_deterministic_and_overwrite(five, tmp_path):
    a, b = tmp_path / "a.html", tmp_path / "b.html"
    assert run(tmp_path, "export", "C-1", "--out", str(a)).returncode == 0
    assert run(tmp_path, "export", "C-1", "--out", str(b)).returncode == 0
    assert a.read_bytes() == b.read_bytes()
    a.write_bytes(b"OLD")
    assert run(tmp_path, "export", "C-1", "--out", str(a)).returncode == 0
    assert a.read_bytes() == b.read_bytes()
    assert sorted(p.name for p in tmp_path.glob("*.html")) == ["a.html", "b.html"]
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".evidence-")]
    c = tmp_path / "c.html"
    run(
        tmp_path,
        "export",
        "C-1",
        "--out",
        str(c),
        env_extra={"PYTHONIOENCODING": "cp1252"},
    )
    assert c.read_bytes() == a.read_bytes()


def test_export_broken_hash_marks_unverified(five, tmp_path):
    env, _ = five
    _tamper_line3(env)
    t = tmp_path / "r.html"
    r = run(tmp_path, "export", "C-1", "--out", str(t))
    assert r.returncode == 1 and t.exists()
    text = t.read_text("utf-8")
    audit(t)
    assert "BROKEN" in text and "line=3" in text and "reason=hash_mismatch" in text
    assert "valid_before=2" in text
    assert text.count('<tr class="unverified"') == 3
    assert text.count("未通過驗證") == 3


def test_export_unparseable_line_still_writes_report(five, tmp_path):
    env, _ = five
    p = chain_file(env)
    lines = p.read_bytes().split(b"\n")
    lines[2] = lines[2][:30]
    p.write_bytes(b"\n".join(lines))
    t = tmp_path / "r.html"
    r = run(tmp_path, "export", "C-1", "--out", str(t))
    assert r.returncode == 1 and t.exists()
    text = t.read_text("utf-8")
    audit(t)
    assert "無法讀取時間軸" in text and "BROKEN" in text and "<table" not in text
    assert "line 3" in text


def test_export_blob_missing_exit1(evidence_env, tmp_path):
    append("C-1", "decision", ACTOR, "big", data={"p": "y" * 20000})
    next((evidence_env / "evidence" / "blobs").iterdir()).unlink()
    t = tmp_path / "r.html"
    r = run(tmp_path, "export", "C-1", "--out", str(t))
    assert r.returncode == 1 and "blob_missing" in t.read_text("utf-8")


def test_export_out_errors(five, tmp_path):
    d = tmp_path / "adir"
    d.mkdir()
    r = run(tmp_path, "export", "C-1", "--out", str(d))
    assert r.returncode == 4 and b"Traceback" not in r.stderr
    r = run(tmp_path, "export", "C-1", "--out", str(tmp_path / "nope" / "x.html"))
    assert r.returncode == 4 and not (tmp_path / "nope").exists()
    assert not list(tmp_path.rglob(".evidence-*"))


def test_export_out_inside_data_dir_refused(five, tmp_path):
    env, _ = five
    before = snapshot(tmp_path)
    cands = [env / "x.html", env / "evidence" / "x.html", env / "evidence" / "C-1.jsonl",
             env, env / "nonexistent" / "x.html", env / "evidence" / ".." / "y.html"]  # fmt: skip
    if os.name == "nt":
        cands.append(str(env).upper() + "\\z.html")
    for c in cands:
        r = run(tmp_path, "export", "C-1", "--out", str(c))
        assert r.returncode == 2, (c, r.stderr)
        assert b"Traceback" not in r.stderr
    assert snapshot(tmp_path) == before


def test_export_out_relative_inside_data_dir_refused(five, tmp_path):
    env, _ = five
    r = run(tmp_path, "export", "C-1", "--out", f"{TENANT}/rel.html")
    assert r.returncode == 2 and not (env / "rel.html").exists()


def test_export_out_symlink_dir_into_data_dir_refused(five, tmp_path):
    env, _ = five
    link = tmp_path / "lnk"
    try:
        os.symlink(env, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    before = snapshot(env)
    r = run(tmp_path, "export", "C-1", "--out", str(link / "x.html"))
    assert r.returncode == 2
    assert snapshot(env) == before


def test_export_out_symlink_file_into_data_dir_refused(five, tmp_path):
    env, _ = five
    link = tmp_path / "flink.html"
    try:
        os.symlink(chain_file(env), link)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    before = chain_file(env).read_bytes()
    r = run(tmp_path, "export", "C-1", "--out", str(link))
    assert r.returncode == 2
    assert chain_file(env).read_bytes() == before


def test_export_sibling_dir_with_same_prefix_allowed(five, tmp_path):
    sib = tmp_path / f"{TENANT}-other"
    sib.mkdir()
    r = run(tmp_path, "export", "C-1", "--out", str(sib / "r.html"))
    assert r.returncode == 0, r.stderr


def test_export_fsync_failure_keeps_target(five, tmp_path, monkeypatch, capsys):
    from aios.tools import evidence as tool

    t = tmp_path / "o.html"
    t.write_bytes(b"ORIGINAL")

    def boom(fd):
        raise OSError("disk full")

    monkeypatch.setattr(os, "fsync", boom)
    assert tool.main(["export", "C-1", "--out", str(t)]) == 4
    assert t.read_bytes() == b"ORIGINAL"
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith(".")] == []
    assert "Traceback" not in capsys.readouterr().err


def test_export_replace_failure_keeps_target(five, tmp_path, monkeypatch):
    from aios.tools import evidence as tool

    t = tmp_path / "o.html"
    t.write_bytes(b"ORIGINAL")

    def boom(*a, **k):
        raise PermissionError("nope")

    monkeypatch.setattr(os, "replace", boom)
    assert tool.main(["export", "C-1", "--out", str(t)]) == 4
    assert t.read_bytes() == b"ORIGINAL"
    assert [
        p.name for p in tmp_path.iterdir() if p.is_file() and p.name != "o.html"
    ] == []


def test_export_midwrite_failure_no_new_target(five, tmp_path, monkeypatch):
    from aios.tools import evidence as tool

    def boom(fd):
        raise OSError("x")

    monkeypatch.setattr(os, "fsync", boom)
    t = tmp_path / "new.html"
    assert tool.main(["export", "C-1", "--out", str(t)]) == 4
    assert not t.exists()
    assert [p.name for p in tmp_path.iterdir() if p.is_file()] == []


def test_lock_timeout_exit4(five, monkeypatch, capsys):
    from aios.common.filelock import LockTimeout
    from aios.tools import evidence as tool

    def boom(*a, **k):
        raise LockTimeout("busy")

    monkeypatch.setattr(tool, "verify", boom)
    assert tool.main(["verify", "C-1"]) == 4
    assert "busy" in capsys.readouterr().err


def test_never_calls_append(five, tmp_path, monkeypatch):
    from aios.tools import evidence as tool

    def boom(*a, **k):
        raise AssertionError("append called")

    monkeypatch.setattr(chain, "append", boom)
    for argv in (
        ["show", "C-1"],
        ["verify", "C-1"],
        ["export", "C-1", "--out", str(tmp_path / "x.html")],
    ):
        assert tool.main(argv) == 0


# ---------------- read-only ----------------
def test_readonly_snapshot_all_commands(evil_chain, tmp_path):
    env = tmp_path / TENANT
    append("C-2", "decision", ACTOR, "big", data={"p": "z" * 20000})
    (env / "spool").mkdir(exist_ok=True)
    (env / "spool" / "pending.jsonl").write_bytes(b"{}\n")
    chain_file(env, "C-3").write_bytes(b"garbage\n")
    out = tmp_path / "outside"
    out.mkdir()
    before = snapshot(tmp_path)
    for args in (["show", "C-1"], ["show", "C-1", "--step", "<b>st</b>"], ["show", "C-2"],
                 ["verify", "C-1"], ["verify", "C-2"], ["verify", "C-3"], ["show", "C-3"],
                 ["verify", "C-9"], ["show", "C-9"],
                 ["export", "C-3", "--out", str(out / "e.html")],
                 ["export", "C-9", "--out", str(out / "n.html")],
                 ["export", "C-1", "--out", str(env / "no.html")]):  # fmt: skip
        run(tmp_path, *args)
    after = snapshot(tmp_path)
    assert (out / "e.html").exists() and not (out / "n.html").exists()
    keep = lambda s: {k: v for k, v in s.items() if not k.startswith("outside/")}
    assert keep(after) == keep(before)


def test_export_forged_fields_escaped(evidence_env, tmp_path):
    """Records forged with a valid hash but hostile ref/actor/kind values are still escaped."""
    import json

    append("C-1", "decision", ACTOR, "s")
    p = chain_file(evidence_env)
    rec = json.loads(p.read_text("utf-8"))
    rec["refs"] = [{"type": "<script>x</script>", "id": "<b>1</b>"}]
    rec["actor"] = {"type": "<i>t</i>", "id": "a"}
    rec["kind"] = "<k onclick=1>"
    rec.pop("hash")
    rec["hash"] = chain._hash_of(rec)
    p.write_bytes(canonical_json(rec).encode("utf-8") + b"\n")
    t = tmp_path / "r.html"
    r = run(tmp_path, "export", "C-1", "--out", str(t))
    assert r.returncode == 1
    text = t.read_text("utf-8")
    audit(t)
    for raw in ("<script>x</script>", "<b>1</b>", "<i>t</i>", "<k onclick=1>"):
        assert raw not in text and escape(raw, quote=True) in text
    assert run(tmp_path, "show", "C-1").returncode == 0
