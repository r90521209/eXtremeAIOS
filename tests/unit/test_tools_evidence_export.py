"""aios.tools.evidence export: safe, deterministic, atomic HTML report (XAIOS-33)."""

from __future__ import annotations

import html
import os
import subprocess
import sys
from html.parser import HTMLParser
from pathlib import Path

import pytest
from aios.evidence.chain import append

REPO = Path(__file__).resolve().parents[2]
ALLOWED_TAGS = {
    "html", "head", "meta", "title", "style", "body", "h1", "h2", "p",
    "table", "thead", "tbody", "tr", "th", "td", "pre", "span",
}  # fmt: skip
ALLOWED_ATTRS = {"class", "lang", "charset", "http-equiv", "content"}
EVIL_SUMMARY = "<script>alert(1)</script>"
EVIL_ACTOR = '"><img src=x onerror=alert(1)>'
EVIL_DATA = "</pre><script>"


def run_cli(tmp_path, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    env.update(
        PYTHONPATH=str(REPO / "services"), AIOS_TENANT="t-test", AIOS_DATA_DIR=str(tmp_path)
    )
    return subprocess.run(
        [sys.executable, "-m", "aios.tools.evidence", *args],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        check=False,
    )


class Collector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags, self.attrs, self.rows, self.metas = [], [], [], []
        self.style = ""
        self._in_style = False

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs.extend(attrs)
        if tag == "tr":
            self.rows.append(dict(attrs).get("class"))
        if tag == "meta":
            self.metas.append(dict(attrs))
        self._in_style = tag == "style"

    def handle_endtag(self, tag):
        self._in_style = False

    def handle_data(self, data):
        if self._in_style:
            self.style += data


@pytest.fixture
def chain_dir(evidence_env):
    append("C-1", "decision", {"type": "agent", "id": EVIL_ACTOR}, EVIL_SUMMARY,
           data={"a": EVIL_DATA, "u": "javascript:alert(1)", "文": "字"},
           step_id="s1", refs=[{"type": "work_item", "id": "W-1"}])  # fmt: skip
    append("C-1", "tool_call", {"type": "agent", "id": "a2"}, "第二筆")
    append("C-1", "decision", {"type": "agent", "id": "a2"}, "第三筆")
    return evidence_env / "evidence"


@pytest.fixture
def out(tmp_path):
    (tmp_path / "out").mkdir()
    return tmp_path / "out" / "report.html"


def test_report_is_safe_and_structured(chain_dir, tmp_path, out):
    proc = run_cli(tmp_path, "export", "C-1", "--out", str(out))
    assert proc.returncode == 0, proc.stderr
    raw = out.read_bytes()
    assert b"\r\n" not in raw
    text = raw.decode("utf-8")
    assert text.startswith("<!DOCTYPE html>")
    parser = Collector()
    parser.feed(text)
    assert set(parser.tags) <= ALLOWED_TAGS
    assert not {"script", "img", "link", "iframe", "object"} & set(parser.tags)
    assert {name for name, _ in parser.attrs} <= ALLOWED_ATTRS
    assert {"charset": "utf-8"} in parser.metas
    assert {
        "http-equiv": "Content-Security-Policy",
        "content": "default-src 'none'; style-src 'unsafe-inline'",
    } in parser.metas
    assert "url(" not in parser.style and "@import" not in parser.style
    for evil in (EVIL_SUMMARY, EVIL_ACTOR, EVIL_DATA, "javascript:"):
        assert html.escape(evil, quote=True) in text
    assert "<script" not in text and "<img" not in text
    order = [text.index(m) for m in ("case: C-1", "tenant: t-test", "records: 3", "last_record:",
                                     "result: OK", "<table>")]  # fmt: skip
    assert order == sorted(order)
    assert text.count("<tr>") == 4  # header row plus three records
    assert "第二筆" in text and "未通過驗證" not in text


def test_export_is_deterministic(chain_dir, tmp_path, out):
    assert run_cli(tmp_path, "export", "C-1", "--out", str(out)).returncode == 0
    first = out.read_bytes()
    second_path = out.with_name("again.html")
    assert run_cli(tmp_path, "export", "C-1", "--out", str(second_path)).returncode == 0
    assert second_path.read_bytes() == first
    assert run_cli(tmp_path, "export", "C-1", "--out", str(out)).returncode == 0
    assert out.read_bytes() == first


def test_export_broken_chain_marks_unverified(chain_dir, tmp_path, out):
    path = chain_dir / "C-1.jsonl"
    lines = path.read_bytes().split(b"\n")
    lines[2] = lines[2].replace("第三筆".encode(), "第四筆".encode())
    path.write_bytes(b"\n".join(lines))
    proc = run_cli(tmp_path, "export", "C-1", "--out", str(out))
    assert proc.returncode == 1
    text = out.read_text(encoding="utf-8")
    assert "BROKEN" in text and "line=3" in text and "reason=hash_mismatch" in text
    assert "valid_before=2" in text
    assert text.count('class="unverified"') >= 1
    assert text.count("未通過驗證") == 1
    rows = text.split("<tr")[2:]
    assert [("未通過驗證" in r) for r in rows] == [False, False, True]


def test_export_unparsable_chain_still_writes_report(chain_dir, tmp_path, out):
    path = chain_dir / "C-1.jsonl"
    lines = path.read_bytes().split(b"\n")
    lines[2] = lines[2][:25]
    path.write_bytes(b"\n".join(lines))
    proc = run_cli(tmp_path, "export", "C-1", "--out", str(out))
    assert proc.returncode == 1
    text = out.read_text(encoding="utf-8")
    assert "無法讀取時間軸" in text
    assert "<table>" not in text
    assert "BROKEN" in text


def test_export_missing_chain_exit_3_writes_nothing(evidence_env, tmp_path, out):
    proc = run_cli(tmp_path, "export", "C-9", "--out", str(out))
    assert proc.returncode == 3
    assert not out.exists()


def test_export_out_inside_data_dir_exit_2(chain_dir, tmp_path, evidence_env):
    before = sorted(p.name for p in evidence_env.rglob("*"))
    for target in (evidence_env / "r.html", evidence_env / "evidence" / "r.html", evidence_env):
        proc = run_cli(tmp_path, "export", "C-1", "--out", str(target))
        assert proc.returncode == 2
        assert proc.stderr.count(b"\n") == 1
    assert sorted(p.name for p in evidence_env.rglob("*")) == before


def test_export_out_is_directory_or_parent_missing_exit_4(chain_dir, tmp_path, out):
    assert run_cli(tmp_path, "export", "C-1", "--out", str(out.parent)).returncode == 4
    missing = tmp_path / "nope" / "r.html"
    assert run_cli(tmp_path, "export", "C-1", "--out", str(missing)).returncode == 4
    assert not missing.parent.exists()
    assert list(out.parent.iterdir()) == []


def test_export_replaces_existing_file(chain_dir, tmp_path, out):
    out.write_bytes(b"old")
    assert run_cli(tmp_path, "export", "C-1", "--out", str(out)).returncode == 0
    assert out.read_bytes().startswith(b"<!DOCTYPE html>")
    assert [p.name for p in out.parent.iterdir()] == ["report.html"]


def test_export_write_failure_keeps_target_and_leaves_no_temp(
    chain_dir, tmp_path, out, monkeypatch, capsys
):
    from aios.tools import evidence as tool

    out.write_bytes(b"precious")

    def failing_fsync(_fd):
        raise OSError("disk full")

    monkeypatch.setattr(tool.os, "fsync", failing_fsync)
    code = tool.main(["export", "C-1", "--out", str(out)])
    assert code == 4
    assert out.read_bytes() == b"precious"
    assert [p.name for p in out.parent.iterdir()] == ["report.html"]
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "Traceback" not in err
