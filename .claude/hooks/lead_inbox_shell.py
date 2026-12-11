"""Shell and path analysis for the lead inbox hook (XAIOS-132). Standard library only.

Two different questions are answered here, on purpose with different tools:

  * `allowed_inbox`: an ALLOW list. True only when every part of the command is fully understood and is one of: an inbox script
    (identified by its RESOLVED absolute path, never by basename) with an allowed subcommand, or a short list of read-only
    commands whose options were checked. Anything with a quote that splits a word, an expansion ($, backtick, glob, brace),
    a backslash, a redirect (except /dev/null and 2>&1), a here-doc, a comment, inline interpreter code or an unknown program is
    refused. Used while the lead is frozen.
  * `new_work_denial` / `protect_denial`: parsed deny logic used while an item is overdue and in every mode for the protected
    paths. They look at the cleaned command (quotes and escapes removed, lower case, `..`/`.`/`//` collapsed, working directory
    tracked through `cd`) and refuse what they cannot analyse (expansions, inline code with file or process access).
"""
from __future__ import annotations

import os
import posixpath
import re
import tempfile

PY_HEADS = re.compile(r"^(?:python[\d.]*|py|pythonw)$")
SHELLS = {"bash", "sh", "zsh", "dash", "ksh", "fish", "pwsh", "powershell", "cmd"}
OTHER_INTERPRETERS = {"node", "perl", "ruby", "php", "deno", "bun"}
SAFE_READ = {"cat", "ls", "grep", "rg", "head", "tail", "wc", "pwd", "echo", "true", "false", "date", "basename", "dirname", "tr"}
SAFE_GIT = {"status", "log", "show", "diff", "fetch", "rev-parse", "merge-base", "ls-files", "ls-remote"}
OK_REDIRECTS = {">/dev/null", "2>/dev/null", "2>&1", "&>/dev/null", ">&2", "1>&2", "1>/dev/null"}
BAD_BARE = set("$`\\*?[]{}<>()!#;|&'\"")
BAD_OPTS = re.compile(r"^(?:--output|--exec|--pre\b|--upload-pack|--receive-pack|--git-dir|--work-tree|-exec|-execdir|-delete|-ok|-fprint|-fls)", re.I)
DANGEROUS_INLINE = re.compile(
    r"shutil|\bos\b|subprocess|\bopen\s*\(|\bwrite|rmtree|unlink|pathlib|runpy|\bexec|\beval|__import__|importlib|\bsystem\b|popen|"
    r"\bfs\b|child_process|\bqx|`", re.I)
WRITEISH = re.compile(
    r"(?:^|[\s;&|(])(?:rm|rmdir|del|erase|mv|move|ren|rename|cp|copy|truncate|shred|unlink|tee|dd|ln|install|touch|chmod|chown|rsync)\b"
    r"|\bsed\s+-\w*i|\bsed\s+--in-place|\bperl\s+-\w*i|\bgit\s+(?:checkout|restore|reset|clean|rm|stash|mv)\b|(?<![0-9&>-])>"
    r"|remove-item|set-content|add-content|out-file|clear-content|move-item|copy-item|new-item|rename-item"
    r"|\bopen\s*\(|write_text|write_bytes|os\.(?:remove|unlink|rename|replace|truncate|makedirs|mkdir)|shutil\.|\brmtree|\bunlink"
    r"|\bpython[\d.]*(?:\.exe)?\s+-c\b|\bnode\s+-e\b|\bperl\s+-e\b|-delete\b|-exec\b|--output|\bsort\s+(?:-\w+\s+)*-o\b|\bsed\b.*\sw\s", re.I)
WORDS_OF_INTEREST = re.compile(r"metrics|events|lead_inbox|freeze|\.claude|lead_unf", re.I)   # not bare .tmp: .tmp/events and .tmp/lead_inbox still match (XAIOS-138)
ENV_NAME = r"(?:lead_inbox_\w*|sdlc_\w*|aios_\w*|claude_project_dir)"
ENV_SET_RE = re.compile(r"\b" + ENV_NAME + r"\b\s*=|\$env:" + ENV_NAME + r"|setenvironmentvariable")   # loose: inline interpreter code only
ENV_WORD_RE = re.compile(r"^" + ENV_NAME + r"(?:=.*)?$", re.I)
ENV_VERBS = {"export", "declare", "typeset", "setenv", "unset", "env", "set"}
REDIRECT_RE = re.compile(r"(?:^|\s)(?:\d?>>?|&>>?)\s*(\S+)")
FREEZE_RE = re.compile(r"aios-lead-freeze|lead_unfreeze|lead-unfreeze|lead_unfr")   # inline interpreter code and opaque writers only


