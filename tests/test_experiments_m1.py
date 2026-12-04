"""Self-tests for experiments/m1 (stdlib unittest, temp dirs only)."""
import ast
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
M1 = REPO / "experiments" / "m1"
SERVER = M1 / "fake_mcp_server.py"


class Rpc:
    def __init__(self, cmd):
        self.p = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, text=True,
                                  encoding="utf-8")
        self.n = 0

    def send(self, method, params=None, notify=False):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        if not notify:
            self.n += 1
            msg["id"] = self.n
        self.p.stdin.write(json.dumps(msg) + "\n")
        self.p.stdin.flush()
        if notify:
            return None
        return json.loads(self.p.stdout.readline())

    def handshake(self):
        r = self.send("initialize", {"protocolVersion": "2024-11-05",
                                     "capabilities": {}})
        self.send("notifications/initialized", notify=True)
        return r

    def close(self):
        self.p.stdin.close()
        self.p.wait(timeout=10)
        self.p.stdout.close()


def run_py(*args):
    return subprocess.run([sys.executable, *map(str, args)],
                          capture_output=True, text=True, encoding="utf-8")


class FakeServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.log = self.tmp / "calls.jsonl"
        self.rpc = Rpc([sys.executable, str(SERVER), "--log", str(self.log)])
        self.addCleanup(self.rpc.close)

    def test_handshake_and_tools(self):
        r = self.rpc.handshake()
        self.assertIn("protocolVersion", r["result"])
        self.assertIn("tools", r["result"]["capabilities"])
        tools = self.rpc.send("tools/list")["result"]["tools"]
        names = [t["name"] for t in tools]
        self.assertTrue(any(n.startswith("gateway") for n in names))
        self.assertTrue(any(n.startswith("tracker") for n in names))
        self.assertTrue(all("inputSchema" in t for t in tools))

    def test_fixed_content_and_log(self):
        self.rpc.handshake()
        p = {"name": "gateway_echo", "arguments": {"text": "hi"}}
        a = self.rpc.send("tools/call", p)["result"]
        b = self.rpc.send("tools/call", p)["result"]
        self.assertEqual(a["content"], b["content"])
        self.assertIs(a["isError"], False)
        rows = [json.loads(x) for x in
                self.log.read_text(encoding="utf-8").splitlines()
                if json.loads(x)["method"] == "tools/call"]
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual(row["tool"], "gateway_echo")
            self.assertEqual(row["arguments"], {"text": "hi"})

    def test_unknown_does_not_crash(self):
        self.rpc.handshake()
        r1 = self.rpc.send("tools/call", {"name": "nope", "arguments": {}})
        r2 = self.rpc.send("no/such/method")
        self.assertIn("error", r1)
        self.assertIn("error", r2)
        self.assertIn("tools", self.rpc.send("tools/list")["result"])


class BootstrapTests(unittest.TestCase):
    def test_keep_creates_isolated_project(self):
        r = run_py(M1 / "bootstrap.py", "--keep")
        self.assertEqual(r.returncode, 0, r.stderr)
        info = json.loads(r.stdout.strip().splitlines()[-1])
        project = Path(info["project"])
        self.addCleanup(shutil.rmtree, project, True)
        self.assertTrue(project.is_dir())
        self.assertNotIn(REPO, project.resolve().parents)
        self.assertTrue((project / ".claude" / "hooks").is_dir())
        self.assertTrue((project / ".claude" / "settings.json").is_file())
        self.assertTrue((project / ".mcp.json").is_file())
        for n in ("toy-orchestrator.md", "toy-role.md"):
            self.assertTrue((project / ".claude" / "agents" / n).is_file())
        self.assertEqual(info["env"]["AIOS_MODE"], "runtime")
        cfg = json.loads(Path(info["mcp_config"]).read_text(encoding="utf-8"))
        srv = next(iter(cfg["mcpServers"].values()))
        rpc = Rpc([srv["command"], *srv["args"]])
        try:
            r = rpc.handshake()
            self.assertIn("tools", r["result"]["capabilities"])
            self.assertTrue(rpc.send("tools/list")["result"]["tools"])
        finally:
            rpc.close()

    def test_default_cleans_up(self):
        r = run_py(M1 / "bootstrap.py")
        self.assertEqual(r.returncode, 0, r.stderr)
        info = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertFalse(Path(info["project"]).exists())


class RecordTests(unittest.TestCase):
    def test_record(self):
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, True)
        r = run_py(M1 / "record.py", "--out", out, "--name", "t1", "--",
                   sys.executable, "-c",
                   "print('ok'); import sys; sys.exit(3)")
        self.assertEqual(r.returncode, 3)
        rec = json.loads((out / "t1.json").read_text(encoding="utf-8"))
        self.assertIn("command", rec)
        self.assertEqual(rec["exit_code"], 3)
        self.assertIn("ok", rec["stdout"])
        self.assertTrue((out / "t1.txt").is_file())


class HygieneTests(unittest.TestCase):
    def test_stdlib_only_no_model_or_network(self):
        for py in M1.rglob("*.py"):
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                mods = []
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0:
                    mods = [node.module]
                for m in mods:
                    top = m.split(".")[0]
                    self.assertIn(top, sys.stdlib_module_names, (py, m))
                    self.assertNotIn(top, {"socket", "urllib", "http",
                                           "requests"}, (py, m))


if __name__ == "__main__":
    unittest.main()
