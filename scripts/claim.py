#!/usr/bin/env python3
"""claim.py -- deterministic claim / lease protocol for multi-session SDLC (framework v3).

A *claim* is a git branch  claim/<KEY>  on the shared remote. The branch tip is an empty
commit whose message carries the owner (machine + session). Why git, not Jira:
  * `git push` of a new commit to an existing branch is rejected unless it is a
    fast-forward, so two sessions racing for the same key cannot both win (true CAS).
  * heartbeat = another commit on top of the tip;
  * release / reap / yield = a RELEASE commit on top of the tip (message carries `Claim-Released:`),
    pushed as a fast-forward like a heartbeat. A branch whose tip is a release commit is a free key:
    it is not listed, not counted as WIP, and the next acquire builds on that tip. Nothing deletes a
    branch here, because the GitHub proxy of Claude Code cloud sessions refuses branch deletion (D80);
    `cleanup` (run by the scheduled workflow claim-cleanup.yml) deletes released branches later;
  * staleness = age of the tip commit (committer time).
Keys starting with "_" are system leases that use the same mechanism but are not counted
as WIP:  _lead  (lead lease)   _session-<machine>  (one active session per machine).

Never touches the working tree or the current branch (uses commit-tree + push only).
Output: one JSON object on stdout. Exit codes:
  0 ok   1 error   2 held by someone else   3 WIP limit   4 not the owner / lost
  5 not stale (takeover refused)
Stdlib only. Time can be faked for tests with SDLC_CLAIM_NOW=<epoch seconds>.
"""
import argparse, json, os, re, subprocess, sys, time, uuid

PREFIX = "refs/heads/claim/"
TRACK = "refs/claims/"          # local tracking namespace, fetched with prune
EXIT = {"ok": 0, "error": 1, "held": 2, "wip": 3, "lost": 4, "fresh": 5}


def now():
    return int(os.environ.get("SDLC_CLAIM_NOW") or time.time())


def out(obj, code=0):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.exit(code)


def fail(msg, code=1, **kw):
    out(dict(ok=False, error=msg, **kw), code)


def git(a, *args, check=True, env=None, input=None):
    e = dict(os.environ)
    if env:
        e.update(env)
    r = subprocess.run(["git", "-C", a.repo, *args], capture_output=True, text=True, env=e, input=input)
    if check and r.returncode != 0:
        fail("git %s failed: %s" % (" ".join(args[:2]), (r.stderr or r.stdout).strip()))
    return r


# ---------- minimal flat "key: value" config (config/topology.yaml is kept flat on purpose) ----------
def load_topology(a):
    cfg = {}
    p = a.config or os.path.join(a.repo, "config", "topology.yaml")
    if os.path.isfile(p):
        for line in open(p, encoding="utf-8"):
            line = line.split("#", 1)[0].strip()
            m = re.match(r"^([A-Za-z_][\w]*)\s*:\s*(.*)$", line)
            if m and m.group(2) != "":
                v = m.group(2).strip().strip("'\"")
                cfg[m.group(1)] = int(v) if re.fullmatch(r"-?\d+", v) else v
    return cfg


def setting(a, cfg, flag, key, default):
    v = getattr(a, flag, None)
    if v is not None:
        return v
    return cfg.get(key, default)


# ---------- claim records ----------
def sys_key(key):
    return key.startswith("_")


def parse_msg(body):
    d = dict(re.findall(r"^Claim-([A-Za-z]+):\s*(.*)$", body, re.M))
    meta = dict(re.findall(r"^Claim-Meta-([A-Za-z0-9_]+):\s*(.*)$", body, re.M))
    return {"key": d.get("Key"), "machine": d.get("Machine"), "session": d.get("Session"),
            "started": int(d["Started"]) if d.get("Started", "").isdigit() else None, "meta": meta,
            "released": "Released" in d}


RELEASED = {}                   # key -> record of a claim branch whose tip is a release commit (filled by read_claims)


def fetch(a):
    r = git(a, "fetch", "-q", "--prune", a.remote, "+refs/heads/claim/*:%s*" % TRACK, check=False)
    if r.returncode != 0 and "couldn't find remote ref" not in r.stderr:
        fail("fetch failed: " + r.stderr.strip())


