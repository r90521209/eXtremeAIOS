#!/usr/bin/env python3
"""housekeeping.py -- flush buffered metrics events (and other housekeeping files) through a PR, safely (framework v3).

  python scripts/housekeeping.py flush --machine m1 --session orch-20261127-ab12 [--add docs/session-report-X.md ...]

What it does, in an ISOLATED git worktree (.tmp/hk-<machine>) so it can never touch the shared checkout, whatever
branch that happens to be on (this removes the v2 failure class "metrics commit landed on the story branch"):
  1. fetch; (re)create branch  hk/<machine>-<session>  from origin/main when absent / already merged, else merge main into it
     (conflicts in metrics/events/*.jsonl keep the lines of both sides; any other conflict: exit 1, nothing pushed);
  2. append buffered lines  .tmp/events/*.jsonl  to  metrics/events/<name>.jsonl  (skips lines already present);
     copy any --add files (paths relative to the repo root) from the shared checkout;
  3. GUARD: every file changed vs origin/main must match the housekeeping allowlist, every line of a changed
     metrics/events/*.jsonl must be a JSON object, and no other changed file may hold a conflict marker;
     otherwise nothing is committed or pushed and the buffer is kept;
  4. commit; if the branch then has the same content as origin/main, stop here (already in main, no PR);
  5. push (plain push, never force), open a PR if none is open for the branch (skip with --no-pr);
  6. empty the buffer only once a PR is known to exist (or the content is already in main, or --no-pr after the push).
     If the PR cannot be looked up or opened, the branch stays pushed and the buffer is kept: rerun the same command.
     A buffer file that changed since its lines were copied is left for the next flush, which skips the lines already present.
Merging such a PR is the lead's job and is allowed without a human gate only under CLAUDE.md rule 4c.

GitHub is reached through the REST API only (`gh api`): Claude Code cloud sessions refuse GraphQL, which `gh pr` uses.
Override for tests: $SDLC_GH_CMD.

Exit: 0 ok / nothing to do, 1 error, 2 guard refused (a path outside the allowlist, or a bad line), 3 push rejected,
      4 branch pushed but no PR.
"""
import argparse, json, os, re, shlex, shutil, subprocess, sys

ALLOW = [r"^metrics/", r"^docs/PRD\.md$", r"^docs/design/[^/]+\.(md|html)$", r"^docs/session-report-[^/]+\.md$"]
EVENT_LOG = re.compile(r"metrics/events/[^/]+\.jsonl")
MARKER = re.compile(r"<{7}|={7}|>{7}|\|{7}")    # no JSON line starts like this


def die(msg, code=1, **kw):
    print(json.dumps(dict(ok=False, error=msg, **kw), ensure_ascii=False))
    sys.exit(code)


def git(cwd, *args, check=True):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        die("git %s failed: %s" % (" ".join(args[:2]), (r.stderr or r.stdout).strip()))
    return r


def identity(repo, machine):
    """git options giving the commits made here an author, whether or not git has one configured."""
    email = git(repo, "config", "user.email", check=False).stdout.strip() or "agent@sdlc.invalid"
    return ["-c", "user.name=sdlc-agent-" + machine, "-c", "user.email=" + email]


def blob_lines(wt, stage, path):
    """(bytes, lines) of one side of an unmerged event log; empty when that side does not have the file.

    Conflict markers committed earlier are left out of the lines: keeping both sides must not bring them back.
    """
    r = subprocess.run(["git", "-C", wt, "show", ":%d:%s" % (stage, path)], capture_output=True)
    raw = r.stdout if r.returncode == 0 else b""
    return raw, [ln.rstrip("\r") for ln in raw.decode("utf-8").split("\n") if ln.strip() and not MARKER.match(ln)]


def bad_lines(wt, files):
    """["file:line: text", ...] that must not be sent: not a JSON object in an event log, a conflict marker in any other file."""
    found = []
    for path in files:
        full = os.path.join(wt, path)
        if not os.path.isfile(full):    # deleted
            continue
        with open(full, "rb") as f:
            lines = f.read().split(b"\n")
        for n, ln in enumerate(lines, 1):
            if EVENT_LOG.fullmatch(path):
                try:
                    ok = not ln.strip() or isinstance(json.loads(ln.decode("utf-8")), dict)
                except ValueError:
                    ok = False
            else:
                ok = not ln.startswith((b"<<<<<<< ", b">>>>>>> "))    # "=======" alone is a heading underline in Markdown
            if not ok:
                found.append("%s:%d: %s" % (path, n, ln.decode("utf-8", "replace").strip()[:60]))
    return found


