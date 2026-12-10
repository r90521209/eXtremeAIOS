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
# --- step 4: freeze and tamper protection ---------------------------------------------------------------------------
PROTECTED_DATA = ("metrics/events", ".tmp/events", ".tmp/lead_inbox")          # lead_miss events, their buffer, the inbox state/cache
PROTECTED_CODE = ("lead_inbox.py", "lead_inbox_hook.py", "lead_unfreeze.py")   # the mechanism itself (main-session lead only)
FREEZE_WORDS = ("aios-lead-freeze", "lead_unfreeze")
WRITEISH = re.compile(
    r"(?:^|[\s;&|(])(?:rm|rmdir|del|erase|mv|move|ren|rename|cp|copy|truncate|shred|unlink|tee|dd|ln|install|touch|chmod)\b"
    r"|\bsed\s+-\w*i|\bsed\s+--in-place|\bperl\s+-\w*i|\bgit\s+(?:checkout|restore|reset|clean|rm|stash|mv)\b|(?<![0-9&>-])>"
    r"|Remove-Item|Set-Content|Add-Content|Out-File|Clear-Content|Move-Item|Copy-Item|New-Item|Rename-Item"
    r"|\bopen\s*\(|write_text|write_bytes|os\.(?:remove|unlink|rename|replace|truncate)|shutil\.|\bpython3?(?:\.exe)?\s+-c\b|\bnode\s+-e\b",
    re.I)
EDIT_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
SAFE_READ = {"cat", "head", "tail", "ls", "grep", "rg", "wc", "pwd", "echo", "tr", "sort", "uniq", "cd", "true", "false", "test", "date", "basename", "dirname"}
SAFE_GIT = {"status", "log", "fetch", "diff", "show", "rev-parse", "merge-base", "ls-remote", "ls-files"}
SCRIPT_SUBS = {"jira.py": {"get", "search", "comment", "transition", "whoami", "projects", "fields"},
               "claim.py": {"reap", "release", "heartbeat", "list"}, "emit_event.py": None, "gate_decision.py": None, "lead_inbox.py": None}
OK_REDIRECTS = {">/dev/null", "2>/dev/null", "2>&1", "&>/dev/null", ">&2", "1>&2"}


def norm(text: str) -> str:
    return text.replace("\\", "/").lower()


def split_segments(cmd: str) -> list[str]:
    """Split a shell line on ; & | and newlines outside quotes."""
    segs, cur, q, i = [], [], None, 0
    while i < len(cmd):
        ch = cmd[i]
        if q:
            cur.append(ch)
            if ch == q:
                q = None
        elif ch in "'\"":
            q = ch
            cur.append(ch)
        elif ch in ";|\n" or (ch == "&" and cmd[i - 1:i] not in (">", "") and cmd[i + 1:i + 2] != ">" and not cmd[:i].endswith(("2>", "1>"))):
            segs.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    segs.append("".join(cur))
    return [x.strip() for x in segs if x.strip()]


def inbox_action_ok(cmd: str) -> bool:
    """True when EVERY part of this shell line is an inbox-handling or read-only action (used while frozen)."""
    import shlex

    if any(x in cmd for x in ("$(", "`", "<(", ">(", "${")) or re.search(r"\b(?:eval|exec|source|bash|sh|zsh|powershell|pwsh|cmd)\b", cmd):
        return False
    for seg in split_segments(cmd):
        try:
            toks = shlex.split(seg, posix=True)
        except ValueError:
            return False
        while toks and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", toks[0]):
            toks.pop(0)
        if not toks:
            return False
        for t in toks[1:]:
            if ">" in t and t not in OK_REDIRECTS:
                return False
        head = re.sub(r"\.exe$", "", os.path.basename(toks[0]).lower())
        if head in SAFE_READ:
            continue
        if head == "git":
            if len(toks) > 1 and toks[1] in SAFE_GIT:
                continue
            return False
        if re.fullmatch(r"(?:python[\d.]*|py)", head):
            rest = [t for t in toks[1:] if not t.startswith("-")]
            if not rest or os.path.basename(rest[0]) not in SCRIPT_SUBS:
                return False
            subs = SCRIPT_SUBS[os.path.basename(rest[0])]
            if subs is not None and (len(rest) < 2 or rest[1] not in subs):
                return False
            continue
        return False
    return True


def protect_denial(tool: str, tool_input: dict, main_session: bool) -> str | None:
    text = norm(tool_text(tool_input))
    freeze_words = FREEZE_WORDS + (norm(os.environ.get("AIOS_LEAD_FREEZE_DIR", "")),) if os.environ.get("AIOS_LEAD_FREEZE_DIR") else FREEZE_WORDS
    if any(w in text for w in freeze_words):
        return "the freeze release marker and its script are written only by the user (a shell command typed by the user), never by the lead"
    paths = [norm(str(tool_input.get(k, ""))) for k in ("file_path", "path", "notebook_path")]
    if tool in EDIT_TOOLS:
        if any(any(d in p for d in PROTECTED_DATA) for p in paths):
            return "lead_miss events, their buffer and the inbox state cannot be written with file tools"
        if main_session and any(any(c in p for c in PROTECTED_CODE) for p in paths):
            return "the lead inbox mechanism cannot be edited by the lead session"
    if tool == "Bash":
        cmd = str(tool_input.get("command", ""))
        n = norm(cmd)
        if WRITEISH.search(cmd) and any(d in n for d in PROTECTED_DATA):
            return "commands that delete or rewrite lead_miss events, their buffer or the inbox state are denied (use Read/Grep to look at them)"
        if main_session and WRITEISH.search(cmd) and any(c in n for c in PROTECTED_CODE):
            return "commands that rewrite the lead inbox mechanism are denied for the lead session"
    return None


def frozen_denial(tool: str, tool_input: dict, fz, session: str) -> str | None:
    if tool in EDIT_TOOLS:
        p = norm(str(tool_input.get("file_path", "")))
        if p.startswith(".tmp/") or "/.tmp/" in p:           # comment / report drafts for jira.py --file; protected data already denied
            return None
    elif tool == "Bash" and inbox_action_ok(str(tool_input.get("command", ""))):
        return None
    return ("DENIED: lead FROZEN (XAIOS-132). Session %s has %d lead_miss events (limit %d): every tool call except handling the inbox "
            "(reading, jira.py get/comment/transition, claim.py reap/release/heartbeat, emit_event, gate_decision, drafts under .tmp/) is denied "
            "until the USER releases it. Say so to the user and clear the inbox; the user releases with a shell command of their own "
            "(the ! prefix): python scripts/lead_unfreeze.py %s" % (session, fz["since_release"], inbox.FREEZE_THRESHOLD, session))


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
    sub = bool(hi.get("agent_id") or hi.get("agent_type"))
    why = protect_denial(tool, tool_input, not sub)
    if why:
        return 2, "", "DENIED by the lead inbox (XAIOS-132): %s." % why
    if not sub:
        session, fz = freeze_of(res)
        if fz and fz["frozen"]:
            msg = frozen_denial(tool, tool_input, fz, session)
            if msg:
                return 2, "", msg
        elif res["overdue"]:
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
