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
IMPORT_ERROR = None
try:                                                      # a broken import must be reported by main(), never be an uncaught traceback
    import aios_hooklib as lib  # noqa: E402
    import lead_inbox as inbox  # noqa: E402
    import lead_inbox_shell as sh  # noqa: E402
except BaseException as _exc:  # noqa: BLE001
    IMPORT_ERROR = "%s: %s" % (type(_exc).__name__, _exc)

READ_ONLY_TOOLS = {"Read", "Grep", "Glob"}
AGENT_TOOLS = {"Agent", "Task"}
BLOCKED_SUBAGENTS = {"developer", "tester"}
EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
DRAFT_EXT = (".md", ".txt")


def is_other_shell_tool(tool: str, tool_input: dict) -> bool:
    """PowerShell, Monitor and any other tool that runs a `command` text, except Bash."""
    return tool != "Bash" and (tool in ("PowerShell", "Monitor") or isinstance(tool_input.get("command"), str))


SHELL_MSG = "LEAD INBOX: use Bash while items are overdue/frozen (the %s tool is not analysed by the lead inbox)"


def cwd_of(hi) -> str:
    return str(hi.get("cwd") or os.getcwd())


def home_dir() -> str:
    return os.path.expanduser("~")


def tool_paths(tool_input: dict) -> list[str]:
    return [str(tool_input.get(k)) for k in ("file_path", "path", "notebook_path") if tool_input.get(k)]


def protect_denial(tool: str, tool_input: dict, hi, main_session: bool) -> str | None:
    """Marker / script / record / mechanism protection: every spelling of a path is normalised (.., ./, //, case, symlinks)."""
    project, fdir, cwd = repo_dir(), inbox.freeze_dir(), cwd_of(hi)
    if tool == "Bash" or is_other_shell_tool(tool, tool_input):
        why = sh.protect_denial(str(tool_input.get("command", "")), cwd, project, fdir, main_session)
    else:
        # only the PATH arguments of a file tool are checked; free text (content, new_string, a prompt, a message) is never a marker write
        why = None
        if tool in EDIT_TOOLS:
            for p in tool_paths(tool_input):
                why = sh.path_protected(p, cwd, project, fdir, main_session)
                if why:
                    break
    if not why:
        return None
    return {"marker": "the freeze release marker and its script are written only by the user (a shell command typed by the user), never by the lead",
            "record": "lead_miss events, their buffer and the inbox state cannot be deleted or rewritten",
            "mechanism": "the lead inbox mechanism cannot be edited by the lead session",
            "env": "setting LEAD_INBOX_*, SDLC_*, AIOS_* or CLAUDE_PROJECT_DIR in a command is denied (they are test seams and session identity)"}.get(why, "this path is protected (%s)" % why)


def drafts_dir() -> str:
    return os.path.normcase(os.path.realpath(os.path.join(repo_dir(), ".tmp", "drafts")))


def frozen_denial(tool: str, tool_input: dict, hi, fz, session: str) -> str | None:
    """While frozen only an ALLOW list passes: inbox scripts by resolved path, read-only commands, drafts under .tmp/drafts/*.md|txt."""
    cwd = cwd_of(hi)
    if is_other_shell_tool(tool, tool_input):
        return SHELL_MSG % tool
    if tool in EDIT_TOOLS:
        paths = tool_paths(tool_input)
        if paths and all(sh.under(sh.resolve(p, cwd), drafts_dir()) and p.lower().endswith(DRAFT_EXT) and sh.resolve(p, cwd).endswith(DRAFT_EXT)
                         for p in paths):
            return None
    elif tool == "Bash" and sh.allowed_inbox(str(tool_input.get("command", "")), cwd, repo_dir(), home_dir()):
        return None
    return ("DENIED: lead FROZEN (XAIOS-132). Session %s has %d lead_miss events (limit %d): every tool call except handling the inbox "
            "(reading, the jira.py / claim.py / emit_event / gate_decision scripts with inbox subcommands, drafts under .tmp/drafts/*.md) is denied "
            "until the USER releases it. Say so to the user and clear the inbox; the user releases with a shell command of their own "
            "(the ! prefix): python scripts/lead_unfreeze.py %s" % (session, fz["since_release"], inbox.FREEZE_THRESHOLD, session))


CLEARING_RE = re.compile(r"jira\.py\"?'?\s+(?:comment|transition)\b|claim\.py\"?'?.*\breap\b")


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


def freeze_of(res):
    session = (res.get("lead") or {}).get("session") or ""
    return session, inbox.freeze_status(repo_dir(), session) if session else None


def summary(res) -> str:
    items = res["items"]
    lines = []
    session, fz = freeze_of(res)
    if fz and fz["frozen"]:
        lines.append("LEAD FROZEN: %d lead_miss in session %s; only inbox handling is allowed until the user runs: python scripts/lead_unfreeze.py %s"
                     % (fz["since_release"], session, session))
    elif fz and fz["count"]:
        lines.append("LEAD MISSES this session: %d (freeze at %d)" % (fz["count"], inbox.FREEZE_THRESHOLD))
    if fz and fz.get("ignored_marker"):
        lines.append("LEAD FROZEN: release marker ignored: created before freeze (or dated in the future; a valid release is written by the user only after the freeze began)")
    if session:
        gone = inbox.record_mismatch(repo_dir(), session)
        if gone:
            lines.append("LEAD INBOX: RECORD MISMATCH: %d lead_miss item(s) known from origin/main or the out-of-repo ledger are missing from the local record "
                         "(local state deleted?): %s" % (len(gone), ", ".join(gone[:5])))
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


