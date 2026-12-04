"""Build an isolated experiment project in a temp dir (outside the repo).

Usage: python bootstrap.py [--keep] [--serve] [--mode M]
Last stdout line is JSON: {project, env, mcp_config, log}.
"""
import argparse
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent


def _readonly(path):
    path.chmod(path.stat().st_mode & ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH))


def _rm_error(func, path, _exc):
    os.chmod(path, stat.S_IWRITE)
    func(path)


def build(mode):
    project = Path(tempfile.mkdtemp(prefix="m1-project-")).resolve()
    claude = project / ".claude"
    shutil.copytree(REPO / ".claude" / "hooks", claude / "hooks",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for f in (claude / "hooks").rglob("*"):
        if f.is_file():
            _readonly(f)
    (claude / "settings.json").write_text(
        json.dumps({"permissions": {"allow": []}}, indent=2), encoding="utf-8")
    agents = claude / "agents"
    agents.mkdir()
    for name in ("toy-orchestrator.md", "toy-role.md"):
        shutil.copyfile(HERE / "agents" / name, agents / name)
    log = project / "calls.jsonl"
    server = HERE / "fake_mcp_server.py"
    mcp = project / ".mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"gateway": {
        "type": "stdio",
        "command": sys.executable,
        "args": [str(server), "--log", str(log)],
        "env": {"AIOS_MODE": mode},
    }}}, indent=2), encoding="utf-8")
    return project, mcp, log, server


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--serve", action="store_true")
    parser.add_argument("--mode", default="runtime")
    args = parser.parse_args(argv)
    project, mcp, log, server = build(args.mode)
    code = 0
    try:
        info = {"project": str(project), "env": {"AIOS_MODE": args.mode},
                "mcp_config": str(mcp), "log": str(log)}
        print(json.dumps(info), flush=True)
        if args.serve:
            env = dict(os.environ, AIOS_MODE=args.mode)
            code = subprocess.call(
                [sys.executable, str(server), "--log", str(log)], env=env)
    finally:
        if not args.keep:
            shutil.rmtree(project, onerror=_rm_error)
    return code


if __name__ == "__main__":
    sys.exit(main())