def merge_base(wt, base, branch, ident):
    """Merge base into the open branch. Only append-only event logs are resolved here; anything else stops the flush."""
    m = git(wt, *ident, "merge", "-q", "--no-edit", base, check=False)
    if m.returncode == 0:
        return
    unmerged = git(wt, "diff", "--name-only", "--diff-filter=U").stdout.splitlines()
    others = [f for f in unmerged if not EVENT_LOG.fullmatch(f)]
    if not unmerged or others:
        git(wt, "merge", "--abort", check=False)
        die("cannot merge %s into %s: %s. Nothing was pushed and the buffer is kept. Merge %s into %s by hand, push it, then rerun."
            % (base, branch, "conflicts in " + ", ".join(others) if others else (m.stderr or m.stdout).strip()[:300], base, branch), files=others)
    for path in unmerged:
        raw, theirs = blob_lines(wt, 3, path)    # base's side
        extra = [ln for ln in blob_lines(wt, 2, path)[1] if ln not in set(theirs)]
        if extra:
            raw = ("\n".join(theirs + extra) + "\n").encode("utf-8")
        with open(os.path.join(wt, path), "wb") as f:
            f.write(raw)
        git(wt, "add", "--", path)
    git(wt, *ident, "commit", "-q", "--no-edit")


def clear_buffers(buf, copied):
    """Remove each buffer file whose content is still the text that was copied ({file name: text})."""
    for name, text in copied.items():
        path = os.path.join(buf, name)
        with open(path, encoding="utf-8") as f:
            unchanged = f.read() == text
        if unchanged:
            os.remove(path)


