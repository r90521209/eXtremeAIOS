#!/usr/bin/env python3
"""identity_check.py -- bootstrap identity & config validation for SDLC framework v3.

Decides the mode and refuses to start (exit 1) when the session would act under the wrong identity.

  * No config/agents.yaml                 -> SOLO mode: v2 behaviour, every identity check is skipped;
                                             only check 0 (python3) runs.
  * config/agents.yaml present            -> MULTI mode: all checks below run.

Check 0 runs in both modes (XAIOS-10):
  0  `python3` on PATH is a real interpreter >= 3.11 (hooks and MCP servers are launched as `python3`;
     on Windows a Microsoft Store App Execution Alias answers "Python was not found" instead)

MULTI checks (each failure is an error unless marked warning):
  1  jira-skill installed and >= 1.2.2
  2  machine id given (--machine / $SDLC_MACHINE_ID) and registered in agents.yaml; ids unique
  3  `jira.py whoami` accountId == the Jira account registered for this machine   (the "wrong machine's token" check)
  4  `jira.py whoami` site == profile jira.site
  5  `gh api user` login == profile github.account  (skipped if github.account is empty)
  6  agent Jira accounts and `supervisors` are disjoint (an agent must never be able to approve its own gate)
  7  one Jira account registered for several machines is an ERROR unless every one of them says
     `shared_jira_account: true`; then it is a WARNING (comments cannot be told apart except by the [agent-id] prefix)
  8  every gate has >= 1 approver and min_approvals <= number of approvers (no silent downgrade)

Output: one JSON object {mode, ok, machine, errors[], warnings[], info{}}. Exit 0 = may start, 1 = must not start.
Only stdlib; uses scripts/miniyaml.py. External commands can be replaced for tests with
$SDLC_JIRA_CMD (a command line, default: python ~/.ai-skills/jira/scripts/jira.py) and $SDLC_GH_CMD (default: gh).
"""
import argparse, json, os, re, shlex, shutil, subprocess, sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import miniyaml  # noqa: E402

MIN_JIRA_SKILL = (1, 2, 2)
MIN_PYTHON3 = (3, 11)
PYTHON3_HINT = ("hooks and MCP servers are launched as `python3`. On Windows follow the prerequisite in README.md: "
                "turn off the python/python3 App Execution Aliases, provide a real python3.exe in the Python folder "
                "on PATH (e.g. a copy of python.exe), and install Git Bash")