def head_name(tok: str) -> str:
    base = tok.replace("\\", "/").rsplit("/", 1)[-1].lower()
    return base[:-4] if base.endswith(".exe") else base


def split_segments(cmd: str) -> list[str]:
    """Split a shell line on ; & | and newlines outside quotes (2>&1, &> and >& are kept whole)."""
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
        elif ch in ";|\n\r" or (ch == "&" and cmd[i - 1:i] != ">" and cmd[i + 1:i + 2] != ">"):
            segs.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
        i += 1
    segs.append("".join(cur))
    return [x.strip() for x in segs if x.strip()]


def parts_of(seg: str):
    """Tokens as lists of (kind, text), kind b/s/d; None if a quote is not closed."""
    toks, i, n = [], 0, len(seg)
    while i < n:
        if seg[i].isspace():
            i += 1
            continue
        parts = []
        while i < n and not seg[i].isspace():
            c = seg[i]
            if c in "'\"":
                j = seg.find(c, i + 1)
                if j < 0:
                    return None
                parts.append(("s" if c == "'" else "d", seg[i + 1:j]))
                i = j + 1
            else:
                if parts and parts[-1][0] == "b":
                    parts[-1] = ("b", parts[-1][1] + c)
                else:
                    parts.append(("b", c))
                i += 1
        toks.append(parts)
    return toks


def strict_tokens(seg: str):
    """The words of a segment when EVERY word is fully understood, else None."""
    ps = parts_of(seg)
    if ps is None:
        return None
    out = []
    for parts in ps:
        if len(parts) != 1:
            return None                                   # a quote splitting or gluing words
        kind, text = parts[0]
        if kind == "b":
            if text in OK_REDIRECTS:
                out.append(text)
                continue
            body = text[2:] if text.startswith("~/") else text
            if any(c in BAD_BARE for c in body) or "~" in body:
                return None
        elif kind == "d" and any(c in text for c in "$`\\"):
            return None
        out.append(text)
    return out


def has_expansion(seg: str) -> bool:
    """$, backtick (also inside double quotes), glob and brace characters or a (sub)shell outside quotes."""
    q = None
    for c in seg:
        if q:
            if c == q:
                q = None
            elif q == '"' and c in "$`":
                return True
            continue
        if c in "'\"":
            q = c
        elif c in "$`*?[{(<":
            return True
    return False


def clean_variants(text: str) -> list[str]:
    t = text.lower().replace("'", "").replace('"', "")
    return [t.replace("\\", "/"), t.replace("\\", "")]


def norm_token(tok: str) -> str:
    t = tok.replace("\\", "/")
    if "/" in t:
        lead = "/" if t.startswith("/") else ""
        t = lead + posixpath.normpath(t).lstrip("/") if t not in ("/",) else t
    return t


def drive_fix(p: str) -> str:
    m = re.match(r"^/([A-Za-z])(/|$)", p)
    return (m.group(1).upper() + ":/" + p[3:]) if (m and os.name == "nt") else p


def resolve(tok: str, cwd: str) -> str:
    p = drive_fix(os.path.expanduser(tok.replace("\\", "/")))
    return os.path.normcase(os.path.realpath(os.path.join(cwd, p)))


def under(path: str, base: str) -> bool:
    base = base.rstrip("/\\")
    return path == base or path.startswith(base + os.sep) or path.startswith(base + "/")


JIRA_SUBS = {"get", "search", "comment", "transition", "whoami"}


def test_jira_override() -> str | None:
    """Test-only: an explicit fixture jira script, honoured ONLY when a second variable marks a test run AND the file lies under the
    system temp directory. A real lead session never sets these (its environment is fixed at launch); the repository is never allowed."""
    ov = os.environ.get("LEAD_INBOX_TEST_JIRA")
    if not ov or os.environ.get("LEAD_INBOX_TEST_RUN") != "1":
        return None
    real = os.path.normcase(os.path.realpath(ov))
    return real if under(real, os.path.normcase(os.path.realpath(tempfile.gettempdir()))) else None


