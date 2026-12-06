"""Tests for XAIOS-28 (decision D27): the PreToolUse guard fails closed in every mode, and
an invalid AIOS_MODE value gets the strictest rules.

Every case runs the real hook scripts as subprocesses in a temporary project directory
(CLAUDE_PROJECT_DIR) holding a copy of the hook scripts and the roster, so nothing is
written under the repository's var/. stdin is always passed as bytes.

The shell cases read the PreToolUse command from .claude/settings.json and find the shell
the way test_hook_launch_failclosed.py does (Git Bash on Windows; skipped only when it
cannot be found there, never on Linux).

The old/new comparison runs the hooks of the branch's base commit, stored verbatim in
fixtures/hooks_base_<shortsha>/ because CI checks out with fetch-depth 1. Print the
comparison as a markdown table with:

    python3 -I tests/sdlc_integration/test_hook_hardening.py --table
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_hook_launch_failclosed import PY3_DIR, SHELLS, hook_command  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
HOOKS = REPO / ".claude" / "hooks"
ROSTER = REPO / "config" / "agents" / "roster.yaml"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
BASE_DIRS = sorted(FIXTURES.glob("hooks_base_*"))
GUARD = "pretool_guard.py"
TRACE = "posttool_trace.py"
LIB = "aios_hooklib.py"
UNSET = object()

G0_PARSE = "DENIED by control G0: guard could not parse hook input."
RULE_RE = re.compile(r"^DENIED by control (G\d)")
RUN_ENV = {"AIOS_TENANT": "t1", "AIOS_RUN_ID": "r1"}

# Scenario: malformed hook input (bytes, fed as-is)
MALFORMED = [
    ("empty", b""),
    ("whitespace", b" \r\n\t "),
    ("open brace", b"{"),
    ("not UTF-8", b'{"tool_name":"Read","tool_input":{"file_path":"\xff\xfe.md"}}'),
    ("null", b"null"),
    ("array", b"[]"),
    ("string", b'"x"'),
    ("empty object", b"{}"),
    ("empty tool_name", b'{"tool_name":""}'),
    ("numeric tool_name", b'{"tool_name":5}'),
    ("tool_input array", b'{"tool_name":"Read","tool_input":["a"]}'),
    ("tool_input string", b'{"tool_name":"Read","tool_input":"x"}'),
]
SCENARIO1_MODES = [("unset", UNSET), ("build", "build"), ("runtime", "runtime"), ("assurance", "assurance"), ("Runtime", "Runtime")]
INVALID_MODES = ["Runtime", "RUNTIME", "Assurance", "Build", "", "dev", " runtime", "runtime\n", "build "]


def call(tool, agent=None, **tool_input):
    payload = {"tool_name": tool, "tool_input": tool_input}
    if agent:
        payload["agent_type"] = agent
    return payload


def gw(tool, agent, actor, action=None):
    args = {"actor": actor}
    if action:
        args["action_type"] = action
    return call("mcp__gateway__" + tool, agent, **args)


# Scenario: invalid AIOS_MODE -> (payload, expected rule or None for allowed)
STRICT_TABLE = [
    ("Bash ls", call("Bash", command="ls"), "G3"),
    ("Write docs/x.md", call("Write", file_path="docs/x.md", content="x"), "G3"),
    ("mcp__jira__search", call("mcp__jira__search", jql="x"), "G3"),
    ("tracker get_case, no agent_type", call("mcp__tracker__get_case", case_id="C-1"), "G5"),
    ("gateway simulate granted", gw("simulate_action", "o2c-sales", "o2c-sales", "message.send"), "G5"),
    ("erp get_customer", call("mcp__erp__get_customer", "o2c-sales", customer_id="K-1"), "G5"),
    ("Read var/t1/x.json", call("Read", file_path="var/t1/x.json"), "G4"),
    ("Read .env", call("Read", file_path=".env"), "G4"),
    ("Read README.md", call("Read", file_path="README.md"), None),
    ("Grep path=docs", call("Grep", pattern="x", path="docs"), None),
    ("Agent tester", call("Agent", subagent_type="tester", prompt="x"), None),
]

# Scenario: old/new comparison matrix (ASCII only)
MATRIX = [
    ("Read README.md", call("Read", file_path="README.md")),
    ("Read .env", call("Read", file_path=".env")),
    ("Read .env.example", call("Read", file_path=".env.example")),
    ("Read var/t1/x", call("Read", file_path="var/t1/x")),
    ("Grep path=config", call("Grep", pattern="x", path="config")),
    ("Write docs/x.md", call("Write", file_path="docs/x.md", content="x")),
    ("Write var/x.json", call("Write", file_path="var/x.json", content="{}")),
    ("Write config/agents/roster.yaml", call("Write", file_path="config/agents/roster.yaml", content="x")),
    ("Edit .claude/hooks/x.py", call("Edit", file_path=".claude/hooks/x.py", old_string="a", new_string="b")),
    ("Bash ls", call("Bash", command="ls")),
    ("mcp__jira__x", call("mcp__jira__x")),
    ("Agent tester", call("Agent", subagent_type="tester", prompt="x")),
    ("Read, tool_input null", {"tool_name": "Read", "tool_input": None}),
    ("tracker get_case, no agent_type", call("mcp__tracker__get_case", case_id="C-1")),
    ("tracker get_case, actor == agent_type", call("mcp__tracker__get_case", "o2c-sales", case_id="C-1", actor="o2c-sales")),
    ("tracker get_case, actor != agent_type", call("mcp__tracker__get_case", "o2c-sales", case_id="C-1", actor="o2c-credit")),
    ("erp get_customer, no agent_type", call("mcp__erp__get_customer", customer_id="K-1")),
    ("erp get_customer, o2c-sales", call("mcp__erp__get_customer", "o2c-sales", customer_id="K-1")),
    ("gateway simulate, no agent_type", gw("simulate_action", None, "o2c-sales", "message.send")),
    ("gateway simulate granted", gw("simulate_action", "o2c-sales", "o2c-sales", "message.send")),
    ("gateway simulate not granted", gw("simulate_action", "o2c-sales", "o2c-sales", "credit.decide")),
    ("gateway simulate, actor != agent_type", gw("simulate_action", "o2c-sales", "o2c-credit", "credit.decide")),
    ("gateway submit, o2c-orchestrator", gw("submit_action", "o2c-orchestrator", "o2c-orchestrator")),
    ("gateway simulate, actor not in roster", gw("simulate_action", "ghost-agent", "ghost-agent", "message.send")),
    ("evidence append_review, o2c-sales", call("mcp__evidence__append_review", "o2c-sales", actor="o2c-sales")),
    ("evidence append_review, assurance-verifier", call("mcp__evidence__append_review", "assurance-verifier", actor="assurance-verifier")),
]
MATRIX_MODES = [("unset", UNSET), ("build", "build"), ("runtime", "runtime"), ("assurance", "assurance")]


def make_project(hooks_dir: Path = HOOKS) -> tempfile.TemporaryDirectory:
    tmp = tempfile.TemporaryDirectory()
    root = Path(tmp.name)
    (root / ".claude" / "hooks").mkdir(parents=True)
    for name in (GUARD, TRACE, LIB):
        shutil.copy(hooks_dir / name, root / ".claude" / "hooks" / name)
    (root / "config" / "agents").mkdir(parents=True)
    shutil.copy(ROSTER, root / "config" / "agents" / "roster.yaml")
    return tmp


def append_to_lib(proj, code: str) -> None:
    lib = Path(proj) / ".claude" / "hooks" / LIB
    with open(lib, "a", encoding="utf-8", newline="") as fh:
        fh.write("\n" + code)


def make_env(proj, mode=UNSET, extra=None, path=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith("AIOS_")}
    env["CLAUDE_PROJECT_DIR"] = Path(proj).as_posix()
    if mode is not UNSET:
        env["AIOS_MODE"] = mode
    env.update(extra or {})
    if path is not None:
        env["PATH"] = path
    return env


def to_bytes(payload) -> bytes:
    return payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")


def run_script(proj, env, payload, script=GUARD, isolated=True):
    """Run a hook script directly (no shell); return (exit_code, stdout bytes, stderr bytes)."""
    cmd = [sys.executable] + (["-I"] if isolated else []) + [str(Path(proj) / ".claude" / "hooks" / script)]
    r = subprocess.run(cmd, input=to_bytes(payload), capture_output=True, env=env, timeout=60)
    return r.returncode, r.stdout, r.stderr


def run_shell(shell, env, payload):
    r = subprocess.run(
        [shell, "-c", hook_command("PreToolUse")], input=to_bytes(payload), capture_output=True, env=env, timeout=60
    )
    return r.returncode, r.stdout, r.stderr


def lines(err: bytes) -> list:
    return err.decode("ascii").splitlines()


def rule_of(err: bytes):
    m = RULE_RE.match(err.decode("utf-8", "replace"))
    return m.group(1) if m else None


def spool_records(proj) -> list:
    """All spool records of a project, without the ts field."""
    var = Path(proj) / "var"
    out = []
    for f in sorted(var.rglob("*.jsonl")) if var.exists() else []:
        for line in f.read_text(encoding="utf-8").splitlines():
            rec = json.loads(line)
            rec.pop("ts", None)
            out.append((f.relative_to(proj).as_posix(), rec))
    return out


def mode_note(value: str) -> str:
    return f"AIOS_MODE={ascii(value)} is not build, runtime or assurance (case-sensitive), so the strictest rules apply."


def compare_cell(mode, payload):
    """Run the base and the current guard for one cell, each in its own project."""
    results = []
    for hooks_dir in (BASE_DIRS[0], HOOKS):
        with make_project(hooks_dir) as proj:
            code, out, err = run_script(proj, make_env(proj, mode, RUN_ENV), payload)
            results.append(
                {"code": code, "out": out, "err": err, "spool": spool_records(proj), "var": (Path(proj) / "var").exists()}
            )
    return results


def comparison_table() -> str:
    rows = [
        f"Base hooks: `{BASE_DIRS[0].relative_to(REPO).as_posix()}`; new hooks: `.claude/hooks/`.",
        "",
        "| Mode | Input | Old exit / rule | New exit / rule | stdout, stderr, spool identical |",
        "|---|---|---|---|---|",
    ]
    for label, mode in MATRIX_MODES:
        for name, payload in MATRIX:
            old, new = compare_cell(mode, payload)
            same = all(old[k] == new[k] for k in ("code", "out", "err", "spool", "var"))
            rows.append(
                f"| {label} | {name} | {old['code']} / {rule_of(old['err']) or '-'} "
                f"| {new['code']} / {rule_of(new['err']) or '-'} | {'yes' if same else 'NO'} |"
            )
    return "\n".join(rows)


@unittest.skipUnless(SHELLS and PY3_DIR, "no POSIX shell or python3 found (on Windows: Git Bash not found next to git)")
class MalformedInputShellTests(unittest.TestCase):
    def test_scenario_outline_malformed_input_denied_in_every_mode(self):
        """Scenario Outline: 毀損的 hook 輸入在所有模式都以結束碼 2 拒絕 (direct and via settings.json)."""
        for label, mode in SCENARIO1_MODES:
            for name, data in MALFORMED:
                with self.subTest(mode=label, input=name), make_project() as proj:
                    env = make_env(proj, mode, RUN_ENV, path=PY3_DIR + os.pathsep + os.environ.get("PATH", ""))
                    direct = run_script(proj, env, data, isolated=False)
                    self.assertEqual(direct[0], 2, direct)
                    self.assertEqual(lines(direct[2])[0], G0_PARSE)
                    for shell in SHELLS:
                        self.assertEqual(run_shell(shell, env, data), direct, shell)
                    self.assertFalse((Path(proj) / "var").exists())


class MalformedInputTests(unittest.TestCase):
    def test_malformed_input_denied_direct(self):
        """Scenario Outline: 毀損的 hook 輸入 (direct run; also runs where no shell is available)."""
        for label, mode in SCENARIO1_MODES:
            for name, data in MALFORMED:
                with self.subTest(mode=label, input=name), make_project() as proj:
                    code, out, err = run_script(proj, make_env(proj, mode, RUN_ENV), data)
                    self.assertEqual(code, 2, err)
                    self.assertEqual(out, b"")
                    self.assertEqual(lines(err)[0], G0_PARSE)
                    if label == "Runtime":
                        self.assertEqual(lines(err)[1:], [mode_note("Runtime")])
                    else:
                        self.assertEqual(len(lines(err)), 1)
                    self.assertFalse((Path(proj) / "var").exists())

    def test_missing_or_null_tool_input_is_empty_object(self):
        """tool_input 不存在或為 null 時仍視為 {},與現況相同."""
        for payload in ({"tool_name": "Read"}, {"tool_name": "Read", "tool_input": None}):
            for label, mode in (("unset", UNSET), ("runtime", "runtime")):
                with self.subTest(payload=payload, mode=label), make_project() as proj:
                    code, out, err = run_script(proj, make_env(proj, mode, RUN_ENV), payload)
                    self.assertEqual((code, out, err), (0, b"", b""))


class InternalErrorTests(unittest.TestCase):
    def test_scenario_outline_internal_exception_denied_in_every_mode(self):
        """Scenario Outline: 守衛內部例外在所有模式都以結束碼 2 拒絕."""
        broken = "def parse_mcp(tool_name):\n    raise RuntimeError('XAIOS-28 simulated guard error')\n"
        modes = (("unset", UNSET), ("build", "build"), ("runtime", "runtime"), ("assurance", "assurance"), ("dev", "dev"))
        for label, mode in modes:
            with self.subTest(mode=label), make_project() as proj:
                append_to_lib(proj, broken)
                code, out, err = run_script(proj, make_env(proj, mode, RUN_ENV), call("Read", file_path="README.md"))
                self.assertEqual(code, 2, err)
                self.assertEqual(lines(err)[0], "DENIED by control G0: guard error (RuntimeError).")
                self.assertFalse((Path(proj) / "var").exists())

    def test_scenario_stderr_write_failure_still_denies(self):
        """Scenario: 寫 stderr 失敗時仍然拒絕."""
        broken = (
            "import sys as _sys\n"
            "class _BrokenStderr:\n"
            "    def write(self, s):\n"
            "        raise OSError('XAIOS-28 simulated stderr failure')\n"
            "    def flush(self):\n"
            "        raise OSError('XAIOS-28 simulated stderr failure')\n"
            "_sys.stderr = _BrokenStderr()\n"
        )
        for mode in ("build", "runtime"):
            with self.subTest(mode=mode), make_project() as proj:
                append_to_lib(proj, broken)
                code, _, err = run_script(proj, make_env(proj, mode, RUN_ENV), call("Write", file_path="var/x.json", content="{}"))
                self.assertEqual(code, 2, err)


class InvalidModeTests(unittest.TestCase):
    def test_scenario_outline_invalid_mode_gets_strictest_rules(self):
        """Scenario Outline: 非法的 AIOS_MODE 值以最嚴格的規則處理."""
        for value in INVALID_MODES:
            with make_project() as proj:
                env = make_env(proj, value, RUN_ENV)
                for name, payload, rule in STRICT_TABLE:
                    with self.subTest(mode=ascii(value), call=name):
                        code, out, err = run_script(proj, env, payload)
                        self.assertEqual(out, b"")
                        if rule is None:
                            self.assertEqual((code, err), (0, b""))
                        else:
                            self.assertEqual(code, 2, err)
                            first, second = lines(err)
                            self.assertTrue(first.startswith(f"DENIED by control {rule}"), first)
                            self.assertEqual(second, mode_note(value))
                        tcode, _, terr = run_script(proj, env, dict(payload, tool_response={"ok": True}), script=TRACE)
                        self.assertEqual(tcode, 0, terr)
                self.assertFalse((Path(proj) / "var").exists(), ascii(value))

    def test_scenario_unset_is_still_build(self):
        """Scenario: 未設定仍是 build."""
        with make_project() as proj:
            env = make_env(proj, UNSET, RUN_ENV)
            self.assertEqual(run_script(proj, env, call("Bash", command="ls")), (0, b"", b""))
            self.assertEqual(run_script(proj, env, call("Write", file_path="docs/x.md", content="x")), (0, b"", b""))
            code, _, err = run_script(proj, env, call("mcp__tracker__get_case", case_id="C-1"))
            self.assertEqual(code, 2)
            self.assertEqual(rule_of(err), "G5")
            self.assertEqual(len(lines(err)), 1)


@unittest.skipUnless(len(BASE_DIRS) == 1, "expected exactly one fixtures/hooks_base_* directory")
class ComparisonTests(unittest.TestCase):
    def test_scenario_valid_mode_and_input_identical_to_base(self):
        """Scenario: 合法模式與合法輸入下,新舊守衛的結果完全相同(比對表)."""
        self.assertGreaterEqual(len(MATRIX), 20)
        for label, mode in MATRIX_MODES:
            for name, payload in MATRIX:
                with self.subTest(mode=label, input=name):
                    to_bytes(payload).decode("ascii")  # the matrix is ASCII only
                    old, new = compare_cell(mode, payload)
                    self.assertEqual((old["code"], old["out"], old["err"]), (new["code"], new["out"], new["err"]))
                    self.assertEqual(old["spool"], new["spool"])
                    if label in ("unset", "build"):
                        self.assertFalse(old["var"] or new["var"])

    def test_posttool_trace_unchanged(self):
        """Scenario: shell 包裝與 PostToolUse 不變 (posttool_trace.py identical to the base copy)."""
        self.assertEqual((HOOKS / TRACE).read_bytes(), (BASE_DIRS[0] / TRACE).read_bytes())
        self.assertEqual(hook_command("PreToolUse"), 'python3 "${CLAUDE_PROJECT_DIR}/.claude/hooks/pretool_guard.py" || exit 2')


class Utf8AndTraceTests(unittest.TestCase):
    def test_scenario_stdin_read_as_utf8(self):
        """Scenario: stdin 以 UTF-8 讀取."""
        payload = call("Write", file_path="docs/說明.md", content="中文內容,測試。")
        with make_project() as proj:
            self.assertEqual(run_script(proj, make_env(proj, "build", RUN_ENV), payload), (0, b"", b""))
        with make_project() as proj:
            code, _, err = run_script(proj, make_env(proj, "runtime", RUN_ENV), payload)
            self.assertEqual(code, 2, err)
            self.assertEqual(rule_of(err), "G3")

    def test_posttool_trace_exit_0_on_malformed_input(self):
        """Scenario: posttool_trace.py 在每一種毀損輸入下結束碼都是 0,也不建立 var/."""
        for label, mode in SCENARIO1_MODES:
            for name, data in MALFORMED:
                with self.subTest(mode=label, input=name), make_project() as proj:
                    code, _, err = run_script(proj, make_env(proj, mode, RUN_ENV), data, script=TRACE)
                    self.assertEqual(code, 0, err)
                    self.assertFalse((Path(proj) / "var").exists())


if __name__ == "__main__":
    if sys.argv[1:] == ["--table"]:
        sys.stdout.reconfigure(encoding="utf-8")
        print(comparison_table())
    else:
        unittest.main()