def check_python3():
    """Check 0: `python3` on PATH must start and report a version >= 3.11. -> (error or None, version or None)."""
    exe = shutil.which("python3")
    if not exe:
        return "python3 not found on PATH; " + PYTHON3_HINT, None
    try:
        r = subprocess.run([exe, "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        return "python3 (%s) could not be run: %s; %s" % (exe, e, PYTHON3_HINT), None
    out = (r.stdout or "").strip()
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", out)
    if r.returncode != 0 or not m:
        detail = (r.stderr or r.stdout or "").strip().splitlines()
        return "python3 (%s) is not a working interpreter (exit %s: %s); %s" % (
            exe, r.returncode, detail[0] if detail else "no version output", PYTHON3_HINT), None
    version = tuple(int(x) for x in m.groups())
    if version[:2] < MIN_PYTHON3:
        return "python3 (%s) is %s; need >= %s; %s" % (exe, out, ".".join(map(str, MIN_PYTHON3)), PYTHON3_HINT), out
    return None, out


def run_cmd(cmdline, *args):
    try:
        r = subprocess.run(shlex.split(cmdline, posix=True) + list(args), capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return None, str(e)
    return (r.stdout if r.returncode == 0 else None), (r.stderr or r.stdout).strip()


def acct(v):
    """supervisors / approvers may be plain account ids or {account_id: ..., name: ...}."""
    if isinstance(v, dict):
        return str(v.get("account_id") or v.get("jira_account_id") or "")
    return str(v) if v is not None else ""


def is_placeholder(v):
    return not v or (isinstance(v, str) and (v.startswith("<") or v.upper() == "TODO"))


def load_opt(path):
    if not os.path.isfile(path):
        return None
    try:
        return miniyaml.load(path) or {}
    except ValueError as e:
        raise SystemExit(json.dumps({"ok": False, "errors": ["cannot parse %s: %s" % (path, e)]}))


def effective_gates(gates_doc, supervisors):
    """-> {gate_id: (approvers, min_approvals)} using defaults in gates.yaml, falling back to profile supervisors."""
    d = (gates_doc or {}).get("defaults") or {}
    res = {}
    for gid, g in ((gates_doc or {}).get("gates") or {}).items():
        g = g or {}
        ap = g.get("approvers", d.get("approvers"))
        ap = [acct(x) for x in ap] if isinstance(ap, list) and ap else list(supervisors)
        mn = g.get("min_approvals", d.get("min_approvals", 1))
        res[gid] = (ap, mn)
    return res


def check(a):
    errors, warnings, info = [], [], {}
    agents_path = os.path.join(a.repo, a.agents)
    agents_doc = load_opt(agents_path)

    # --- 0 python3 (both modes)
    py_err, info["python3"] = check_python3()
    if py_err:
        errors.append(py_err)

    if agents_doc is None:
        info["note"] = "no %s -> solo mode (v2 behaviour), identity checks skipped" % a.agents
        return dict(mode="solo", ok=not errors, machine=None, errors=errors, warnings=[], info=info)

    profile = load_opt(os.path.join(a.repo, a.profile)) or {}
    gates_doc = load_opt(os.path.join(a.repo, a.gates)) or {}
    agents = agents_doc.get("agents") or []
    machine = a.machine or os.environ.get("SDLC_MACHINE_ID")
    jira_cfg, gh_cfg = profile.get("jira") or {}, profile.get("github") or {}
    supervisors = [acct(s) for s in (profile.get("supervisors") or [])]

    # --- registry sanity
    ids = [str(x.get("id")) for x in agents if isinstance(x, dict)]
    for i in sorted({i for i in ids if ids.count(i) > 1}):
        errors.append("agents.yaml: machine id %r is registered more than once" % i)
    by_acct = {}
    for x in agents:
        aid = acct(x.get("jira_account_id"))
        if is_placeholder(aid):
            errors.append("agents.yaml: machine %r has no jira_account_id (run `jira.py whoami` on that machine)" % x.get("id"))
            continue
        by_acct.setdefault(aid, []).append(x)
    for aid, xs in by_acct.items():
        if len(xs) > 1:
            names = ", ".join(str(x.get("id")) for x in xs)
            if all(x.get("shared_jira_account") is True for x in xs):
                warnings.append("machines %s share one Jira account; their comments are distinguishable only by the [agent-id] prefix, "
                                "and a per-machine API token is recommended" % names)
            else:
                errors.append("machines %s are registered with the same Jira account but not all declare `shared_jira_account: true`" % names)

    # --- 6 agents vs supervisors
    if not supervisors:
        errors.append("profile `supervisors` is empty: nobody could approve a gate")
    for x in agents:
        if acct(x.get("jira_account_id")) in supervisors:
            errors.append("machine %r uses a Jira account that is listed in `supervisors`: an agent could approve its own gates" % x.get("id"))

    # --- 8 gate quorum
    for gid, (ap, mn) in effective_gates(gates_doc, supervisors).items():
        if not ap:
            errors.append("gate %s has no approvers (set gates.%s.approvers or profile `supervisors`)" % (gid, gid))
        elif not isinstance(mn, int) or mn < 1:
            errors.append("gate %s: min_approvals must be an integer >= 1 (got %r)" % (gid, mn))
        elif mn > len(ap):
            errors.append("gate %s: min_approvals=%d but only %d approver(s) are configured: the gate could never pass" % (gid, mn, len(ap)))

    # --- 2 machine registration
    me = next((x for x in agents if str(x.get("id")) == str(machine)), None)
    if not machine:
        errors.append("no machine id: pass --machine or set SDLC_MACHINE_ID (registered ids: %s)" % ", ".join(ids))
    elif me is None:
        errors.append("machine %r is not registered in %s (registered: %s)" % (machine, a.agents, ", ".join(ids)))
    info["registered_machines"] = ids

    # --- 1 jira-skill version
    jira_cmd = a.jira_cmd or os.environ.get("SDLC_JIRA_CMD") or '"%s" "%s"' % (sys.executable, os.path.expanduser("~/.ai-skills/jira/scripts/jira.py"))   # same interpreter: Linux often has only python3
    out, err = run_cmd(jira_cmd, "--version")
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", out or "")
    if not m:
        errors.append("jira-skill not usable (%s): install it and run `jira.py config init`" % (err or "no version output"))
    else:
        info["jira_skill"] = ".".join(m.groups())
        if tuple(int(x) for x in m.groups()) < MIN_JIRA_SKILL:
            errors.append("jira-skill %s is too old; need >= %s (git -C ~/.ai-skills/jira pull)" % (info["jira_skill"], ".".join(map(str, MIN_JIRA_SKILL))))

    # --- 3/4 jira identity
    if m:
        out, err = run_cmd(jira_cmd, "whoami")
        try:
            who = json.loads(out)
        except (TypeError, ValueError):
            who = None
            errors.append("`jira.py whoami` failed: %s" % (err or "unparseable output"))
        if who:
            info["jira_account_id"], info["jira_display_name"] = who.get("accountId"), who.get("displayName")
            if me is not None and who.get("accountId") != acct(me.get("jira_account_id")):
                other = next((x.get("id") for x in agents if acct(x.get("jira_account_id")) == who.get("accountId")), None)
                errors.append("WRONG JIRA ACCOUNT for machine %r: logged in as %s (%s)%s but the registry says %s" % (
                    machine, who.get("displayName"), who.get("accountId"),
                    " which is machine %r's account" % other if other else " which is not registered at all", acct(me.get("jira_account_id"))))
            site = (jira_cfg.get("site") or "").rstrip("/")
            if is_placeholder(site):
                errors.append("profile jira.site is not set")
            elif (who.get("site") or "").rstrip("/").lower() != site.lower():
                errors.append("Jira site mismatch: jira-skill talks to %s but profile jira.site is %s" % (who.get("site"), site))

    # --- 5 github identity
    want = gh_cfg.get("account")
    if is_placeholder(want):
        warnings.append("profile github.account is not set: the GitHub identity is not verified")
    else:
        out, err = run_cmd(a.gh_cmd or os.environ.get("SDLC_GH_CMD") or "gh", "api", "user", "--jq", ".login")
        login = (out or "").strip()
        info["github_login"] = login or None
        if not login:
            errors.append("cannot determine GitHub login (`gh api user` failed: %s)" % err)
        elif login.lower() != str(want).lower():
            errors.append("GitHub account mismatch: gh is logged in as %r but profile github.account is %r" % (login, want))

    return dict(mode="multi", ok=not errors, machine=machine, errors=errors, warnings=warnings, info=info)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", default=".")
    p.add_argument("--machine")
    p.add_argument("--agents", default="config/agents.yaml")
    p.add_argument("--profile", default="project-profile.yaml")
    p.add_argument("--gates", default="config/gates.yaml")
    p.add_argument("--jira-cmd", help="command line for jira.py (default: python ~/.ai-skills/jira/scripts/jira.py)")
    p.add_argument("--gh-cmd")
    a = p.parse_args()
    a.repo = os.path.abspath(a.repo)
    res = check(a)
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    sys.exit(0 if res["ok"] else 1)


if __name__ == "__main__":
    main()