def read_claims(a):
    """Return {key: record} for every HELD claim on the remote (after fetch). Released tips go to RELEASED."""
    fetch(a)
    RELEASED.clear()
    r = git(a, "for-each-ref", "--format=%(refname)%00%(objectname)%00%(committerdate:unix)%00%(contents)%01", TRACK)
    res = {}
    for chunk in r.stdout.split("\x01"):
        chunk = chunk.strip("\n")
        if not chunk:
            continue
        ref, sha, ct, body = (chunk.split("\x00", 3) + ["", "", "", ""])[:4]
        key = ref[len(TRACK):]
        rec = parse_msg(body)
        rec.update(key=key, sha=sha, tip_time=int(ct), age_s=now() - int(ct))
        if rec["started"] is None:
            rec["started"] = int(ct)
        if rec["released"]:
            RELEASED[key] = rec
            continue
        res[key] = rec
    return res


def view(rec, stale_s):
    v = {"key": rec["key"], "machine": rec["machine"], "session": rec["session"], "sha": rec["sha"][:10],
         "age_min": round(rec["age_s"] / 60, 1), "stale": rec["age_s"] > stale_s, "started": rec["started"]}
    if rec.get("meta"):
        v["meta"] = rec["meta"]
    return v


def stale_seconds(a, cfg, key):
    if key == "_lead":
        return 60 * setting(a, cfg, "lead_stale_minutes", "lead_stale_minutes", 15)
    return 60 * setting(a, cfg, "stale_minutes", "claim_stale_minutes", 60)


def meta_args(a, inherit=None):
    """--meta k=v (repeatable) merged over the previous tip's meta; e.g. a session's gates.yaml hash."""
    m = dict(inherit or {})
    for kv in getattr(a, "meta", None) or []:
        k, _, v = kv.partition("=")
        if not re.fullmatch(r"[A-Za-z0-9_]+", k) or "\n" in v:
            fail("bad --meta %r (use key=value, key = letters/digits/_)" % kv)
        m[k] = v
    return m


def mine(rec, a):
    return rec["machine"] == a.machine and rec["session"] == a.session


def make_commit(a, key, parent, started, meta=None, released=False):
    """Empty commit (same tree as parent) carrying the claim record (or, released=True, its release). Unique SHA via nonce."""
    tree = git(a, "rev-parse", parent + "^{tree}").stdout.strip()
    machine, session = getattr(a, "machine", None) or "reaper", getattr(a, "session", None) or "reaper"
    msg = ("%s %s %s/%s\n\nClaim-Key: %s\nClaim-Machine: %s\nClaim-Session: %s\nClaim-Started: %d\nClaim-Nonce: %s\n"
           % ("release" if released else "claim", key, machine, session, key, machine, session, started, uuid.uuid4().hex[:12]))
    if released:
        msg += "Claim-Released: %d\n" % now()
    for k, v in sorted((meta or {}).items()):
        msg += "Claim-Meta-%s: %s\n" % (k, v)
    ts ="%d +0000" % now()
    env = {"GIT_AUTHOR_NAME": "sdlc-agent-" + machine, "GIT_COMMITTER_NAME": "sdlc-agent-" + machine,
           "GIT_AUTHOR_EMAIL": "claim@sdlc.invalid", "GIT_COMMITTER_EMAIL": "claim@sdlc.invalid",
           "GIT_AUTHOR_DATE": ts, "GIT_COMMITTER_DATE": ts}
    return git(a, "commit-tree", tree, "-p", parent, env=env, input=msg).stdout.strip()


def push(a, sha, key):
    """Push without force. False = rejected (someone else moved/created the ref first)."""
    r = git(a, "push", "-q", a.remote, "%s:%s%s" % (sha, PREFIX, key), check=False)
    if r.returncode == 0:
        return True
    if any(s in r.stderr for s in ("rejected", "non-fast-forward", "fetch first", "already exists", "stale info")):
        return False
    fail("push failed: " + r.stderr.strip())


def base_ref(a):
    r = git(a, "fetch", "-q", a.remote, a.base, check=False)
    if r.returncode != 0:
        fail("cannot fetch base branch %s/%s: %s" % (a.remote, a.base, r.stderr.strip()))
    return "FETCH_HEAD"


def require_ident(a):
    if not (a.machine and a.session):
        fail("--machine and --session are required (they identify the owner)")
    for v in (a.machine, a.session):
        if not re.fullmatch(r"[A-Za-z0-9._-]+", v):
            fail("machine/session may only contain letters, digits . _ -  (got %r)" % v)
    if not re.fullmatch(r"[A-Za-z0-9._-]+", a.key):
        fail("invalid key %r" % a.key)