def allowed_scripts(project: str, home: str) -> dict:
    """The ONLY files that may run while frozen, each resolved: four tracked repo scripts and the jira-skill script (nothing in the repo
    for jira: scripts/jira.py does not exist on main and a lead could create it)."""
    sd = os.path.join(project, "scripts")
    m = {}
    for name, subs in (("claim.py", {"reap", "release", "heartbeat", "list"}), ("emit_event.py", None), ("gate_decision.py", None), ("lead_inbox.py", None)):
        m[os.path.normcase(os.path.realpath(os.path.join(sd, name)))] = subs
    m[os.path.normcase(os.path.realpath(os.path.join(home, ".ai-skills", "jira", "scripts", "jira.py")))] = JIRA_SUBS
    ov = test_jira_override()
    if ov:
        m[ov] = JIRA_SUBS
    return m


def allowed_inbox(cmd: str, cwd: str, project: str, home: str) -> bool:
    """True only when every segment is a fully understood inbox-handling or read-only command."""
    scripts = allowed_scripts(project, home)
    segs = split_segments(cmd)
    if not segs:
        return False
    for seg in segs:
        toks = strict_tokens(seg)
        if not toks:
            return False
        head, args = head_name(toks[0]), toks[1:]
        if re.fullmatch(r"[A-Za-z_]\w*=.*", toks[0]):
            return False                                  # env assignments (PYTHONPATH tricks) are not inbox handling
        if head == "cd":
            if len(args) != 1 or args[0].startswith("-"):
                return False
            cwd = resolve(args[0], cwd)
            continue
        args = [a for a in args if a not in OK_REDIRECTS]
        if toks[0].lower() in SAFE_READ:
            if any(BAD_OPTS.match(a) for a in args):
                return False
            continue
        if toks[0].lower() in ("git", "git.exe"):
            if not args or args[0] not in SAFE_GIT:
                return False
            if any(BAD_OPTS.match(a) or a == "-o" or a.startswith(("-c", "-C")) for a in args[1:]):
                return False
            continue
        if PY_HEADS.match(toks[0].lower()) or toks[0].lower() in ("py", "python.exe", "python3.exe", "py.exe"):
            if not args or args[0].startswith("-"):
                return False
            key = resolve(args[0], cwd)
            if key not in scripts:
                return False
            subs = scripts[key]
            if subs is not None and (len(args) < 2 or args[1] not in subs):
                return False
            if any(BAD_OPTS.match(a) for a in args[1:]):
                return False
            continue
        return False
    return True


def segment_info(seg: str):
    """(cleaned variants, head name, opaque?, words of the first variant) for deny-side analysis."""
    vs = clean_variants(seg)
    words = vs[0].split()
    while words and re.fullmatch(r"[a-z_]\w*=\S*", words[0]):
        words = words[1:]
    head = head_name(words[0]) if words else ""
    return vs, head, has_expansion(seg), words


LAUNDERS = {"xargs", "parallel"}
NAMES_NEW_WORK = re.compile(r"merge_pr|claim\.py.*acquire|acquire.*claim\.py")
WRAPPERS = {"env", "nohup", "time", "command", "exec", "sudo", "start", "call", "builtin", "nice", "timeout", "stdbuf"}


def program_words(words: list[str]) -> list[str]:
    """The words from the program position on: leading NAME=value assignments and wrapper commands (env, nohup, time ...) are skipped."""
    ws = list(words)
    while True:
        while ws and re.fullmatch(r"[a-z_]\w*=\S*", ws[0]):
            ws = ws[1:]
        if ws and head_name(ws[0]) in WRAPPERS:
            ws = ws[1:]
            while ws and ws[0].startswith("-"):
                ws = ws[1:]
            continue
        return ws


def script_stem(w: str) -> str:
    """`scripts/Merge_PR.py.`, `merge_pr.py:stream`, `scripts.merge_pr`, `merge_pr.exe` all reduce to `merge_pr`."""
    base = w.replace("\\", "/").rsplit("/", 1)[-1].lower()
    base = base.split(":", 1)[0].rstrip(". ")
    for ext in (".py", ".exe", ".pyw"):
        if base.endswith(ext):
            base = base[: -len(ext)]
    return base.rsplit(".", 1)[-1]


