"""XAIOS-299: the runtime guard hook blocks the call when it fails or times out."""

import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _ver(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in str(text).split("."))


def test_guard_hook_fail_closed():
    settings = json.loads((ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))
    handlers = [
        h
        for entry in settings["hooks"]["PreToolUse"]
        for h in entry["hooks"]
        if "pretool_guard.py" in h.get("command", "")
    ]
    assert len(handlers) == 1
    assert handlers[0]["onFailure"] == "block"
    assert "timeout" in handlers[0]

    dispatcher = yaml.safe_load(
        (ROOT / "config" / "runtime" / "dispatcher.yaml").read_text(encoding="utf-8")
    )
    pinned = dispatcher["preflight"]["pinned_claude_code_version"]
    assert _ver(pinned) >= _ver("2.1.295")
