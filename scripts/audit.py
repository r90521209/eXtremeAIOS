#!/usr/bin/env python3
"""audit.py -- READ-ONLY rule audit of a running project (framework v3, P6 "no silent failure").

  python scripts/audit.py [--repo .] [--since 2026-12-01] [--strict]

Nothing in the framework verifies that agents FOLLOW the rules; they only report on themselves. This script re-derives, from Jira and
GitHub, what actually happened and lists violations. It changes nothing. Output: one JSON object {ok, findings[], checked{}}.
Exit 0 always, or 1 with --strict when any finding has severity high/medium.

Checks
  description-emptied     a ticket's description was changed to empty (high; note when it was restored later)
  write-without-claim     an agent account edited summary/description (high) or labels/assignee (medium) of a ticket its machine held no claim on
                          (claim intervals come from the claim_* events in metrics/events/; no events -> reported as unverifiable, low)
  decision-by-non-approver a GATE APPROVED/REJECTED/HOLD comment by an account that is not an approver (medium; ignored by gate_decision)
  merged-before-ci-green  a merged PR whose head commit had no check, a failing check, or a check that finished AFTER the merge (high)
  merge-without-agent-id  a squash-merged story/hk PR whose merge commit has no Agent-Id trailer (low; expected before the v3 merge fix)
  key-collision           two design docs or two PRD sections for the same ticket key (medium: a key reused across Jira sites/projects)
  stale-claim             a claim whose heartbeat is older than the threshold (medium)
  lead-miss               a `lead_miss` event (scripts/lead_inbox.py, XAIOS-132): the lead left a worker comment / human reply unanswered for
                          more than 10 minutes (medium; one finding per item, with minutes_late). `checked.lead_miss` is ALWAYS present
                          (count, frozen, items), also with count 0: a session report that lacks it is an audit failure. `--session <id>` limits it.
Overrides for tests: $SDLC_JIRA_CMD, $SDLC_GH_CMD, $SDLC_NOW (epoch).
"""
import argparse, glob, json, os, re, shlex, subprocess, sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import gate_decision  # noqa: E402
import lead_inbox  # noqa: E402
import miniyaml  # noqa: E402

CONTENT_FIELDS = ("description", "summary", "labels", "assignee")
DESTRUCTIVE = ("description", "summary")      # a wrong write here loses the story text; labels/assignee are milder
SLACK = 300                                   # seconds: agents emit claim events AFTER the action, so allow a little slack


def run(cmdline, *args, cwd=None):
    return subprocess.run(shlex.split(cmdline, posix=True) + list(args), capture_output=True, text=True, cwd=cwd, encoding="utf-8", errors="replace")


def jira_cmd(a):
    return a.jira_cmd or os.environ.get("SDLC_JIRA_CMD") or '"%s" "%s"' % (sys.executable, os.path.expanduser("~/.ai-skills/jira/scripts/jira.py"))


def gh_cmd(a):
    return a.gh_cmd or os.environ.get("SDLC_GH_CMD") or "gh"


def jtime(s):
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(s, fmt).astimezone(timezone.utc)
        except (ValueError, TypeError):
            pass
    return None


def load_yaml(path):
    return (miniyaml.load(path) or {}) if os.path.isfile(path) else {}


def claim_intervals(repo, key):
    """machine -> [(start, end|None)] from claim_* events of this ticket (all machines' files)."""
    evs = []
    for p in glob.glob(os.path.join(repo, "metrics", "events", key + "*.jsonl")):
        base = os.path.basename(p)
        if not (base == key + ".jsonl" or base.startswith(key + ".")):
            continue
        with open(p, encoding="utf-8") as f:
            for ln in f:
                try:
                    e = json.loads(ln)
                except ValueError:
                    continue
                if e.get("event") in ("claim_acquired", "claim_released", "claim_lost", "claim_reaped"):
                    evs.append(e)
    evs.sort(key=lambda e: e.get("ts", ""))
    iv, open_at = {}, {}
    for e in evs:
        m, t = e.get("machine"), jtime(e.get("ts", "").replace("Z", "+0000"))
        if e["event"] == "claim_acquired":
            open_at.setdefault(m, t)          # re-acquired without a release event (a restarted session): the earlier start stands
        elif m in open_at:
            iv.setdefault(m, []).append((open_at.pop(m), t))
    for m, t in open_at.items():
        iv.setdefault(m, []).append((t, None))
    return iv, bool(evs)