def executes(words: list[str], stem: str) -> bool:
    """True when the segment RUNS <stem>.py: it is the program (`scripts/<stem>.py`) or the first script/module after an interpreter,
    possibly behind env/nohup/time. A word that merely mentions the name (grep, git log -- path, pytest test_<stem>.py) is not an execution."""
    ws = program_words(words)
    if not ws:
        return False
    if script_stem(ws[0]) == stem:
        return True
    h = head_name(ws[0])
    if PY_HEADS.match(h) or h in SHELLS or h in OTHER_INTERPRETERS:
        rest = ws[1:]
        for k, w in enumerate(rest):
            if w == "-m" and k + 1 < len(rest):
                return script_stem(rest[k + 1]) == stem
            if not w.startswith("-"):
                return script_stem(w) == stem
    return False


def executes_any(vs: list[str], stem: str) -> list[str] | None:
    """The program words of the first spelling (quotes removed, backslash as / or dropped) in which the segment runs <stem>.py, else None."""
    for v in vs:
        ws = program_words(v.split())
        if executes(ws, stem):
            return ws
    return None


def env_assignment(seg: str) -> bool:
    """True when the segment really SETS one of the protected variables: a leading NAME=value, a NAME word after export/env/set/...,
    or a $env:NAME word. Prose inside a quoted argument is not an assignment."""
    ps = parts_of(seg)
    if ps is None:
        return bool(ENV_SET_RE.search(seg.lower()))
    words = ["".join(t for _, t in parts) for parts in ps]
    i = 0
    while i < len(words) and re.match(r"^[A-Za-z_]\w*=", words[i]):
        if ENV_WORD_RE.match(words[i]):
            return True
        i += 1
    if i < len(words) and (PY_HEADS.match(head_name(words[i])) or head_name(words[i]) in SHELLS | OTHER_INTERPRETERS) and any(
            w in ("-c", "-e", "-command", "/c", "-encodedcommand") for w in words[i + 1:]) and ENV_SET_RE.search(seg.lower()):
        return True                                       # inline interpreter code: the loose pattern, the code cannot be parsed here
    if i < len(words) and words[i].lower() in ENV_VERBS and any(ENV_WORD_RE.match(w) for w in words[i + 1:]):
        return True
    return any(parts[0][0] == "b" and re.match(r"^\$env:" + ENV_NAME, parts[0][1], re.I) for parts in ps)


def marker_touch(seg: str, vs: list[str], head: str, words: list[str], opaque: bool, writeish: bool, cwd: str, project: str, freeze_dir: str) -> bool:
    """The release marker rule: a path word that resolves into the freeze or ledger directory, running lead_unfreeze.py, or code that
    cannot be audited (inline interpreter, opaque writer) that names them. Free text (a commit message, a Jira comment, a Write content)
    and READING the script do not match."""
    if executes_any(vs, "lead_unfreeze"):
        return True
    fz = os.path.normcase(os.path.realpath(freeze_dir))
    for w in words[1:]:
        for cand in {w, w.split("=", 1)[-1], w.lstrip("<>&0123456789")}:
            if cand and ("/" in cand or "\\" in cand or cand.startswith("~")) and (under(resolve(cand, cwd), fz) or under(resolve(cand, cwd), fz + "-ledger")):
                return True
    for v in vs:                                          # the other spelling of the same words (backslashes dropped instead of turned into /)
        if any("aios-lead-freeze" in w and ("/" in w or w.startswith("~")) for w in v.split()):
            return True
    inline = (PY_HEADS.match(head) or head in SHELLS or head in OTHER_INTERPRETERS) and any(
        w in ("-c", "-e", "-command", "/c", "-encodedcommand") or (w.startswith("-") and not w.startswith("--") and w.endswith("c") and len(w) <= 3)
        for w in words[1:])
    redirects = [t for t in REDIRECT_RE.findall(vs[0]) if not t.startswith("&") and t != "/dev/null"]
    writer = writeish or bool(redirects) or head not in SAFE_READ | {"git", "gh"}
    if inline and any(FREEZE_RE.search(v) for v in vs):
        return True
    if opaque and writer:                                  # an expansion can build any name: a path-like word that points at the marker area
        return any(re.search(r"freeze|lead_unf|\.claude", w) and ("/" in w or "\\" in w) for v in vs for w in v.split())
    return False


def git_subcommand(words: list[str]):
    i = 1
    while i < len(words):
        w = words[i]
        if w in ("-c", "-C", "--git-dir", "--work-tree", "--namespace", "--exec-path"):
            i += 2
            continue
        if w.startswith("-"):
            i += 1
            continue
        return w, words[i + 1:]
    return None, []