def overdue_denial(tool: str, tool_input: dict, hi, res) -> str | None:
    """Reason (str) when this call must be denied because an item is overdue, else None."""
    what = None
    if is_other_shell_tool(tool, tool_input):
        return SHELL_MSG % tool
    if tool in AGENT_TOOLS:
        if str((tool_input or {}).get("subagent_type", "")).lower() in BLOCKED_SUBAGENTS:
            what = "starting a %s subagent" % tool_input.get("subagent_type")
    elif tool == "Bash":
        what = sh.new_work_denial(str(tool_input.get("command", "")), cwd_of(hi), repo_dir())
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
        if res.get("lead") is None and res.get("check_failed"):
            # the lead is unknown because the claims could not be read: do not go silently inert
            log_failure("claims unreadable: %s" % res["check_failed"])
            return 0, "LEAD INBOX: CHECK FAILED (claims unreadable: %s) -- cannot tell whether this session is the lead, so the inbox was NOT checked; look at Jira by hand." % res["check_failed"], ""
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
    why = protect_denial(tool, tool_input, hi, not (hi.get("agent_id") or hi.get("agent_type")))
    if why:
        return 2, "", "DENIED by the lead inbox (XAIOS-132): %s." % why
    session, fz = freeze_of(res)                           # subagents are subject to the same rules as the lead (only reading is exempt)
    if fz and fz["frozen"]:
        msg = frozen_denial(tool, tool_input, hi, fz, session)
        if msg:
            return 2, "", msg
    elif res["overdue"]:
        msg = overdue_denial(tool, tool_input, hi, res)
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
    res = inbox.get_result(repo_dir(), force=True)        # a cached scan may predate the answer: re-scan before blocking (XAIOS-138)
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


def frozen_guess(machine: str) -> bool:
    """Standard library only: is this machine's session frozen according to the state file and the out-of-repo ledger? (used when the
    hook itself is broken: a frozen session must not slip out through a hook error)"""
    project = os.environ.get("CLAUDE_PROJECT_DIR") or str(HERE.parents[1])
    fdir = os.environ.get("AIOS_LEAD_FREEZE_DIR") or os.path.join(os.path.expanduser("~"), ".claude", "aios-lead-freeze")
    per: dict = {}

    def add(items):
        for v in (items or {}).values():
            if isinstance(v, dict) and v.get("machine") == machine:
                per[v.get("session")] = per.get(v.get("session"), 0) + 1

    try:
        with open(os.path.join(project, ".tmp", "lead_inbox", "state.json"), encoding="utf-8") as f:
            add(json.load(f).get("seen"))
    except (OSError, ValueError):
        pass
    try:
        for n in os.listdir(fdir.rstrip("/\\") + "-ledger"):
            with open(os.path.join(fdir.rstrip("/\\") + "-ledger", n), encoding="utf-8") as f:
                add(json.load(f).get("items"))
    except (OSError, ValueError):
        pass
    sess = os.environ.get("SDLC_SESSION_ID")
    return any(n >= 3 and (not sess or k == sess) and not os.path.exists(os.path.join(fdir, "%s.released" % k)) for k, n in per.items())


def hook_error(event: str, hi: dict, why: str) -> None:
    """The hook itself is broken (import error, uncaught exception): say so visibly; fail open, except while frozen (then deny)."""
    msg = "LEAD INBOX: HOOK ERROR (%s) -- CHECK FAILED: the lead inbox could NOT be checked or enforced for this call" % why
    if os.environ.get("AIOS_MODE", "build") != "build" or not os.environ.get("SDLC_MACHINE_ID"):
        emit(0, "", "")
    tool = str(hi.get("tool_name") or "")
    if event == "PreToolUse" and tool not in READ_ONLY_TOOLS and frozen_guess(os.environ["SDLC_MACHINE_ID"]):
        emit(2, "", msg + "; this session is FROZEN, so the call is denied until the hook works or the user releases it")
    emit(0, msg if event in ("UserPromptSubmit", "Stop") else "", msg)


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")          # messages carry Chinese text; a Windows code page must not break them
    hi: dict = {}
    event = ""
    try:
        try:
            raw = sys.stdin.buffer.read().decode("utf-8")
            hi = json.loads(raw) if raw.strip() else {}
            hi = hi if isinstance(hi, dict) else {}
        except (ValueError, OSError):
            emit(0, "", "LEAD INBOX hook: could not parse its input; not blocking.")
        event = str(hi.get("hook_event_name") or (sys.argv[1] if len(sys.argv) > 1 else ""))
        if IMPORT_ERROR:
            hook_error(event, hi, IMPORT_ERROR)
        if lib.MODE != "build" or event not in HANDLERS:
            emit(0, "", "")                               # runtime / assurance / invalid mode: inert
        try:
            code, out, err = HANDLERS[event](hi)
        except BaseException as exc:  # noqa: BLE001 - fail OPEN, visibly (spec: a broken scan must not block work), deny when frozen
            log_failure("%s: %s" % (type(exc).__name__, exc))
            hook_error(event, hi, type(exc).__name__)
        emit(code, out, err)
    except BaseException as exc:  # noqa: BLE001
        hook_error(event, hi, type(exc).__name__)


if __name__ == "__main__":
    main()