def gh_api(repo, *args):
    """`gh api` -> parsed JSON; raises RuntimeError with the reason when the call or its answer is unusable."""
    argv = shlex.split(os.environ.get("SDLC_GH_CMD") or "gh", posix=True) + ["api", *args]
    try:
        r = subprocess.run(argv, capture_output=True, text=True, cwd=repo, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            raise RuntimeError((r.stderr or r.stdout).strip()[:300] or "gh exited %d" % r.returncode)
        return json.loads(r.stdout)
    except (OSError, ValueError) as e:
        raise RuntimeError(str(e)[:300])


def open_pr(repo, branch, base, agent):
    """URL of the open PR of this branch, creating it only after a successful lookup found none."""
    path = "repos/{owner}/{repo}/pulls"    # gh api fills owner/repo from the git remote of cwd
    found = gh_api(repo, "%s?state=open&head={owner}:%s&base=%s" % (path, branch, base))
    try:
        if found:
            return found[0]["html_url"]
        return gh_api(repo, "-X", "POST", path,
                      "-f", "title=chore(metrics): housekeeping " + agent, "-f", "head=" + branch, "-f", "base=" + base,
                      "-f", "body=Housekeeping only (metrics events / allowlisted docs). Self-merge per CLAUDE.md rule 4c.\n\nAgent-Id: " + agent)["html_url"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError("unexpected answer from gh api")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("action", choices=["flush"])
    p.add_argument("--repo", default=".")
    p.add_argument("--remote", default="origin")
    p.add_argument("--base", default="main")
    p.add_argument("--machine", required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--add", action="append", default=[], help="extra file (repo-relative) to include")
    p.add_argument("--message")
    p.add_argument("--no-pr", action="store_true")
    p.add_argument("--allow", action="append", help="extra allowlist regex (default: metrics/, docs/PRD.md, docs/design/*.{md,html}, docs/session-report-*.md)")
    a = p.parse_args()
    for v in (a.machine, a.session):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", v):
            die("bad machine/session id %r" % v)
    repo = os.path.abspath(a.repo)
    allow = [re.compile(x) for x in ALLOW + (a.allow or [])]
    buf = os.path.join(repo, ".tmp", "events")
    bufs = sorted(f for f in os.listdir(buf) if f.endswith(".jsonl")) if os.path.isdir(buf) else []
    bufs = [f for f in bufs if os.path.getsize(os.path.join(buf, f)) > 0]
    if not bufs and not a.add:
        print(json.dumps({"ok": True, "action": "nothing-to-flush"}))
        return

    branch = "hk/%s-%s" % (a.machine, a.session)
    wt = os.path.join(repo, ".tmp", "hk-" + a.machine)
    r = git(repo, "fetch", "-q", a.remote, a.base, check=False)
    if r.returncode != 0:
        die("cannot fetch %s/%s: %s" % (a.remote, a.base, r.stderr.strip()))
    base = "%s/%s" % (a.remote, a.base)
    git(repo, "fetch", "-q", a.remote, "+refs/heads/%s:refs/remotes/%s/%s" % (branch, a.remote, branch), check=False)
    remote_branch = "%s/%s" % (a.remote, branch)
    have_remote = git(repo, "rev-parse", "--verify", "-q", "refs/remotes/" + remote_branch, check=False).returncode == 0
    # continue the open branch only if it exists remotely and is NOT yet merged into base; otherwise start fresh from base
    fresh = (not have_remote) or git(repo, "merge-base", "--is-ancestor", "refs/remotes/" + remote_branch, base, check=False).returncode == 0
    if os.path.isdir(wt):
        git(repo, "worktree", "remove", "--force", wt, check=False)
        shutil.rmtree(wt, ignore_errors=True)
    git(repo, "worktree", "prune", check=False)
    git(repo, "worktree", "add", "-q", "-B", branch, wt, base if fresh else "refs/remotes/" + remote_branch)
    ident = identity(repo, a.machine)
    if not fresh:
        merge_base(wt, base, branch, ident)       # keep an open branch current with main

    added, copied = [], {}
    for name in bufs:
        dst = os.path.join(wt, "metrics", "events", name)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        # split("\n"), not splitlines(): an event may hold U+2028 or U+0085 inside a value
        have = set(open(dst, encoding="utf-8").read().split("\n")) if os.path.exists(dst) else set()
        with open(os.path.join(buf, name), encoding="utf-8") as f:
            copied[name] = f.read()
        new = [ln for ln in copied[name].split("\n") if ln.strip() and ln not in have]
        if new:
            with open(dst, "a", encoding="utf-8", newline="\n") as f:
                if os.path.exists(dst) and os.path.getsize(dst) > 0 and not open(dst, encoding="utf-8").read().endswith("\n"):
                    f.write("\n")
                f.write("\n".join(new) + "\n")
            added.append("metrics/events/" + name)
    for rel in a.add:
        src = os.path.join(repo, rel)
        if not os.path.isfile(src):
            die("--add file not found: " + rel)
        os.makedirs(os.path.dirname(os.path.join(wt, rel)) or wt, exist_ok=True)
        shutil.copyfile(src, os.path.join(wt, rel))
        added.append(rel)
    git(wt, "add", "-A")
    changed = [x for x in git(wt, "diff", "--cached", "--name-only").stdout.splitlines() if x]
    since_base = [x for x in git(wt, "diff", "--name-only", base + "...HEAD").stdout.splitlines() if x]
    sent = sorted(set(changed + since_base))
    bad = [f for f in sent if not any(rx.search(f) for rx in allow)]
    if bad:
        git(wt, "reset", "-q", "--hard", "HEAD", check=False)
        die("housekeeping guard refused: files outside the allowlist: %s" % ", ".join(bad), 2, files=bad)
    bad = bad_lines(wt, sent)
    if bad:
        git(wt, "reset", "-q", "--hard", "HEAD", check=False)
        die("housekeeping guard refused: conflict markers or lines that are not JSON events: %s. Nothing was pushed and the buffer "
            "is kept. Correct them where they come from (.tmp/events, the --add file, the branch %s or %s), then rerun."
            % ("; ".join(bad[:20]), branch, a.base), 2, lines=bad)
    if changed:
        git(wt, *ident, "commit", "-q", "-m", a.message or "chore(metrics): events from %s/%s" % (a.machine, a.session))
    if git(wt, "diff", "--quiet", base, "HEAD", check=False).returncode == 0:    # e.g. our PR was already merged
        clear_buffers(buf, copied)
        print(json.dumps({"ok": True, "action": "already-in-main"}))
        return
    pr = git(wt, "push", "-q", a.remote, "HEAD:refs/heads/" + branch, check=False)
    if pr.returncode != 0:
        die("push rejected (buffer kept): " + pr.stderr.strip(), 3)
    url = None
    if not a.no_pr:
        try:
            url = open_pr(repo, branch, a.base, "%s/%s" % (a.machine, a.session))
        except RuntimeError as e:
            die("branch %s is pushed but there is no PR: %s. The buffer is kept; rerun the same command to open the PR." % (branch, e),
                4, action="pushed-no-pr", branch=branch)
    clear_buffers(buf, copied)
    print(json.dumps({"ok": True, "action": "flushed", "branch": branch, "files": added, "pr": url}))


if __name__ == "__main__":
    main()
