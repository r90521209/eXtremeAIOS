#!/usr/bin/env python3
"""sync_main.py -- bring the shared checkout up to date with origin/main before a session does anything (STEP 0 of the bootstrap).

  python scripts/sync_main.py [--repo .] [--base main]

Claude Code does not pull by itself, and a stale checkout means stale scripts, docs and rules. This script:
  1. refuses (exit 2, changes nothing) if the working tree has modified/untracked files that git would have to touch;
  2. switches to the base branch (a story branch you were on stays intact);
  3. fast-forwards it to origin/<base> (a diverged local base: exit 3, nothing is rewritten);
  4. reports what changed. `rules_changed: true` means .claude/CLAUDE.md changed: it was loaded into the session BEFORE this pull,
     so tell the human to restart the session once to load the new rules (scripts/docs/roles are read after the pull and are fine).
  Local overrides kept with the skip-worktree bit (e.g. config/limits.yaml) that upstream also changed are carried over: bit cleared,
  `git stash push -- <paths>`, fast-forward, `git stash pop`, bit set again (JSON `kept_local_overrides`). If the pop conflicts, the
  local content is restored, the stash is kept (never dropped) and the script exits 4 with `conflicts` and `stash`.
Exit: 0 synced (or already current) | 1 error | 2 dirty working tree | 3 local base diverged from origin/<base>
      | 4 skip-worktree override conflicts with upstream (local content restored, stash kept)
"""
import argparse, json, subprocess, sys


def git(repo, *args):
    return subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)


def out(obj, code=0):
    print(json.dumps(obj, ensure_ascii=False))
    sys.exit(code)


def carry_candidates(repo, upstream):
    """Skip-worktree paths that upstream also changes (whether local content differs is checked by the caller)."""
    flagged = [ln[2:].strip() for ln in git(repo, "ls-files", "-v").stdout.splitlines() if ln.startswith("S ")]
    up = set(git(repo, "diff", "--name-only", "HEAD", upstream).stdout.splitlines())
    return [f for f in flagged if f in up]


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", default=".")
    p.add_argument("--base", default="main")
    p.add_argument("--remote", default="origin")
    a = p.parse_args()
    repo, base, remote = a.repo, a.base, a.remote

    st = git(repo, "status", "--porcelain", "--untracked-files=all")
    if st.returncode != 0:
        out(dict(ok=False, error="not a git repository or git failed: " + st.stderr.strip()), 1)
    if st.stdout.strip():
        out(dict(ok=False, error="working tree is not clean: commit, stash or remove these first (nothing was changed)",
                 files=[ln[3:] for ln in st.stdout.splitlines()][:30]), 2)
    r = git(repo, "fetch", "-q", remote, base)
    if r.returncode != 0:
        out(dict(ok=False, error="git fetch failed: " + r.stderr.strip()), 1)
    was = git(repo, "branch", "--show-current").stdout.strip()
    if was != base:
        r = git(repo, "checkout", "-q", base)
        if r.returncode != 0:
            out(dict(ok=False, error="cannot switch to %s: %s" % (base, r.stderr.strip())), 1)
    old = git(repo, "rev-parse", "HEAD").stdout.strip()
    kept = carry_candidates(repo, "%s/%s" % (remote, base))
    stash = None
    if kept:
        # only paths whose local content really differs from HEAD need carrying (the bit hides that from diff)
        git(repo, "update-index", "--no-skip-worktree", "--", *kept)
        same = [k for k in kept if git(repo, "diff", "--quiet", "HEAD", "--", k).returncode == 0]
        if same:
            git(repo, "update-index", "--skip-worktree", "--", *same)
        kept = [k for k in kept if k not in same]
        if kept:
            git(repo, "update-index", "--no-skip-worktree", "--", *kept)
            r = git(repo, "stash", "push", "-m", "sync_main-skip-worktree", "--", *kept)
            if r.returncode != 0:
                git(repo, "update-index", "--skip-worktree", "--", *kept)
                out(dict(ok=False, error="cannot stash skip-worktree overrides: " + r.stderr.strip()[:200]), 1)
            stash = git(repo, "rev-parse", "stash@{0}").stdout.strip()
    r = git(repo, "merge", "--ff-only", "-q", "%s/%s" % (remote, base))
    if r.returncode != 0:
        if stash:
            git(repo, "stash", "pop", "-q")
            git(repo, "update-index", "--skip-worktree", "--", *kept)
        out(dict(ok=False, error="local %s cannot be fast-forwarded to %s/%s (diverged?): %s" % (base, remote, base, r.stderr.strip()[:200]),
                 previous_branch=was), 3)
    if stash:
        r = git(repo, "stash", "pop", "-q")
        if r.returncode != 0:
            conflicts = [x for x in git(repo, "diff", "--name-only", "--diff-filter=U").stdout.splitlines() if x] or kept
            # restore the local content from the kept stash; the stash itself is not dropped
            git(repo, "checkout", stash, "--", *kept)
            git(repo, "reset", "-q", "--", *kept)
            git(repo, "update-index", "--skip-worktree", "--", *kept)
            out(dict(ok=False, error="local skip-worktree overrides conflict with upstream changes: local content restored, "
                     "stash kept; merge by hand (git stash show -p %s)" % stash[:7], conflicts=conflicts, stash=stash,
                     kept_local_overrides=kept), 4)
        git(repo, "update-index", "--skip-worktree", "--", *kept)
    new = git(repo, "rev-parse", "HEAD").stdout.strip()
    changed = [x for x in git(repo, "diff", "--name-only", old, new).stdout.splitlines() if x] if old != new else []
    out(dict(ok=True, branch=base, previous_branch=was, from_commit=old[:7], to_commit=new[:7], updated=old != new, changed_files=len(changed),
             kept_local_overrides=kept, rules_changed=".claude/CLAUDE.md" in changed,
             framework_changed=any(f.startswith((".claude/", "scripts/", "docs/0", "config/")) for f in changed)))


if __name__ == "__main__":
    main()
