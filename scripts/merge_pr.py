#!/usr/bin/env python3
"""merge_pr.py -- the ONLY way an agent merges a PR (framework v3).

  python scripts/merge_pr.py <PR> --machine m1 --session <S> --kind housekeeping [--wait-ci 300]
  python scripts/merge_pr.py <PR> --machine m1 --session <S> --kind story --ticket POC2-3 [--wait-ci 300]

Why a script: in the first two-machine run the lead merged a housekeeping PR while CI was still pending, although the rule said
"CI is green". Rules the model must remember get broken; checks the script enforces do not. Refuses (exit != 0, nothing merged) unless
  * the PR is open, not a draft, and targets the base branch;
  * CI evidence exists and EVERY check is completed and successful (pending: waits up to --wait-ci seconds, else refuses);
  * mergeStateStatus is CLEAN (BEHIND/DIRTY/BLOCKED/UNSTABLE are refused);
  * kind=housekeeping: every changed file matches the housekeeping allowlist (scripts/housekeeping.py);
  * kind=story: the G2 decision of --ticket is approved (scripts/gate_decision.py on the live Jira comments).
Then merges (squash, only if the head is still the sha that was checked) with a body whose last paragraph is `Agent-Id: <machine>/<session>`
(GitHub's squash otherwise drops the trailer), and verifies the trailer landed on the base branch.

Exit: 0 merged | 1 error | 2 file not allowed | 6 CI pending or no CI evidence | 7 CI failed | 8 branch not CLEAN
      9 gate not approved | 10 PR state (closed/draft/wrong base)
Overrides for tests: $SDLC_GH_CMD, $SDLC_JIRA_CMD.
GitHub is read and merged through the REST API only (`gh api`): Claude Code cloud sessions refuse GraphQL, which `gh pr view`
and `gh pr merge` use (D80). The REST fields are mapped onto the names the checks below use.
"""
import argparse, json, os, re, shlex, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gate_decision  # noqa: E402
import housekeeping  # noqa: E402


def out(obj, code=0):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.exit(code)


def refuse(msg, code, **kw):
    out(dict(ok=False, merged=False, error=msg, **kw), code)


def run(cmdline, *args, cwd=None, input=None):
    argv = shlex.split(cmdline, posix=True) + list(args)
    return subprocess.run(argv, capture_output=True, text=True, cwd=cwd, input=input)


def gh_cmd():
    return os.environ.get("SDLC_GH_CMD") or "gh"


API = "repos/{owner}/{repo}"    # gh api fills owner/repo from the git remote of cwd


def gh_json(repo, *args):
    r = run(gh_cmd(), "api", *args, cwd=repo)
    if r.returncode != 0:
        refuse("cannot read the PR: " + (r.stderr or r.stdout).strip()[:300], 1)
    return json.loads(r.stdout or "null")


def view(pr, repo):
    """The PR in the shape the checks use: state, isDraft, baseRefName, headRefOid, mergeStateStatus, title, files, statusCheckRollup."""
    for attempt in range(4):
        p = gh_json(repo, "%s/pulls/%d" % (API, pr))
        if p.get("mergeable_state") != "unknown" or attempt == 3:
            break
        time.sleep(3)                                        # GitHub computes mergeability lazily after a push
    sha = p["head"]["sha"]
    files = gh_json(repo, "--paginate", "%s/pulls/%d/files?per_page=100" % (API, pr), "--jq", "[.[] | {path: .filename}]")
    runs = gh_json(repo, "--paginate", "%s/commits/%s/check-runs?per_page=100" % (API, sha), "--jq",
                   "[.check_runs[] | {name, status, conclusion}]")
    statuses = gh_json(repo, "%s/commits/%s/status" % (API, sha), "--jq", "[.statuses[] | {context, state}]")
    rollup = [{"name": c["name"], "status": (c.get("status") or "").upper(), "conclusion": (c.get("conclusion") or "").upper()}
              for c in (runs or [])]
    rollup += [{"context": s["context"], "state": (s.get("state") or "").upper()} for s in (statuses or [])]
    return {"state": "OPEN" if p.get("state") == "open" else (p.get("state") or "").upper(), "isDraft": bool(p.get("draft")),
            "baseRefName": (p.get("base") or {}).get("ref"), "headRefOid": sha,
            "mergeStateStatus": (p.get("mergeable_state") or "").upper(), "title": p.get("title") or "",
            "files": files or [], "statusCheckRollup": rollup}