# ---------- commands ----------
def cmd_acquire(a):
    require_ident(a)
    cfg = load_topology(a)
    claims = read_claims(a)
    stale_s = stale_seconds(a, cfg, a.key)
    cur = claims.get(a.key)
    if cur:
        if mine(cur, a):
            out(dict(ok=True, action="already-mine", claim=view(cur, stale_s)))
        if cur["age_s"] > stale_s and a.steal_stale:
            return takeover_now(a, cur, stale_s)
        fail("held", 2, holder=view(cur, stale_s), hint="takeover is allowed only when stale (or --steal-stale)")
    if not sys_key(a.key):
        per_m = setting(a, cfg, "wip_session", "wip_per_session", 2)
        glob = setting(a, cfg, "wip_global", "wip_global", 0)   # 0 / absent = no global cap
        normal = [c for k, c in claims.items() if not sys_key(k)]
        own = [c for c in normal if c["machine"] == a.machine]
        if per_m and len(own) >= per_m:
            fail("wip-session-full", 3, limit=per_m, holding=sorted(c["key"] for c in own))
        if glob and len(normal) >= glob:
            fail("wip-global-full", 3, limit=glob, holding=sorted(c["key"] for c in normal))
    started = now()
    parent = RELEASED[a.key]["sha"] if a.key in RELEASED else base_ref(a)   # a released branch is reused: fast-forward on its tip
    sha = make_commit(a, a.key, parent, started, meta_args(a))
    if not push(a, sha, a.key):
        claims = read_claims(a)
        fail("held", 2, holder=view(claims[a.key], stale_s) if a.key in claims else None, race=True)
    glob = setting(a, cfg, "wip_global", "wip_global", 0)
    if glob and not sys_key(a.key):
        # Different keys never collide on push, so two sessions can both slip under the cap at the
        # same moment. Settle briefly, then recount: the claim ranked after the cap yields.
        time.sleep(setting(a, cfg, "settle", "claim_settle_seconds", 3))
        if over_cap(a, glob, read_claims(a)):
            release_on(a, a.key, sha)
            fail("wip-global-race-lost", 3, limit=glob, note="over the global cap after concurrent claims; yielded")
    out(dict(ok=True, action="acquired", key=a.key, sha=sha[:10], machine=a.machine, session=a.session))


def over_cap(a, glob, claims):
    """True if my claim is ranked outside the first `glob` claims (order: started, machine, key)."""
    normal = sorted((c for k, c in claims.items() if not sys_key(k)),
                    key=lambda c: (c["started"], c["machine"] or "", c["key"]))
    return a.key not in [c["key"] for c in normal[:glob]]


def takeover_now(a, cur, stale_s):
    """Build on the old tip -> a fast-forward, so concurrent takeovers/heartbeats cannot both win."""
    sha = make_commit(a, a.key, cur["sha"], now(), meta_args(a))
    if not push(a, sha, a.key):
        claims = read_claims(a)
        fail("held", 2, holder=view(claims[a.key], stale_s) if a.key in claims else None, race=True)
    out(dict(ok=True, action="took-over", key=a.key, previous=dict(machine=cur["machine"], session=cur["session"],
                                                                     age_min=round(cur["age_s"] / 60, 1)),
             sha=sha[:10]))


def cmd_takeover(a):
    require_ident(a)
    cfg = load_topology(a)
    cur = read_claims(a).get(a.key)
    if not cur:
        fail("no such claim (use acquire)", 4)
    stale_s = stale_seconds(a, cfg, a.key)
    if mine(cur, a):
        out(dict(ok=True, action="already-mine"))
    same_machine = cur["machine"] == a.machine and a.same_machine
    if cur["age_s"] <= stale_s and not same_machine:
        fail("not-stale", 5, holder=view(cur, stale_s), hint="owner heartbeat is recent")
    takeover_now(a, cur, stale_s)


def cmd_heartbeat(a):
    require_ident(a)
    claims = read_claims(a)
    cur = claims.get(a.key)
    if not cur or not mine(cur, a):
        fail("lost", 4, holder=(view(cur, 1) if cur else None), hint="claim is gone or owned by someone else: stop work on it")
    glob = setting(a, load_topology(a), "wip_global", "wip_global", 0)
    if glob and not sys_key(a.key) and over_cap(a, glob, claims):  # residual race that acquire's settle window missed
        release_on(a, a.key, cur["sha"])
        fail("wip-global-over", 3, limit=glob, hint="global cap exceeded by a concurrent claim; this claim was released: stop work on it")
    sha = make_commit(a, a.key, cur["sha"], cur["started"], meta_args(a, cur.get("meta")))
    if not push(a, sha, a.key):
        fail("lost", 4, race=True, hint="someone moved the claim (takeover): stop work on it")
    out(dict(ok=True, action="heartbeat", key=a.key, sha=sha[:10]))


def release_on(a, key, sha):
    """Release = a release commit on top of the observed tip, pushed as a fast-forward (fails if the tip moved meanwhile)."""
    return push(a, make_commit(a, key, sha, now(), released=True), key)


