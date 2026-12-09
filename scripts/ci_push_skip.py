#!/usr/bin/env python3
"""Decide whether a push to main may skip the full CI run (decision D40, rule N1).

A push may skip only when ALL of these hold; any doubt or error means heavy=true:
  a. the pushed commit S maps to exactly one merged PR, whose last head commit is H;
  b. the tree of S equals the tree of H;
  c. the main tip before the push is an ancestor of H (the base the PR was tested on is in H);
  d. for H, check runs `quality` and `quality-windows` are completed with conclusion success
     (so both really ran: a skipped job has conclusion skipped);
  e. fetching the data above raised no error and was complete and unambiguous.

Prints exactly one line, `heavy=true` or `heavy=false`, on stdout; the reasons go to stderr.
The decision is pure: `decide()` takes a `fetch(path) -> parsed JSON` callable, so tests inject
data and never touch the network. The CLI wires `fetch` to `gh api`. Event values come from the
environment (REPO, HEAD_SHA, BEFORE_SHA), never from the script text.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import Any, Callable

REQUIRED_CHECKS = ("quality", "quality-windows")
CHECK_APP = "github-actions"
SHA = re.compile(r"^[0-9a-f]{40}$")
ZERO = "0" * 40

Fetch = Callable[[str], Any]


def decide(repo: str, sha: str, before: str, fetch: Fetch) -> tuple[bool, list[str]]:
    """Return (heavy, log lines). heavy=False only when every condition is proven."""
    log: list[str] = []
    try:
        return _decide(repo, sha, before, fetch, log)
    except Exception as exc:  # e: any error means "cannot prove", so run everything
        log.append(f"e: data could not be obtained or was malformed ({type(exc).__name__}: {exc})")
        return True, log


def _decide(repo: str, sha: str, before: str, fetch: Fetch, log: list[str]) -> tuple[bool, list[str]]:
    def heavy(reason: str) -> tuple[bool, list[str]]:
        log.append(reason)
        return True, log

    if not (isinstance(sha, str) and SHA.match(sha) and isinstance(before, str) and SHA.match(before)):
        return heavy("e: pushed or previous sha missing or malformed")
    if before == ZERO:
        return heavy("e: no previous main tip (branch creation)")

    # a. exactly one merged PR whose merge commit is S
    prs = fetch(f"repos/{repo}/commits/{sha}/pulls?per_page=100")
    if not isinstance(prs, list):
        return heavy("e: PR lookup returned a non-list")
    if len(prs) != 1:
        return heavy(f"a: {len(prs)} PRs map to {sha[:7]}, need exactly 1")
    pr = prs[0]
    head = (pr.get("head") or {}).get("sha")
    if not pr.get("merged_at") or pr.get("merge_commit_sha") != sha:
        return heavy("a: the PR is not merged into this commit")
    if (pr.get("base") or {}).get("ref") != "main":
        return heavy("a: the PR base is not main")
    if not (isinstance(head, str) and SHA.match(head)):
        return heavy("a: PR head commit missing")
    log.append(f"a: ok (PR #{pr.get('number')}, head {head[:7]})")

    # b. identical trees
    t_s = (fetch(f"repos/{repo}/git/commits/{sha}").get("tree") or {}).get("sha")
    t_h = (fetch(f"repos/{repo}/git/commits/{head}").get("tree") or {}).get("sha")
    if not (t_s and t_h):
        return heavy("e: tree comparison data incomplete")
    if t_s != t_h:
        return heavy(f"b: trees differ ({t_s[:7]} vs {t_h[:7]})")
    log.append("b: ok (trees identical)")

    # c. previous main tip is an ancestor of H (compare before...H is ahead or identical)
    status = fetch(f"repos/{repo}/compare/{before}...{head}").get("status")
    if status not in ("ahead", "identical"):
        return heavy(f"c: previous main tip is not an ancestor of the PR head (status {status!r})")
    log.append(f"c: ok (compare status {status})")

    # d. both checks completed with success on H, really run
    runs_doc = fetch(f"repos/{repo}/commits/{head}/check-runs?per_page=100")
    runs = runs_doc.get("check_runs")
    if not isinstance(runs, list) or runs_doc.get("total_count") != len(runs):
        return heavy("e: check runs incomplete or truncated")
    for name in REQUIRED_CHECKS:
        mine = [r for r in runs if r.get("name") == name and (r.get("app") or {}).get("slug") == CHECK_APP]
        if not mine:
            return heavy(f"d: no check run {name!r} on the PR head")
        for r in mine:
            if r.get("status") != "completed" or r.get("conclusion") != "success":
                return heavy(f"d: {name!r} is {r.get('status')}/{r.get('conclusion')}, need completed/success")
    log.append("d: ok (quality and quality-windows succeeded on the PR head)")
    log.append("all of a-e hold: identical content already tested on Linux and Windows")
    return False, log


def gh_fetch(path: str) -> Any:
    r = subprocess.run(
        ["gh", "api", path], capture_output=True, text=True, encoding="utf-8", timeout=60, check=True
    )
    return json.loads(r.stdout)


def main() -> int:
    try:
        is_heavy, log = decide(
            os.environ.get("REPO", ""), os.environ.get("HEAD_SHA", ""), os.environ.get("BEFORE_SHA", ""), gh_fetch
        )
    except BaseException as exc:  # never fail open and never crash the workflow
        is_heavy, log = True, [f"e: unexpected {type(exc).__name__}"]
    for line in log:
        print(f"N1 {line}", file=sys.stderr)
    print("heavy=true" if is_heavy else "heavy=false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
