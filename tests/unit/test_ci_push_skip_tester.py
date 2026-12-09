"""Adversarial tester tests for XAIOS-103 (rule N1, D40): every doubt must end in heavy=true.

No network: `fetch` is injected, and the workflow step is executed with a fake `gh` on PATH.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ci_push_skip.py"
WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"

_spec = importlib.util.spec_from_file_location("ci_push_skip_tester", SCRIPT)
mod = importlib.util.module_from_spec(_spec)
sys.modules["ci_push_skip_tester"] = mod
_spec.loader.exec_module(mod)

R = "o/r"
S, H, BEFORE, TREE = "a" * 40, "b" * 40, "c" * 40, "d" * 40
PR_KEY = f"repos/{R}/commits/{S}/pulls?per_page=100"
CHK_KEY = f"repos/{R}/commits/{H}/check-runs?per_page=100"
CMP_KEY = f"repos/{R}/compare/{BEFORE}...{H}"
TREE_S = f"repos/{R}/git/commits/{S}"
TREE_H = f"repos/{R}/git/commits/{H}"


def run(name, conclusion="success", status="completed", app="github-actions"):
    r = {"name": name, "status": status, "conclusion": conclusion}
    if app is not None:
        r["app"] = {"slug": app}
    return r


def checks(*runs, total=None):
    return {"total_count": len(runs) if total is None else total, "check_runs": list(runs)}


def pr(**kw):
    p = {"number": 7, "merged_at": "2026-12-09T00:00:00Z", "merge_commit_sha": S,
         "base": {"ref": "main"}, "head": {"sha": H}}
    p.update(kw)
    return p


def good(**edits):
    d = {PR_KEY: [pr()], TREE_S: {"tree": {"sha": TREE}}, TREE_H: {"tree": {"sha": TREE}},
         CMP_KEY: {"status": "ahead"}, CHK_KEY: checks(run("quality"), run("quality-windows"))}
    d.update(edits)
    return d


def decide(data, sha=S, before=BEFORE):
    def fetch(path):
        v = data[path]
        if isinstance(v, BaseException):
            raise v
        return v

    return mod.decide(R, sha, before, fetch)


def test_baseline_skips_and_identical_compare_skips():
    assert decide(good())[0] is False
    assert decide(good(**{CMP_KEY: {"status": "identical"}}))[0] is False


ADVERSARIAL = {
    "unknown compare status": good(**{CMP_KEY: {"status": "weird"}}),
    "compare status missing": good(**{CMP_KEY: {"files": []}}),
    "compare returns a list": good(**{CMP_KEY: ["ahead"]}),
    "PR lookup returns dict": good(**{PR_KEY: {"0": pr()}}),
    "PR entry not a dict": good(**{PR_KEY: ["x"]}),
    "PR merge_commit_sha missing": good(**{PR_KEY: [{k: v for k, v in pr().items() if k != "merge_commit_sha"}]}),
    "PR head null": good(**{PR_KEY: [pr(head=None)]}),
    "PR head sha malformed": good(**{PR_KEY: [pr(head={"sha": "bbb"})]}),
    "PR head sha uppercase": good(**{PR_KEY: [pr(head={"sha": "B" * 40})]}),
    "PR base null": good(**{PR_KEY: [pr(base=None)]}),
    "PR base is another branch": good(**{PR_KEY: [pr(base={"ref": "main2"})]}),
    "two PRs identical copies": good(**{PR_KEY: [pr(), pr()]}),
    "one merged one open PR": good(**{PR_KEY: [pr(), pr(number=9, merged_at=None, merge_commit_sha=None)]}),
    "tree sha empty on both": good(**{TREE_S: {"tree": {"sha": ""}}, TREE_H: {"tree": {"sha": ""}}}),
    "tree sha missing on both": good(**{TREE_S: {}, TREE_H: {}}),
    "tree of S null": good(**{TREE_S: {"tree": None}}),
    "tree answer is a list": good(**{TREE_S: [TREE]}),
    "check_runs missing": good(**{CHK_KEY: {"total_count": 2}}),
    "check_runs null": good(**{CHK_KEY: {"total_count": 0, "check_runs": None}}),
    "total_count missing": good(**{CHK_KEY: {"check_runs": [run("quality"), run("quality-windows")]}}),
    "total_count larger than list": good(**{CHK_KEY: checks(run("quality"), run("quality-windows"), total=3)}),
    "total_count smaller than list": good(**{CHK_KEY: checks(run("quality"), run("quality-windows"), total=1)}),
    "100 of 101 returned (page truncation)": good(
        **{CHK_KEY: checks(*([run("quality"), run("quality-windows")] + [run("x")] * 98), total=101)}
    ),
    "quality success without app": good(**{CHK_KEY: checks(run("quality", app=None), run("quality-windows"))}),
    "windows success from foreign app": good(**{CHK_KEY: checks(run("quality"), run("quality-windows", app="evil"))}),
    "windows neutral": good(**{CHK_KEY: checks(run("quality"), run("quality-windows", "neutral"))}),
    "quality conclusion Success (case)": good(**{CHK_KEY: checks(run("quality", "Success"), run("quality-windows"))}),
    "quality queued but conclusion success": good(
        **{CHK_KEY: checks(run("quality", "success", "queued"), run("quality-windows"))}
    ),
    "windows timed_out": good(**{CHK_KEY: checks(run("quality"), run("quality-windows", "timed_out"))}),
    "windows action_required": good(**{CHK_KEY: checks(run("quality"), run("quality-windows", "action_required"))}),
    "windows stale rerun cancelled": good(
        **{CHK_KEY: checks(run("quality"), run("quality-windows"), run("quality-windows", "cancelled"))}
    ),
    "quality rerun still running": good(
        **{CHK_KEY: checks(run("quality"), run("quality", None, "in_progress"), run("quality-windows"))}
    ),
    "only look-alike names": good(**{CHK_KEY: checks(run("quality (3.11)"), run("Quality-Windows"), run("windows"))}),
    "only the changes job ran": good(**{CHK_KEY: checks(run("changes"))}),
    "empty check list": good(**{CHK_KEY: checks()}),
}


@pytest.mark.parametrize("name", list(ADVERSARIAL))
def test_adversarial_data_is_heavy(name):
    heavy, log = decide(ADVERSARIAL[name])
    assert heavy is True, log


@pytest.mark.parametrize("key", [PR_KEY, TREE_S, TREE_H, CMP_KEY, CHK_KEY])
@pytest.mark.parametrize("exc", [
    subprocess.TimeoutExpired("gh", 60), subprocess.CalledProcessError(1, "gh"), FileNotFoundError("gh"),
    ValueError("bad json"), KeyError("k"), RecursionError("deep"), MemoryError(),
])
def test_every_exception_type_on_every_fetch_is_heavy(key, exc):
    assert decide(good(**{key: exc}))[0] is True


@pytest.mark.parametrize("val", [0, "", False, None, "false", [], {}])
def test_falsy_or_wrong_type_everywhere(val):
    for key in (PR_KEY, TREE_S, TREE_H, CMP_KEY, CHK_KEY):
        assert decide(good(**{key: val}))[0] is True


@pytest.mark.parametrize(
    "sha,before",
    [(None, BEFORE), (S, None), (S.upper(), BEFORE), (S, BEFORE.upper()), (S + "0", BEFORE), (S, "0" * 40), (123, BEFORE)],
)
def test_bad_shas_are_heavy(sha, before):
    assert decide(good(), sha=sha, before=before)[0] is True


def test_main_fail_closed_on_base_exception_and_prints_one_line(monkeypatch, capsys):
    monkeypatch.setenv("REPO", R)
    monkeypatch.setenv("HEAD_SHA", S)
    monkeypatch.setenv("BEFORE_SHA", BEFORE)

    def boom(path):
        raise KeyboardInterrupt

    monkeypatch.setattr(mod, "gh_fetch", boom)
    assert mod.main() == 0
    assert capsys.readouterr().out == "heavy=true\n"


def test_main_prints_exactly_heavy_false_when_proven(monkeypatch, capsys):
    data = good()
    monkeypatch.setenv("REPO", R)
    monkeypatch.setenv("HEAD_SHA", S)
    monkeypatch.setenv("BEFORE_SHA", BEFORE)
    monkeypatch.setattr(mod, "gh_fetch", lambda p: data[p])
    assert mod.main() == 0
    cap = capsys.readouterr()
    assert cap.out == "heavy=false\n"
    assert "N1 d: ok" in cap.err


def test_gh_fetch_uses_timeout_and_no_shell(monkeypatch):
    seen = {}

    def fake_run(cmd, **kw):
        seen.update(kw, cmd=cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="null", stderr="")

    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    assert mod.gh_fetch("repos/o/r/x") is None
    assert seen["timeout"] and seen["check"] is True and not seen.get("shell")
    assert isinstance(seen["cmd"], list)


# ---- run the real workflow step with a fake gh and a stub N1 script ---------------------

BASH = shutil.which("bash")


def _step_text():
    wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return next(s for s in wf["jobs"]["changes"]["steps"] if s.get("id") == "scope")["run"]


def run_step(tmp_path, event, files, n1_body):
    work = tmp_path / "w"
    (work / "scripts").mkdir(parents=True)
    shutil.copy(REPO / "scripts" / "ci_scope.py", work / "scripts" / "ci_scope.py")
    (work / "scripts" / "ci_push_skip.py").write_text(n1_body, encoding="utf-8")
    (work / "marker").write_text("", encoding="utf-8")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    gh = bin_ / "gh"
    gh.write_text('#!/bin/sh\n[ -n "$FAKE_GH_FAIL" ] && exit 1\nprintf \'%s\\n\' "$FAKE_FILES"\n', encoding="utf-8", newline="\n")
    gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
    out = tmp_path / "out"
    env = dict(os.environ, PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}", EVENT_NAME=event, REPO=R, PR_NUMBER="1",
               BEFORE_SHA=BEFORE, HEAD_SHA=S, GH_TOKEN="x", GITHUB_OUTPUT=str(out), FAKE_FILES=files)
    if files == "__FAIL__":
        env["FAKE_GH_FAIL"] = "1"
    r = subprocess.run([BASH, "-e", "-c", _step_text()], cwd=work, env=env, capture_output=True,
                       text=True, encoding="utf-8", errors="replace", check=False)
    assert r.returncode == 0, r.stderr
    return out.read_text(encoding="utf-8").strip(), (work / "marker").read_text(encoding="utf-8")


def stub(printed, code=0):
    return f"import sys, pathlib\npathlib.Path('marker').write_text('called')\nprint({printed!r})\nsys.exit({code})\n"


needs_bash = pytest.mark.skipif(BASH is None, reason="bash required")
CODE = "services/x.py"


@needs_bash
@pytest.mark.parametrize("printed,code,expected", [
    ("heavy=false", 0, "heavy=false"),
    ("heavy=true", 0, "heavy=true"),
    ("heavy=false", 1, "heavy=true"),          # non-zero exit: a printed false is ignored
    ("heavy=falsey", 0, "heavy=true"),
    ("heavy=false\nheavy=true", 0, "heavy=true"),
    ("", 0, "heavy=true"),
    ("garbage", 0, "heavy=true"),
    ("HEAVY=FALSE", 0, "heavy=true"),
])
def test_push_step_only_accepts_exact_heavy_false(tmp_path, printed, code, expected):
    out, marker = run_step(tmp_path, "push", CODE, stub(printed, code))
    assert marker == "called"
    assert out == f"heavy={expected.split('=')[1]}" and out == expected


@needs_bash
def test_push_step_crashing_or_unparsable_n1_script_is_heavy(tmp_path):
    assert run_step(tmp_path, "push", CODE, "raise SystemExit('boom')\n")[0] == "heavy=true"
    assert run_step(tmp_path / "b", "push", CODE, "this is not python (\n")[0] == "heavy=true"


@needs_bash
def test_pull_request_never_runs_n1_even_if_it_would_say_false(tmp_path):
    assert run_step(tmp_path, "pull_request", CODE, stub("heavy=false")) == ("heavy=true", "")


@needs_bash
def test_other_events_never_run_n1(tmp_path):
    assert run_step(tmp_path, "workflow_dispatch", CODE, stub("heavy=false")) == ("heavy=true", "")


@needs_bash
def test_push_with_file_list_api_failure_is_heavy(tmp_path):
    assert run_step(tmp_path, "push", "__FAIL__", stub("heavy=true"))[0] == "heavy=true"


@needs_bash
def test_d32_whitelist_push_stays_false_without_consulting_n1(tmp_path):
    assert run_step(tmp_path, "push", "docs/a.md", stub("heavy=true")) == ("heavy=false", "")


@needs_bash
def test_pull_request_whitelist_only_unchanged(tmp_path):
    assert run_step(tmp_path, "pull_request", "docs/a.md", stub("heavy=true")) == ("heavy=false", "")


def test_changes_job_permissions_minimal_and_triggers_unchanged():
    wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    jobs = wf["jobs"]
    assert jobs["changes"]["permissions"] == {"contents": "read", "pull-requests": "read", "checks": "read"}
    assert "permissions" not in jobs["quality"] and "permissions" not in jobs["quality-windows"]
    assert set(jobs) == {"changes", "quality", "quality-windows"}
    on = wf[True]
    assert on["push"]["branches"] == ["main"] and "pull_request_target" not in on