def push_is_exempt(rest: list[str]) -> bool:
    """`git push` is exempt only when every pushed ref is exactly hk/<x> or claim/<x> (parsed refspecs, not a substring)."""
    pos = [w for w in rest if not w.startswith("-")]
    if any(w in ("--all", "--mirror", "--tags", "--follow-tags") for w in rest) or len(pos) < 2:
        return False
    for ref in pos[1:]:
        dst = ref.lstrip("+").split(":")[-1]
        dst = dst[len("refs/heads/"):] if dst.startswith("refs/heads/") else dst
        if not re.fullmatch(r"(?:hk|claim)/[^\s/][^\s]*", dst):
            return False
    return True


def new_work_denial(cmd: str, cwd: str, project: str) -> str | None:
    """What the overdue rule forbids: merge, claim acquire, PR creation, story push, developer/tester work started through a shell."""
    tmp = os.path.normcase(os.path.realpath(os.path.join(project, ".tmp")))
    segs = split_segments(cmd)
    # a program name piped into xargs/parallel is run by them: the other segments of such a line count as mentions
    laundered = [v for sg in segs for v in clean_variants(sg)] if any(segment_info(sg)[1] in LAUNDERS for sg in segs) else []
    for seg in segs:
        vs, head, opaque, words = segment_info(seg)
        if re.match(r"^cd$", head) and len(words) > 1:
            cwd = resolve(words[1], cwd)
            continue
        if opaque and head not in SAFE_READ and head != "cd" and words:
            return "a command with shell expansion or a glob that cannot be analysed (%s)" % head
        text = vs[0]
        if any(NAMES_NEW_WORK.search(c) for c in laundered):
            return "merge_pr.py or claim.py acquire handed to xargs/parallel"
        if executes_any(vs, "merge_pr"):
            return "merge_pr.py"
        if any("acquire" in ws[1:] for v in vs if (ws := program_words(v.split())) and executes(ws, "claim")):
            return "claim.py acquire (new work)"
        if head == "gh":
            if "pr" in words and "create" in words:
                return "gh pr create"
            if "api" in words and any("pulls" in w for w in words) and not re.search(r"(?:-x|--method)\s+get\b", text):
                return "a pull request created through gh api"
        if head == "git":
            sub, rest = git_subcommand(words)
            if sub == "push" and not push_is_exempt(rest):
                return "git push of anything but hk/ or claim/ branches"
        if PY_HEADS.match(head) or head in SHELLS or head in OTHER_INTERPRETERS:
            inline = any(w in ("-c", "-e", "-command", "/c", "-encodedcommand") or (w.startswith("-") and not w.startswith("--") and w.endswith("c") and len(w) <= 3)
                         for w in words[1:])
            if inline and (head in SHELLS or DANGEROUS_INLINE.search(text)):
                return "inline interpreter code that cannot be audited (%s)" % head
            script = next((w for w in words[1:] if not w.startswith("-")), None)
            if script and under(resolve(script, cwd), tmp):
                return "running a script from .tmp/"
    return None


def protected_dirs(project: str, freeze_dir: str) -> list[str]:
    ds = [os.path.join(project, "metrics", "events"), os.path.join(project, ".tmp", "events"), os.path.join(project, ".tmp", "lead_inbox"), freeze_dir,
          freeze_dir.rstrip("/\\") + "-ledger"]
    return [os.path.normcase(os.path.realpath(d)) for d in ds]


CODE_SCRIPTS = ("lead_inbox.py", "lead_unfreeze.py", "claim.py", "emit_event.py", "gate_decision.py", "jira.py")
CODE_HOOKS = ("lead_inbox_hook.py", "lead_inbox_shell.py")


def code_files(project: str) -> list[str]:
    """The mechanism of the main checkout (scripts the frozen lead may run, the hook itself). jira.py is listed so it cannot be created."""
    fs = [os.path.join(project, "scripts", n) for n in CODE_SCRIPTS] + [os.path.join(project, ".claude", "hooks", n) for n in CODE_HOOKS]
    return [os.path.normcase(os.path.realpath(f)) for f in fs]


NORM_PROTECTED = ("metrics/events", ".tmp/events", ".tmp/lead_inbox", ".claude/aios-lead-freeze")


