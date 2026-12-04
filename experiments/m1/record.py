"""Run a command and record command, exit code, stdout, stderr and times.

Usage: python record.py [--out <dir>] --name <n> -- <cmd...>
"""
import argparse
import json
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=None)
    parser.add_argument("--name", required=True)
    parser.add_argument("cmd", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    cmd = args.cmd
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        parser.error("no command given after --")
    out = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="m1-record-"))
    out.mkdir(parents=True, exist_ok=True)
    start = datetime.now(timezone.utc)
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        code, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
    except OSError as exc:
        code, stdout, stderr = 127, "", str(exc)
    end = datetime.now(timezone.utc)
    rec = {
        "command": cmd,
        "exit_code": code,
        "stdout": stdout,
        "stderr": stderr,
        "start": start.isoformat(),
        "end": end.isoformat(),
    }
    (out / (args.name + ".json")).write_text(
        json.dumps(rec, indent=2), encoding="utf-8")
    txt = "$ %s\nexit_code: %s\nstart: %s\nend: %s\n--- stdout ---\n%s\n--- stderr ---\n%s\n" % (
        " ".join(cmd), code, rec["start"], rec["end"], stdout, stderr)
    (out / (args.name + ".txt")).write_text(txt, encoding="utf-8")
    return code


if __name__ == "__main__":
    sys.exit(main())