def ci_state(rollup):
    """-> ('none'|'pending'|'failed'|'success', details)"""
    if not rollup:
        return "none", []
    pending, failed = [], []
    for c in rollup:
        name = c.get("name") or c.get("context") or "?"
        if "status" in c:                                    # check run
            if c.get("status") != "COMPLETED":
                pending.append(name)
            elif c.get("conclusion") not in ("SUCCESS", "NEUTRAL", "SKIPPED"):
                failed.append("%s=%s" % (name, c.get("conclusion")))
        else:                                                # commit status
            st = c.get("state")
            if st in ("PENDING", "EXPECTED", None):
                pending.append(name)
            elif st != "SUCCESS":
                failed.append("%s=%s" % (name, st))
    if failed:
        return "failed", failed
    if pending:
        return "pending", pending
    return "success", []


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("pr", type=int)
    p.add_argument("--machine", required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--kind", choices=["story", "housekeeping"], required=True)
    p.add_argument("--ticket", help="required for --kind story: the Jira key whose G2 decision must be approved")
    p.add_argument("--base", default="main")
    p.add_argument("--repo", default=".")
    p.add_argument("--wait-ci", type=int, default=0, help="seconds to wait for pending checks (default 0 = refuse immediately)")
    p.add_argument("--poll", type=int, default=10)
    p.add_argument("--jira-cmd")
    p.add_argument("--skip-trailer-check", action="store_true")
    a = p.parse_args()
    for v in (a.machine, a.session):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", v):
            refuse("bad machine/session id %r" % v, 1)
    repo = os.path.abspath(a.repo)
    agent = "%s/%s" % (a.machine, a.session)
    deadline = time.time() + a.wait_ci

    while True:
        v = view(a.pr, repo)
        if v.get("state") != "OPEN" or v.get("isDraft") or v.get("baseRefName") != a.base:
            refuse("PR is not an open, non-draft PR against %s (state=%s draft=%s base=%s)" % (a.base, v.get("state"), v.get("isDraft"), v.get("baseRefName")), 10)
        st, detail = ci_state(v.get("statusCheckRollup"))
        if st == "failed":
            refuse("CI failed", 7, failing=detail)
        if st in ("pending", "none") and time.time() < deadline:
            time.sleep(a.poll)
            continue
        if st == "none":
            refuse("no CI evidence on this PR: refusing to merge without a green check", 6)
        if st == "pending":
            refuse("CI still pending (waited %ds): refusing to merge" % a.wait_ci, 6, pending=detail)
        break

    if v.get("mergeStateStatus") != "CLEAN":
        refuse("PR is not CLEAN (mergeStateStatus=%s). BEHIND: gh pr update-branch (REST: gh api -X PUT repos/{owner}/{repo}/pulls/%d/update-branch), wait for CI again; DIRTY: conflicts"
               % (v.get("mergeStateStatus"), a.pr), 8)

    files = [f["path"] for f in v.get("files", [])]
    if a.kind == "housekeeping":
        allow = [re.compile(x) for x in housekeeping.ALLOW]
        bad = [f for f in files if not any(rx.search(f) for rx in allow)]
        if bad:
            refuse("housekeeping PR touches files outside the allowlist (CLAUDE.md rule 4c)", 2, files=bad)
    else:
        if not a.ticket:
            refuse("--ticket is required for --kind story", 1)
        jira_cmd = a.jira_cmd or os.environ.get("SDLC_JIRA_CMD") or '"%s" "%s"' % (sys.executable, os.path.expanduser("~/.ai-skills/jira/scripts/jira.py"))
        r = run(jira_cmd, "get", a.ticket, "--comments", "--ids", "--times")
        if r.returncode != 0:
            refuse("cannot read %s from Jira: %s" % (a.ticket, (r.stderr or r.stdout).strip()[:200]), 1)
        try:
            res = gate_decision.decide(json.loads(r.stdout), "G2", gate_decision.settings(repo, "G2"))
        except (ValueError, SystemExit) as e:
            refuse("cannot evaluate the G2 gate: %s" % e, 1)
        if res.get("decision") not in ("approved", "auto-ok"):
            refuse("G2 gate of %s is not approved (decision=%s)" % (a.ticket, res.get("decision")), 9, gate=res)

    sha = v["headRefOid"]
    body_path = os.path.join(repo, ".tmp", "merge_body.md")
    os.makedirs(os.path.dirname(body_path), exist_ok=True)
    with open(body_path, "w", encoding="utf-8", newline="\n") as f:
        f.write("Merged by merge_pr.py after: CI success on %s%s.\n\nAgent-Id: %s\n" % (sha[:7], ", gate G2 approved" if a.kind == "story" else ", housekeeping allowlist ok", agent))
    r = run(gh_cmd(), "api", "-X", "PUT", "%s/pulls/%d/merge" % (API, a.pr), "-f", "merge_method=squash", "-f", "sha=" + sha,
            "-f", "commit_title=%s (#%d)" % (v["title"], a.pr), "-F", "commit_message=@" + body_path, cwd=repo)
    if r.returncode != 0:
        refuse("merge failed: %s" % (r.stderr or r.stdout).strip()[:300], 1)

    res = dict(ok=True, merged=True, pr=a.pr, kind=a.kind, head=sha[:7], agent=agent)
    if not a.skip_trailer_check:
        subprocess.run(["git", "-C", repo, "fetch", "-q", "origin", a.base], capture_output=True)
        t = subprocess.run(["git", "-C", repo, "log", "-1", "--format=%(trailers:key=Agent-Id,valueonly)", "origin/" + a.base], capture_output=True, text=True)
        res["trailer_ok"] = t.stdout.strip() == agent
        if not res["trailer_ok"]:
            res["warning"] = "the merge commit on %s does not carry Agent-Id %s: say so in the ticket comment (do not rewrite history)" % (a.base, agent)
    out(res)


if __name__ == "__main__":
    main()