def path_protected(path: str, cwd: str, project: str, freeze_dir: str, main_session: bool) -> str | None:
    """Reason when `path` (any spelling: .., ./, //, backslashes, case, symlink) is a protected record, marker or mechanism file."""
    lit = "/" + posixpath.normpath(path.replace("\\", "/").lower()) + "/"
    real = resolve(path, cwd)
    if any("/" + d + "/" in lit for d in NORM_PROTECTED) or any(under(real, d) for d in protected_dirs(project, freeze_dir)):
        return "marker" if ("/.claude/aios-lead-freeze/" in lit or under(real, os.path.normcase(os.path.realpath(freeze_dir)))) else "record"
    # the main checkout's mechanism files: nobody edits them there (a subagent works in a worktree, a different path); the lead's main
    # session may not touch a file of that name anywhere
    if real in code_files(project) or (main_session and any("/" + n + "/" in lit for n in CODE_SCRIPTS + CODE_HOOKS)):
        return "mechanism"
    return None


HEREDOC_RE = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_]\w*)\2")
DATA_SINKS = {"cat", "gh", "tee"}


def data_sink_line(line: str) -> bool:
    """True when every program on the line that starts a here-doc only takes the body as data: cat, gh, tee, `git commit`, or the
    jira-skill script run by python. An interpreter, a shell, eval/source, xargs or anything unknown keeps the body as code."""
    for seg in split_segments(line):
        ws = program_words(clean_variants(seg)[0].split())
        if not ws:
            continue
        head = head_name(ws[0])
        if head in DATA_SINKS or (head == "git" and git_subcommand(ws)[0] == "commit"):
            continue
        if PY_HEADS.match(head) and len(ws) > 1 and script_stem(ws[1]) == "jira" and not ws[1].startswith("-"):
            continue
        return False
    return True


def strip_data_heredocs(cmd: str) -> str:
    """Drop the body of a here-doc whose consumer only takes data (a Jira comment, a commit message, a file written with cat > f):
    prose that mentions lead_miss or events is not a command (XAIOS-138). Bodies fed to anything else stay and are analysed."""
    lines, out, i = cmd.split("\n"), [], 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        m = HEREDOC_RE.search(line)
        i += 1
        if not m or not data_sink_line(line[:m.start()] + line[m.end():]):
            continue
        end = m.group(3)
        j = i
        while j < len(lines) and (lines[j].lstrip("\t") if m.group(1) else lines[j]) != end:
            j += 1
        if j >= len(lines):
            continue                                       # unterminated: keep everything for analysis
        i = j + 1                                          # body and terminator dropped
    return "\n".join(out)


def protect_denial(cmd: str, cwd: str, project: str, freeze_dir: str, main_session: bool) -> str | None:
    """Reason when a Bash command touches the release marker/script, or deletes/rewrites the lead_miss record, state or mechanism."""
    cmd = strip_data_heredocs(cmd)
    for seg in split_segments(cmd):
        if env_assignment(seg):
            return "env"
    for seg in split_segments(cmd):
        vs, head, opaque, words = segment_info(seg)
        if head == "cd" and len(words) > 1:
            cwd = resolve(words[1], cwd)
            continue
        text = vs[0]
        if marker_touch(seg, vs, head, words, opaque, bool(WRITEISH.search(REDIRECT_RE.sub(" ", text))), cwd, project, freeze_dir):
            return "marker"
        targets = REDIRECT_RE.findall(text)             # `> file` targets are checked as paths; the redirect itself is not "a write verb"
        text = REDIRECT_RE.sub(" ", text)
        writeish = bool(WRITEISH.search(text))
        for tgt in targets:
            why = path_protected(tgt, cwd, project, freeze_dir, main_session) if not tgt.startswith("&") else None
            if why:
                return why
        if not writeish:
            continue
        if opaque and WORDS_OF_INTEREST.search(text):
            return "record"
        inline = PY_HEADS.match(head) or head in SHELLS or head in OTHER_INTERPRETERS
        if inline and WORDS_OF_INTEREST.search(text):
            return "record"
        for w in words[1:]:
            for cand in {w, w.split("=", 1)[-1], w.lstrip("<>&0123456789")}:
                if not cand or cand.startswith("-") and "/" not in cand:
                    continue
                why = path_protected(cand, cwd, project, freeze_dir, main_session)
                if why:
                    return why
    return None
