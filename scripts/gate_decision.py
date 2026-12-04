#!/usr/bin/env python3
"""gate_decision.py -- decide a gate from the ticket's comments, deterministically (framework v3).

Input : JSON of `jira.py get KEY --comments --ids --times` (file path or "-" for stdin)
Config: config/gates.yaml (mode, approvers, min_approvals, hold_minutes, defaults) and project-profile.yaml (supervisors)

Rules (docs/02 §4):
  * A gate report is a comment whose first line starts with  [GATE REPORT <gate>]  (e.g. "[GATE REPORT G1] PROJ-4").
    Only the LATEST report counts; decisions posted before it are ignored.
  * A decision comment's first line starts with GATE APPROVED / GATE REJECTED / GATE HOLD (markdown *, ` ignored).
    Comments beginning with "[" (agent prefix, e.g. "[m1/orch-...]") never count -- this also keeps the sentence
    "please comment GATE APPROVED" inside a report from being read as a decision.
  * Only comments by an APPROVER count (author accountId in the gate's approver list). Others are listed in `ignored`.
  * Any approver's GATE REJECTED vetoes the gate. Otherwise approved once >= min_approvals DISTINCT approvers said
    GATE APPROVED. Repeated comments by one person count once.
  * mode auto: result "auto-ok" (the orchestrator still verifies the machine-checkable criteria itself). With
    hold_minutes > 0 the gate waits ("auto-hold-window") until the window after the report has passed; an approver's
    GATE HOLD inside the window converts it to manual for this ticket.
  * No approvers configured at all (v2-style project without `supervisors`): LEGACY -- any non-agent comment counts,
    min_approvals 1, and a warning is emitted.

Output: one JSON object; exit 0 always when the input was understood (the decision is in `decision`), 1 on bad input.
decision in: approved | rejected | pending | auto-ok | auto-hold-window | no-report
"""
import argparse, json, os, re, sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import miniyaml  # noqa: E402


def now():
    v = os.environ.get("SDLC_NOW")
    return datetime.fromtimestamp(int(v), timezone.utc) if v else datetime.now(timezone.utc)


def parse_time(s):
    if not s:
        return None
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%S.%f%z")
    except ValueError:
        try:
            return datetime.fromisoformat(s)
        except ValueError:
            return None


def acct(v):
    if isinstance(v, dict):
        return str(v.get("account_id") or v.get("jira_account_id") or "")
    return str(v) if v is not None else ""


def first_line(text):
    for ln in (text or "").splitlines():
        if ln.strip():
            return ln.strip()
    return ""


def verdict(text):
    ln = first_line(text).lstrip("*`> ").strip()
    if ln.startswith("["):
        return None
    for word, name in (("GATE APPROVED", "approved"), ("GATE REJECTED", "rejected"), ("GATE HOLD", "hold")):
        if ln.startswith(word) and (len(ln) == len(word) or not ln[len(word)].isalnum()):
            return name
    return None


def load(path):
    return (miniyaml.load(path) or {}) if os.path.isfile(path) else {}


def settings(repo, gate):
    gates = load(os.path.join(repo, "config", "gates.yaml"))
    profile = load(os.path.join(repo, "project-profile.yaml"))
    d, g = gates.get("defaults") or {}, (gates.get("gates") or {}).get(gate)
    if g is None:
        raise SystemExit(json.dumps({"ok": False, "error": "gate %r not found in config/gates.yaml" % gate}))
    sup = [acct(x) for x in (profile.get("supervisors") or [])]
    ap = g.get("approvers", d.get("approvers"))
    ap = [acct(x) for x in ap] if isinstance(ap, list) and ap else sup
    return dict(mode=g.get("mode", "manual"), approvers=ap, min=g.get("min_approvals", d.get("min_approvals", 1)),
                hold=g.get("hold_minutes", d.get("hold_minutes", 0)) or 0)


def decide(ticket, gate, st):
    comments = ticket.get("comments") or []
    marker = "[GATE REPORT %s]" % gate
    idx = max((i for i, c in enumerate(comments) if first_line(c.get("text")).startswith(marker)), default=None)
    res = dict(ok=True, ticket=ticket.get("key"), gate=gate, mode=st["mode"], approvers=st["approvers"],
               min_approvals=st["min"], warnings=[], approvals=[], rejections=[], ignored=[])
    if idx is None:
        res["decision"] = "no-report"
        res["note"] = "no %s comment yet: post the gate report (and move to Awaiting Gate) first" % marker
        return res
    report = comments[idx]
    report_time = parse_time(report.get("created"))
    res["report_comment"], res["report_at"] = report.get("id"), report.get("created")
    legacy = not st["approvers"]
    if legacy:
        res["warnings"].append("no approvers configured (profile `supervisors` / gates.*.approvers): legacy mode, any non-agent comment counts")
    holds = []
    for c in comments[idx + 1:]:
        v = verdict(c.get("text"))
        if v is None:
            continue
        who = c.get("authorId")
        row = dict(comment=c.get("id"), by=who, name=c.get("author"), at=c.get("created"))
        if not legacy and who not in st["approvers"]:
            row["why"] = "author is not an approver of this gate"
            res["ignored"].append(row)
            continue
        {"approved": res["approvals"], "rejected": res["rejections"], "hold": holds}[v].append(row)
    distinct = sorted({r["by"] for r in res["approvals"]}, key=str)
    res["distinct_approvers"] = len(distinct)
    if res["rejections"]:
        res["decision"] = "rejected"
        res["reason"] = first_line(comments[[c.get("id") for c in comments].index(res["rejections"][0]["comment"])].get("text"))
        return res
    if st["mode"] == "auto" and not (holds and st["hold"]):
        if st["hold"] and report_time and now() < report_time + timedelta(minutes=st["hold"]):
            res["decision"] = "auto-hold-window"
            res["pass_after"] = (report_time + timedelta(minutes=st["hold"])).isoformat()
        else:
            res["decision"] = "auto-ok"
        return res
    if st["mode"] == "auto":
        res["note"] = "approver issued GATE HOLD inside the hold window: converted to manual for this ticket"
    res["decision"] = "approved" if len(distinct) >= st["min"] or (legacy and res["approvals"]) else "pending"
    res["need_more"] = max(0, st["min"] - len(distinct))
    return res


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("gate", help="G1 | G1b | G2 | ...")
    p.add_argument("--ticket-json", default="-", help="file with `jira.py get KEY --comments --ids --times` output, or - for stdin")
    p.add_argument("--repo", default=".")
    a = p.parse_args()
    try:
        raw = sys.stdin.read() if a.ticket_json == "-" else open(a.ticket_json, encoding="utf-8").read()
        ticket = json.loads(raw)
    except (OSError, ValueError) as e:
        print(json.dumps({"ok": False, "error": "cannot read ticket json: %s" % e}))
        sys.exit(1)
    res = decide(ticket, a.gate, settings(os.path.abspath(a.repo), a.gate))
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
