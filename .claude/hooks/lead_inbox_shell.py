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
WORDS_OF_INTEREST = re.compile(r"metrics|events|lead_inbox|\.tmp|freeze|\.claude|lead_unf", re.I)
ENV_NAME = r"(?:lead_inbox_\w*|sdlc_\w*|aios_\w*|claude_project_dir)"
ENV_SET_RE = re.compile(r"\b" + ENV_NAME + r"\b\s*=|\$env:" + ENV_NAME + r"|setenvironmentvariable|\b(?:export|declare|typeset|setenv|unset|env|set)\b.*\b" + ENV_NAME + r"\b")
REDIRECT_RE = re.compile(r"(?:^|\s)(?:\d?>>?|&>>?)\s*(\S+)")
FREEZE_RE = re.compile(r"aios-lead|lead[-_]freeze|lead_unf|unfreeze|lead_unfr")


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
        redirs = [a for a in args if a in OK_REDIRECTS]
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
            _ = redirs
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
    for seg in split_segments(cmd):
        vs, head, opaque, words = segment_info(seg)
        if re.match(r"^cd$", head) and len(words) > 1:
            cwd = resolve(words[1], cwd)
            continue
        if opaque and head not in SAFE_READ and head != "cd" and words:
            return "a command with shell expansion or a glob that cannot be analysed (%s)" % head
        text = vs[0]
        if any(re.search(r"merge_pr", v) for v in vs):
            return "merge_pr.py"
        if any(re.search(r"claim\.py", v) and re.search(r"\bacquire\b", v) for v in vs):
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


def protect_denial(cmd: str, cwd: str, project: str, freeze_dir: str, main_session: bool) -> str | None:
    """Reason when a Bash command touches the release marker/script, or deletes/rewrites the lead_miss record, state or mechanism."""
    for v in clean_variants(cmd):
        if FREEZE_RE.search(v):
            return "marker"
        if ENV_SET_RE.search(v):
            return "env"
    for seg in split_segments(cmd):
        vs, head, opaque, words = segment_info(seg)
        if head == "cd" and len(words) > 1:
            cwd = resolve(words[1], cwd)
            continue
        if opaque and any(re.search(r"freeze|lead_unf|\.claude", v) for v in vs):
            return "marker"
        text = vs[0]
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