def cmd_release(a):
    require_ident(a)
    cur = read_claims(a).get(a.key)
    if not cur:
        out(dict(ok=True, action="already-released"))
    if not mine(cur, a):
        fail("lost", 4, holder=view(cur, 1), hint="not yours; use reap if it is stale")
    if not release_on(a, a.key, cur["sha"]):
        fail("lost", 4, race=True)
    out(dict(ok=True, action="released", key=a.key))


def cmd_reap(a):
    """Lead housekeeping: release a stale claim of someone else (fast-forward on the observed tip)."""
    cfg = load_topology(a)
    cur = read_claims(a).get(a.key)
    if not cur:
        out(dict(ok=True, action="already-released"))
    stale_s = stale_seconds(a, cfg, a.key)
    if cur["age_s"] <= stale_s:
        fail("not-stale", 5, holder=view(cur, stale_s))
    if not release_on(a, a.key, cur["sha"]):
        fail("lost", 4, race=True, hint="owner heartbeat or takeover happened meanwhile")
    out(dict(ok=True, action="reaped", key=a.key, was=dict(machine=cur["machine"], session=cur["session"])))


def cmd_list(a):
    cfg = load_topology(a)
    claims = read_claims(a)
    rows = sorted((view(c, stale_seconds(a, cfg, k)) for k, c in claims.items()), key=lambda r: r["key"])
    normal = [r for r in rows if not sys_key(r["key"])]
    per_m = {}
    for r in normal:
        per_m[r["machine"]] = per_m.get(r["machine"], 0) + 1
    out(dict(ok=True, claims=rows, wip_total=len(normal), wip_by_machine=per_m,
             lead=next((r for r in rows if r["key"] == "_lead"), None)))


def cmd_cleanup(a):
    """Delete claim branches whose tip is a release commit older than --min-age-minutes, each with a lease on that tip
    (a branch re-acquired meanwhile is left alone). Run by .github/workflows/claim-cleanup.yml; needs delete rights."""
    read_claims(a)
    deleted, kept = [], []
    for key, rec in sorted(RELEASED.items()):
        if rec["age_s"] < 60 * a.min_age_minutes:
            kept.append(key)
            continue
        r = git(a, "push", "-q", a.remote, "--force-with-lease=%s%s:%s" % (PREFIX, key, rec["sha"]), "--delete", PREFIX + key, check=False)
        (deleted if r.returncode == 0 else kept).append(key)
    out(dict(ok=True, action="cleanup", deleted=deleted, kept=kept))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", default=".", help="git working copy (default: cwd)")
    p.add_argument("--remote", default="origin")
    p.add_argument("--base", default="main", help="branch the claim commit is built on")
    p.add_argument("--config", help="flat topology file (default: <repo>/config/topology.yaml)")
    s = p.add_subparsers(dest="cmd", required=True)

    def sub(name, fn, key=True, ident=True, **kw):
        sp = s.add_parser(name, **kw)
        sp.set_defaults(fn=fn)
        if key:
            sp.add_argument("key", help="ticket key, or _lead / _session-<machine>")
        if ident:
            sp.add_argument("--machine"); sp.add_argument("--session")
            sp.add_argument("--meta", action="append", metavar="K=V", help="extra key=value stored in the claim commit (heartbeats keep it)")
        sp.add_argument("--stale-minutes", type=int, dest="stale_minutes")
        sp.add_argument("--lead-stale-minutes", type=int, dest="lead_stale_minutes")
        return sp
    sp = sub("acquire", cmd_acquire)
    sp.add_argument("--wip-session", type=int, help="max claims per machine (default 2)")
    sp.add_argument("--wip-global", type=int, help="max claims across all machines (0/absent = unlimited)")
    sp.add_argument("--steal-stale", action="store_true", help="if the current claim is stale, take it over")
    sp.add_argument("--settle", type=int, help="seconds to wait before the global-cap recount (default 3)")
    sp = sub("takeover", cmd_takeover)
    sp.add_argument("--same-machine", action="store_true", help="also allowed if the old owner is this machine (dead session)")
    sp = sub("heartbeat", cmd_heartbeat)
    sp.add_argument("--wip-global", type=int, help="same value as acquire; a claim over the cap releases itself")
    sub("release", cmd_release)
    sub("reap", cmd_reap, ident=False)
    sub("list", cmd_list, key=False, ident=False)
    sp = sub("cleanup", cmd_cleanup, key=False, ident=False)
    sp.add_argument("--min-age-minutes", type=int, default=10, dest="min_age_minutes")
    a = p.parse_args()
    a.repo = os.path.abspath(a.repo)
    a.fn(a)


if __name__ == "__main__":
    main()
