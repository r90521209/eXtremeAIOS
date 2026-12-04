#!/usr/bin/env python3
"""housekeeping.py -- flush buffered metrics events (and other housekeeping files) through a PR, safely (framework v3).

  python scripts/housekeeping.py flush --machine m1 --session orch-20261127-ab12 [--add docs/session-report-X.md ...]

What it does, in an ISOLATED git worktree (.tmp/hk-<machine>) so it can never touch the shared checkout, whatever
branch that happens to be on (this removes the v2 failure class "metrics commit landed on the story branch"):
  1. fetch; (re)create branch  hk/<machine>-<session>  from origin/main when absent / already merged;
  2. append buffered lines  .tmp/events/*.jsonl  to  metrics/events/<name>.jsonl  (skips lines already present);
     copy any --add files (paths relative to the repo root) from the shared checkout;
  3. GUARD: every file changed vs origin/main must match the housekeeping allowlist, otherwise nothing is pushed;
  4. commit, push (plain push, never force), open a PR if none is open for the branch (skip with --no-pr);
  5. empty the buffer only after a successful push.
Merging such a PR is the lead's job and is allowed without a human gate only under CLAUDE.md rule 4c.

Exit: 0 ok / nothing to do, 1 error, 2 guard refused (a path outside the allowlist), 3 push rejected.
"""
import argparse, json, os, re, shutil, subprocess, sys

ALLOW = [r"^metrics/", r"^docs/PRD\.md$", r"^docs/design/[^/]+\.(md|html)$", r"^docs/session-report-[^/]+\.md$"]


def die(msg, code=1, **kw):
    print(json.dumps(dict(ok=False, error=msg, **kw), ensure_ascii=False))
    sys.exit(code)


def git(cwd, *args, check=True):
    r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        die("git %s failed: %s" % (" ".join(args[:2]), (r.stderr or r.stdout).strip()))
    return r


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
    if not fresh:
        git(wt, "merge", "-q", "--no-edit", base, check=False)       # keep an open branch current with main

    added = []
    for name in bufs:
        dst = os.path.join(wt, "metrics", "events", name)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        have = set(open(dst, encoding="utf-8").read().splitlines()) if os.path.exists(dst) else set()
        new = [ln for ln in open(os.path.join(buf, name), encoding="utf-8").read().splitlines() if ln.strip() and ln not in have]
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
    bad = [f for f in sorted(set(changed + since_base)) if not any(rx.search(f) for rx in allow)]
    if bad:
        git(wt, "reset", "-q", "--hard", "HEAD", check=False)
        die("housekeeping guard refused: files outside the allowlist: %s" % ", ".join(bad), 2, files=bad)
    if changed:
        env_name = "sdlc-agent-" + a.machine
        git(wt, "-c", "user.name=" + env_name, "-c", "user.email=" + (git(repo, "config", "user.email", check=False).stdout.strip() or "agent@sdlc.invalid"),
            "commit", "-q", "-m", a.message or "chore(metrics): events from %s/%s" % (a.machine, a.session))
    ahead = int(git(wt, "rev-list", "--count", base + "..HEAD").stdout.strip() or 0)
    if ahead == 0:
        for name in bufs:
            open(os.path.join(buf, name), "w").close()
        print(json.dumps({"ok": True, "action": "already-in-main"}))
        return
    pr = git(wt, "push", "-q", a.remote, "HEAD:refs/heads/" + branch, check=False)
    if pr.returncode != 0:
        die("push rejected (buffer kept): " + pr.stderr.strip(), 3)
    for name in bufs:
        os.remove(os.path.join(buf, name))
    url = None
    if not a.no_pr:
        gh = (os.environ.get("SDLC_GH_CMD") or "gh").split()
        ex = subprocess.run(gh + ["pr", "list", "--head", branch, "--state", "open", "--json", "url", "--jq", ".[0].url"],
                            capture_output=True, text=True, cwd=repo)
        url = ex.stdout.strip() or None
        if not url:
            cr = subprocess.run(gh + ["pr", "create", "--base", a.base, "--head", branch, "--title",
                                      "chore(metrics): housekeeping %s/%s" % (a.machine, a.session), "--body",
                                      "Housekeeping only (metrics events / allowlisted docs). Self-merge per CLAUDE.md rule 4c.\n\n"
                                      "Agent-Id: %s/%s" % (a.machine, a.session)],
                                capture_output=True, text=True, cwd=repo)
            url = cr.stdout.strip().splitlines()[-1] if cr.returncode == 0 and cr.stdout.strip() else None
            if not url:
                print(json.dumps({"ok": True, "action": "pushed-no-pr", "branch": branch, "warning": cr.stderr.strip()}))
                return
    print(json.dumps({"ok": True, "action": "flushed", "branch": branch, "files": added, "pr": url}))


if __name__ == "__main__":
    main()
