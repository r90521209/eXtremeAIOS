#!/usr/bin/env python3
"""Lead inbox hook (XAIOS-132): injects, enforces and records the lead session's unanswered inbox.

One script, three events (dispatch on `hook_event_name`, JSON on stdin):

  UserPromptSubmit  run the scan, print a summary on stdout (it becomes context):
                    "LEAD INBOX: n items, oldest x min" + the items, "LEAD INBOX: clean", or
                    "LEAD INBOX: CHECK FAILED (<reason>)".
  PreToolUse        while an item is overdue (more than scripts/lead_inbox.py OVERDUE_MINUTES) DENY (exit 2):
                    merge_pr.py, claim.py acquire, `gh pr create`, `git push` of a story branch, and the Agent tool for
                    developer / tester. Everything that clears the inbox stays allowed.
  Stop              {"decision": "block"} while an item is overdue; never when `stop_hook_active` is true (loop guard).

Active ONLY when AIOS_MODE is build or unset AND this session holds the `_lead` lease (machine from $SDLC_MACHINE_ID, session
from $SDLC_SESSION_ID when set, compared with `claim.py list`). Inert in runtime / assurance / invalid modes and for every other
session. It must not slow work down: a scan result is cached about 60 seconds (invalidated when the lead posts a comment,
transitions a ticket or reaps a claim). It fails OPEN with a visible warning when the scan itself fails (never exit 2 from an
error of its own); the existing guard pretool_guard.py is separate and unchanged.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parents[1] / "scripts"))
import aios_hooklib as lib  # noqa: E402
import lead_inbox as inbox  # noqa: E402

READ_ONLY_TOOLS = {"Read", "Grep", "Glob"}
AGENT_TOOLS = {"Agent", "Task"}
BLOCKED_SUBAGENTS = {"developer", "tester"}
CLEARING_RE = re.compile(r"jira\.py[\"']?\s+(comment|transition)\b|claim\.py[\"']?.*\breap\b")


def repo_dir() -> str:
    return str(lib.PROJECT_DIR)


def log_failure(text: str) -> None:
    try:
        os.makedirs(inbox.state_dir(repo_dir()), exist_ok=True)
        with open(os.path.join(inbox.state_dir(repo_dir()), "check_failed.log"), "a", encoding="utf-8") as f:
            f.write("%s hook: %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), text))
    except OSError:
        pass


def describe(items) -> str:
    return "\n".join("- %s %s (comment %s, by %s) waiting %.1f min%s: %s" % (
        i["ticket"], i["kind"], i["comment_id"], i.get("author"), i["minutes"], " OVERDUE" if i["overdue"] else "", i.get("summary", ""))
        for i in items)


def overdue_items(res) -> list:
    return [i for i in res["items"] if i["overdue"]]


CLEAR_HINT = ("Clear each item by really handling it: post the [GATE REPORT] (after the Awaiting Gate transition), post the reply to the "
              "human, answer or reap for the worker request. Reading, jira.py comment/transition, claim.py reap/release/heartbeat, "
              "emit_event and gate_decision stay allowed.")


def summary(res) -> str:
    items = res["items"]
    lines = []
    if items:
        lines.append("LEAD INBOX: %d items, oldest %.0f min%s" % (len(items), res["oldest_minutes"], " (%d OVERDUE)" % len(overdue_items(res)) if res["overdue"] else ""))
        lines.append(describe(items))
        if res["overdue"]:
            lines.append(CLEAR_HINT)
    elif res.get("check_failed"):
        pass
    else:
        lines.append("LEAD INBOX: clean")
    if res.get("check_failed"):
        lines.append("LEAD INBOX: CHECK FAILED (%s) -- the inbox could NOT be checked; an unchecked inbox is not an empty one; look at Jira by hand." % res["check_failed"])
    return "\n".join(lines)


def tool_text(tool_input) -> str:
    try:
        return json.dumps(tool_input, ensure_ascii=False).replace("\\\\", "/")
    except (TypeError, ValueError):
        return str(tool_input)


def overdue_denial(tool: str, tool_input: dict, res) -> str | None:
    """Reason (str) when this call must be denied because an item is overdue, else None."""
    what = None
    if tool in AGENT_TOOLS:
        if str((tool_input or {}).get("subagent_type", "")).lower() in BLOCKED_SUBAGENTS:
            what = "starting a %s subagent" % tool_input.get("subagent_type")
    elif tool == "Bash":
        cmd = str((tool_input or {}).get("command", ""))
        if re.search(r"merge_pr", cmd):
            what = "merge_pr.py"
        elif re.search(r"claim\.py", cmd) and re.search(r"\bacquire\b", cmd):
            what = "claim.py acquire (new work)"
        elif re.search(r"\bgh\s+pr\s+create\b", cmd):
            what = "gh pr create"
        elif re.search(r"\bgit\s+push\b", cmd) and not (re.search(r"claim/|hk/", cmd) and "story/" not in cmd):
            what = "git push of a story branch"
    if not what:
        return None
    return ("DENIED by the lead inbox (XAIOS-132): %s is blocked while the lead has overdue inbox items (more than %g min unanswered):\n%s\n%s"
            % (what, res["overdue_minutes"], describe(overdue_items(res)), CLEAR_HINT))


def handle_prompt(hi):
    machine, _ = inbox.local_identity()
    if not machine:
        return 0, "LEAD INBOX: inactive (SDLC_MACHINE_ID is not set in this session's environment, so the lead lease cannot be matched)", ""
    res = inbox.get_result(repo_dir(), force=True)
    if not inbox.is_lead_session(res):
        return 0, "", ""
    return 0, summary(res), ""


def handle_pre(hi):
    tool = hi.get("tool_name") or ""
    tool_input = hi.get("tool_input") if isinstance(hi.get("tool_input"), dict) else {}
    machine, _ = inbox.local_identity()
    if not machine or tool in READ_ONLY_TOOLS:
        return 0, "", ""
    res = inbox.get_result(repo_dir())
    if not inbox.is_lead_session(res):
        return 0, "", ""
    warn = ("LEAD INBOX: CHECK FAILED (%s): not blocking" % res["check_failed"]) if res.get("check_failed") and not res["overdue"] else ""
    if res["overdue"] and not (hi.get("agent_id") or hi.get("agent_type")):
        msg = overdue_denial(tool, tool_input, res)
        if msg:
            return 2, "", msg
    if tool == "Bash" and CLEARING_RE.search(str(tool_input.get("command", ""))):
        inbox.invalidate_cache(repo_dir())
    return 0, "", warn


def handle_stop(hi):
    if hi.get("stop_hook_active"):
        return 0, "", ""
    machine, _ = inbox.local_identity()
    if not machine:
        return 0, "", ""
    res = inbox.get_result(repo_dir())
    if not inbox.is_lead_session(res) or not res["overdue"]:
        return 0, "", ""
    reason = ("The lead inbox has overdue items (more than %g min unanswered); do not end the turn yet:\n%s\n%s"
              % (res["overdue_minutes"], describe(overdue_items(res)), CLEAR_HINT))
    return 0, json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False), ""


HANDLERS = {"UserPromptSubmit": handle_prompt, "PreToolUse": handle_pre, "Stop": handle_stop}


def emit(code: int, out: str, err: str) -> None:
    try:
        if out:
            sys.stdout.buffer.write((out + "\n").encode("utf-8"))
            sys.stdout.flush()
        if err:
            sys.stderr.buffer.write((err + "\n").encode("utf-8"))
            sys.stderr.flush()
    except (OSError, ValueError):
        pass
    os._exit(code)


def main() -> None:
    try:
        raw = sys.stdin.buffer.read().decode("utf-8")
        hi = json.loads(raw) if raw.strip() else {}
        hi = hi if isinstance(hi, dict) else {}
    except (ValueError, OSError):
        emit(0, "", "LEAD INBOX hook: could not parse its input; not blocking.")
    event = str(hi.get("hook_event_name") or (sys.argv[1] if len(sys.argv) > 1 else ""))
    if lib.MODE != "build" or event not in HANDLERS:
        emit(0, "", "")                                   # runtime / assurance / invalid mode: inert
    try:
        code, out, err = HANDLERS[event](hi)
    except BaseException as exc:  # noqa: BLE001 - fail OPEN, visibly (spec: a broken scan must not block work)
        log_failure("%s: %s" % (type(exc).__name__, exc))
        msg = "LEAD INBOX: CHECK FAILED (hook error %s); not blocking" % type(exc).__name__
        emit(0, msg if event == "UserPromptSubmit" else "", msg)
    emit(code, out, err)


if __name__ == "__main__":
    main()