def audit_jira(a, repo, profile, agents, findings, checked):
    key = (profile.get("project") or {}).get("jira_key")
    if not key or str(key).upper() == "TODO":
        findings.append(dict(check="config", severity="low", ref="project-profile.yaml", detail="project.jira_key not set: Jira checks skipped"))
        return
    r = run(jira_cmd(a), "search", "project = %s" % key, "--all")
    if r.returncode != 0:
        findings.append(dict(check="jira", severity="medium", ref=key, detail="cannot search Jira: " + (r.stderr or r.stdout).strip()[:200]))
        return
    tickets = [t["key"] for t in json.loads(r.stdout)]
    acct2machine = {str(x.get("jira_account_id")): str(x.get("id")) for x in (agents.get("agents") or [])}
    supervisors = {gate_decision.acct(x) for x in (profile.get("supervisors") or [])}
    gates = (load_yaml(os.path.join(repo, "config", "gates.yaml")).get("gates") or {})
    approvers = set(supervisors)
    for g in gates.values():
        approvers |= {gate_decision.acct(x) for x in ((g or {}).get("approvers") or [])}
    checked["tickets"] = len(tickets)
    for tk in tickets:
        r = run(jira_cmd(a), "get", tk, "--history", "--comments", "--ids", "--times")
        if r.returncode != 0:
            findings.append(dict(check="jira", severity="low", ref=tk, detail="cannot read: " + (r.stderr or r.stdout).strip()[:120]))
            continue
        t = json.loads(r.stdout)
        hist = sorted(t.get("history", []), key=lambda h: h.get("at") or "")
        desc_changes = [(h, c) for h in hist for c in h["changes"] if c["field"] == "description"]
        for i, (h, c) in enumerate(desc_changes):
            if c["to_len"] == 0 and c["from_len"] > 0:
                later = [x for x in desc_changes[i + 1:] if x[1]["to_len"] > 0]
                findings.append(dict(check="description-emptied", severity="high", ref=tk, at=h["at"], by=h["by"],
                                     detail="description %d -> 0 chars%s" % (c["from_len"], "; restored at %s by %s" % (later[0][0]["at"], later[0][0]["by"]) if later else "; NOT restored")))
        iv, have_events = claim_intervals(repo, tk)
        for h in hist:
            m = acct2machine.get(h.get("by"))
            if not m or not any(c["field"] in CONTENT_FIELDS for c in h["changes"]):
                continue
            when = jtime(h["at"])
            if not have_events:
                findings.append(dict(check="write-without-claim", severity="low", ref=tk, at=h["at"], by=m,
                                     detail="unverifiable: no claim events for this ticket in metrics/events/"))
                continue
            held = any((s - timedelta(seconds=SLACK)) <= when and (e is None or when <= e + timedelta(seconds=SLACK)) for s, e in iv.get(m, []))
            if not held:
                sev = "high" if any(c["field"] in DESTRUCTIVE for c in h["changes"]) else "medium"
                findings.append(dict(check="write-without-claim", severity=sev, ref=tk, at=h["at"], by=m,
                                     detail="changed %s while %s had no claim event covering that time (events are emitted by the agents themselves: late or missing events look like this; check the ticket comments)" % (",".join(c["field"] for c in h["changes"] if c["field"] in CONTENT_FIELDS), m)))
        for c in t.get("comments", []):
            if gate_decision.verdict(c.get("text")) and c.get("authorId") not in approvers:
                findings.append(dict(check="decision-by-non-approver", severity="medium", ref=tk, at=c.get("created"), by=c.get("authorId"),
                                     detail="decision comment by a non-approver (ignored by gate_decision)"))


def audit_github(a, repo, findings, checked, since):
    r = run(gh_cmd(a), "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner", cwd=repo)
    slug = r.stdout.strip()
    if r.returncode != 0 or not slug:
        findings.append(dict(check="github", severity="medium", ref="repo", detail="cannot determine the repository: " + (r.stderr or "").strip()[:150]))
        return
    r = run(gh_cmd(a), "pr", "list", "--state", "merged", "--limit", "100", "--json", "number,title,mergedAt,headRefName,headRefOid,mergeCommit", cwd=repo)
    if r.returncode != 0:
        findings.append(dict(check="github", severity="medium", ref=slug, detail="cannot list PRs: " + (r.stderr or "").strip()[:150]))
        return
    prs = [p for p in json.loads(r.stdout) if (p.get("mergedAt") or "") >= since]
    checked["merged_prs"] = len(prs)
    for p in prs:
        merged = jtime(p["mergedAt"].replace("Z", "+0000"))
        cr = run(gh_cmd(a), "api", "repos/%s/commits/%s/check-runs" % (slug, p["headRefOid"]), cwd=repo)
        runs = (json.loads(cr.stdout).get("check_runs") if cr.returncode == 0 and cr.stdout.strip() else None) or []
        problems = []
        if not runs:
            problems.append("no check ran on the head commit")
        for c in runs:
            done = jtime((c.get("completed_at") or "").replace("Z", "+0000"))
            if c.get("status") != "completed" or c.get("conclusion") not in ("success", "neutral", "skipped"):
                problems.append("%s=%s/%s" % (c.get("name"), c.get("status"), c.get("conclusion")))
            elif done and merged and done > merged:
                problems.append("%s finished %ds AFTER the merge" % (c.get("name"), int((done - merged).total_seconds())))
        if problems:
            findings.append(dict(check="merged-before-ci-green", severity="high", ref="PR #%s" % p["number"], at=p["mergedAt"], detail="; ".join(problems)))
        if re.match(r"(story|hk)/", p.get("headRefName") or "") and (p.get("mergeCommit") or {}).get("oid"):
            cm = run(gh_cmd(a), "api", "repos/%s/commits/%s" % (slug, p["mergeCommit"]["oid"]), "--jq", ".commit.message", cwd=repo)
            if "Agent-Id:" not in cm.stdout:
                findings.append(dict(check="merge-without-agent-id", severity="low", ref="PR #%s" % p["number"], at=p["mergedAt"],
                                     detail="merge commit %s has no Agent-Id trailer" % p["mergeCommit"]["oid"][:7]))


def audit_artifacts(repo, findings):
    by_key = {}
    for p in glob.glob(os.path.join(repo, "docs", "design", "*.md")):
        m = re.match(r"([A-Za-z][A-Za-z0-9]*-\d+)", os.path.basename(p))
        if m:
            by_key.setdefault(m.group(1), []).append(os.path.basename(p))
    for k, files in sorted(by_key.items()):
        if len(files) > 1:
            findings.append(dict(check="key-collision", severity="medium", ref=k, detail="several design docs for one key: %s (key reused across sites/projects?)" % ", ".join(sorted(files))))
    prd = os.path.join(repo, "docs", "PRD.md")
    if os.path.isfile(prd):
        with open(prd, encoding="utf-8") as f:
            heads = re.findall(r"(?m)^## ([A-Za-z][A-Za-z0-9]*-\d+)\b", f.read())
        for k in sorted({h for h in heads if heads.count(h) > 1}):
            findings.append(dict(check="key-collision", severity="medium", ref=k, detail="%d PRD sections for key %s" % (heads.count(k), k)))


def audit_claims(repo, findings, checked):
    r = subprocess.run([sys.executable, os.path.join(HERE, "claim.py"), "--repo", repo, "list"], capture_output=True, text=True)
    try:
        d = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        findings.append(dict(check="claims", severity="low", ref="claim.py", detail="cannot list claims: " + (r.stderr or r.stdout).strip()[:150]))
        return
    checked["claims"] = len(d.get("claims", []))
    for c in d.get("claims", []):
        if c.get("stale"):
            findings.append(dict(check="stale-claim", severity="medium", ref=c["key"], detail="held by %s/%s, last heartbeat %.0f min ago" % (c["machine"], c["session"], c["age_min"])))


def audit_lead_miss(repo, findings, checked, session=None):
    """Every lead_miss ever recorded (flushed events + local buffer + the inbox state file), optionally one session's."""
    rows = []
    for k, v in sorted(lead_inbox.all_misses(repo).items()):
        if session and v.get("session") != session:
            continue
        rows.append(dict(item=k, ticket=k.split(":", 1)[0], kind=v.get("kind"), minutes_late=v.get("minutes_late"), session=v.get("session")))
    by_session = {}
    for r in rows:
        by_session[r["session"]] = by_session.get(r["session"], 0) + 1
    checked["lead_miss"] = dict(count=len(rows), freeze_threshold=lead_inbox.FREEZE_THRESHOLD, by_session=by_session,
                                frozen_sessions=sorted(s for s, n in by_session.items() if n >= lead_inbox.FREEZE_THRESHOLD), items=rows)
    for r in rows:
        findings.append(dict(check="lead-miss", severity="medium", ref=r["ticket"], by=r["session"],
                             detail="%s left unanswered for %s minutes (lead_miss %s)" % (r["kind"], r["minutes_late"], r["item"])))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", default=".")
    p.add_argument("--since", default="1970-01-01", help="only audit PRs merged on/after this date (ISO)")
    p.add_argument("--strict", action="store_true")
    p.add_argument("--session", help="limit the lead-miss section to one session id (e.g. orch-20261209-3ec8)")
    p.add_argument("--jira-cmd")
    p.add_argument("--gh-cmd")
    p.add_argument("--skip", action="append", default=[], choices=["jira", "github", "artifacts", "claims"])
    a = p.parse_args()
    repo = os.path.abspath(a.repo)
    profile = load_yaml(os.path.join(repo, "project-profile.yaml"))
    agents = load_yaml(os.path.join(repo, "config", "agents.yaml"))
    findings, checked = [], {}
    if "jira" not in a.skip:
        audit_jira(a, repo, profile, agents, findings, checked)
    if "github" not in a.skip:
        audit_github(a, repo, findings, checked, a.since)
    if "artifacts" not in a.skip:
        audit_artifacts(repo, findings)
    if "claims" not in a.skip:
        audit_claims(repo, findings, checked)
    audit_lead_miss(repo, findings, checked, a.session)
    order = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: (order[f["severity"]], f["check"], f["ref"]))
    bad = [f for f in findings if f["severity"] in ("high", "medium")]
    print(json.dumps(dict(ok=not bad, summary={s: sum(1 for f in findings if f["severity"] == s) for s in order}, findings=findings, checked=checked), ensure_ascii=False))
    sys.exit(1 if (a.strict and bad) else 0)


if __name__ == "__main__":
    main()
