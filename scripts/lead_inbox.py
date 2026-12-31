#!/usr/bin/env python3
"""lead_inbox.py -- the lead's inbox: detect worker comments and human replies the lead has not answered (XAIOS-132).

  python scripts/lead_inbox.py [--repo .] [--no-record]

Four item kinds (a "lead comment" is a gate report or a comment whose agent-id prefix `[machine/session]` is the
holder of the `_lead` claim; an "AI account" is a jira_account_id listed in config/agents.yaml):
  ready_for_gate    a comment by a non-lead containing "ready for gate G1|G2" with no LATER comment starting
                    `[GATE REPORT G1|G2]`, while the ticket is not Awaiting Gate / Done
  human_reply       an open ticket labelled human-input or spec-pr with a comment by a non-AI account and no later lead comment
                    (lead unknown: no later AI comment)
  worker_request    a comment by an AI account that is not the lead, addressed to the lead ("請 lead", or "lead" together
                    with reap / release / decide), with no later lead comment
  stale_claim_done  claim.py list shows a stale claim held by ANOTHER machine than the lead's, on a ticket that is Done
Age = minutes since the comment was created (claim: minutes since the claim went stale, i.e. last heartbeat + claim_stale_minutes
of config/topology.yaml; before that moment claim.py refuses to reap it, so the lead cannot be late yet; XAIOS-138).
OVERDUE = more than OVERDUE_MINUTES.

Output: one JSON object on stdout {items[], overdue, lead, check_failed, ...}. Exit codes:
  0 clean (no overdue item)   1 at least one overdue item   3 the check itself failed (Jira or claims unreachable) and
  nothing overdue was found: that is NEVER reported as a clean inbox, `check_failed` carries the reason.
Reads Jira (read only) and the claim branches. Side effects, both local: the first time an overdue item is seen a `lead_miss`
event is written with scripts/emit_event.py and remembered in .tmp/lead_inbox/state.json so it is recorded once per item
(item key = ticket:comment-id:kind). `--no-record` turns both off.

Test seams (never set in production): $LEAD_INBOX_FIXTURE = JSON file {tickets, claims, fail_jira, fail_claims};
$LEAD_INBOX_NOW = epoch seconds; $LEAD_INBOX_OVERDUE_MINUTES; $SDLC_JIRA_CMD = command line replacing jira.py.
Stdlib only.
"""
import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, wait
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import miniyaml  # noqa: E402

# ---- technical constants: the one place -------------------------------------------------------------------------
OVERDUE_MINUTES = 20          # an unanswered item is overdue after this many minutes (owner decision 2026-12-29, XAIOS-245; was 10, user decision 2026-12-10)
FREEZE_THRESHOLD = 3          # lead_miss events in one session that freeze the lead
CACHE_TTL_SECONDS = 60        # the hooks reuse a scan result this long (a failed scan too: a "negative cache", so a slow Jira stalls once, not per call)
SCAN_DEADLINE_SECONDS = 40    # the whole scan (claims + every Jira call) must end before this; the hook timeout is 60 s
LOOKBACK_HOURS = 48           # comments older than this are history, not inbox (also bounds the Jira reads)
EXIT_OK, EXIT_OVERDUE, EXIT_CHECK_FAILED = 0, 1, 3

KINDS = ("ready_for_gate", "human_reply", "worker_request", "stale_claim_done")
HUMAN_LABELS = ("human-input", "spec-pr")
AWAITING = {"Awaiting Gate"}
DONE_DEFAULT = {"Done", "完成"}
READY_RE = re.compile(r"ready\s+for\s+gate\s+g([12])", re.I)
# an EXPLICIT request to the lead: "請 lead ...", "lead 請 ...", "ask(ing) the lead", "lead, please", or "lead:" opening a sentence
# followed by a verb. Merely mentioning the lead ("I released my claim, lead can merge") is not a request.
REQUEST_RE = re.compile(r"請\s*lead|lead\s*請|\bask(?:ing)?\s+(?:the\s+)?lead\b|\blead\b\s*,?\s+please\b|(?:^|[.!?。\n])\s*lead\s*[:：]\s*[A-Za-z一-鿿]", re.I)
AGENT_ID_RE = re.compile(r"\[([A-Za-z0-9._-]+/[A-Za-z0-9._-]+)\]")


def overdue_minutes():
    try:
        return float(os.environ.get("LEAD_INBOX_OVERDUE_MINUTES") or OVERDUE_MINUTES)
    except ValueError:
        return float(OVERDUE_MINUTES)


def now_epoch():
    return float(os.environ.get("LEAD_INBOX_NOW") or time.time())


# ---- clients (injectable) ---------------------------------------------------------------------------------------
class CheckFailed(Exception):
    pass


_DEADLINE = [None]            # monotonic time at which the running scan must stop (None outside a scan)


def scan_budget():
    try:
        return float(os.environ.get("LEAD_INBOX_SCAN_DEADLINE") or SCAN_DEADLINE_SECONDS)
    except ValueError:
        return float(SCAN_DEADLINE_SECONDS)


def remaining():
    """Seconds left of the scan budget (90 outside a scan); raises CheckFailed once it is used up."""
    if _DEADLINE[0] is None:
        return 90.0
    left = _DEADLINE[0] - time.monotonic()
    if left <= 0:
        raise CheckFailed("scan deadline (%gs) exceeded" % scan_budget())
    return left


def within_deadline(fn, *args):
    """Run fn in a worker thread and give up when the scan budget is gone (a hung client must not hold the hook past its timeout)."""
    ex = ThreadPoolExecutor(max_workers=1)
    fut = ex.submit(fn, *args)
    try:
        return fut.result(timeout=remaining())
    except FutureTimeout:
        raise CheckFailed("scan deadline (%gs) exceeded" % scan_budget())
    finally:
        ex.shutdown(wait=False)


class JiraCli:
    """Reads Jira through jira-skill only. Raises CheckFailed on any problem."""

    def __init__(self, cmd=None):
        self.cmd = cmd or os.environ.get("SDLC_JIRA_CMD") or None

    def _run(self, *args):
        base = shlex.split(self.cmd, posix=True) if self.cmd else [sys.executable, os.path.expanduser("~/.ai-skills/jira/scripts/jira.py")]
        try:
            r = subprocess.run(base + list(args), capture_output=True, timeout=min(90, remaining()))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CheckFailed("jira unreachable: %s" % type(exc).__name__)
        text = r.stdout.decode("utf-8", errors="replace").replace("\r", "")
        if r.returncode != 0:
            raise CheckFailed("jira.py %s failed (exit %d): %s" % (args[0], r.returncode, (r.stderr.decode("utf-8", "replace") or text).strip()[:120]))
        try:
            return json.loads(text)
        except ValueError:
            raise CheckFailed("jira.py %s: output is not JSON" % args[0])

    def search(self, jql):
        d = self._run("search", jql, "--all")   # jira.py returns only 20 rows without it, and a dropped ticket is a missed item
        return d if isinstance(d, list) else d.get("issues", [])

    def get(self, key):
        try:
            return self._run("get", key, "--comments", "--ids", "--times", "--history")
        except CheckFailed as exc:
            if "usage" not in str(exc).lower() and "unrecognized" not in str(exc).lower():
                raise
            # an older jira-skill rejects --history: read once more without it; status changes then cannot clear an item
            return dict(self._run("get", key, "--comments", "--ids", "--times"), history_unavailable=True)


def slow(seconds):
    """Test seam: a slow Jira. Like a subprocess with a timeout, the wait ends when the scan budget is gone."""
    d = float(seconds or 0)
    if d > 0:
        left = remaining()
        time.sleep(min(d, left))
        if d > left:
            raise CheckFailed("scan deadline (%gs) exceeded (slow jira, fixture)" % scan_budget())


class FixtureJira:
    def __init__(self, data):
        self.data = data

    def search(self, jql):
        slow(self.data.get("delay_jira"))
        if self.data.get("fail_jira"):
            raise CheckFailed("jira unreachable (fixture)")
        out = []
        for k, t in self.data.get("tickets", {}).items():
            if "human-input" in jql:
                if set(t.get("labels") or []) & set(HUMAN_LABELS):
                    out.append({"key": k, "status": t.get("status")})
            else:
                out.append({"key": k, "status": t.get("status")})
        return out

    def get(self, key):
        slow(self.data.get("delay_jira"))
        if self.data.get("fail_jira"):
            raise CheckFailed("jira unreachable (fixture)")
        t = self.data.get("tickets", {}).get(key)
        if t is None:
            raise CheckFailed("no such ticket %s (fixture)" % key)
        return dict(t, key=key)


def claims_via_script(repo):
    def fn():
        try:
            r = subprocess.run([sys.executable, os.path.join(HERE, "claim.py"), "--repo", repo, "list"], capture_output=True, timeout=min(90, remaining()))
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise CheckFailed("claim.py list not runnable: %s" % type(exc).__name__)
        try:
            d = json.loads(r.stdout.decode("utf-8", "replace").strip().splitlines()[-1])
        except (ValueError, IndexError):
            raise CheckFailed("claim.py list: no JSON (%s)" % r.stderr.decode("utf-8", "replace").strip()[:100])
        if not d.get("ok"):
            raise CheckFailed("claim.py list: %s" % d.get("error"))
        return d
    return fn


def claims_fixture(data):
    def fn():
        if data.get("fail_claims"):
            raise CheckFailed("claims unreachable (fixture)")
        d = data.get("claims") or {"ok": True, "claims": [], "lead": None}
        lead = d.get("lead")
        if isinstance(lead, dict) and "started" not in lead:
            lead["started"] = 1.0           # fixture default: the lead has held `_lead` since long before any comment ("started": null = unknown)
        return d
    return fn


def build_clients(repo):
    fx = os.environ.get("LEAD_INBOX_FIXTURE")
    if fx:
        with open(fx, encoding="utf-8") as f:
            data = json.load(f)
        return FixtureJira(data), claims_fixture(data)
    return JiraCli(), claims_via_script(repo)


# ---- config -----------------------------------------------------------------------------------------------------
def claim_stale_minutes(repo):
    """config/topology.yaml claim_stale_minutes (claim.py's default 60 when unreadable)."""
    try:
        v = (miniyaml.load(os.path.join(repo, "config", "topology.yaml")) or {}).get("claim_stale_minutes")
        return float(v) if v is not None else 60.0
    except (OSError, ValueError, TypeError):
        return 60.0


def load_config(repo):
    """(AI account ids, Done status names). Nothing hardcoded: config/agents.yaml and project-profile.yaml."""
    ai, done = set(), set(DONE_DEFAULT)
    try:
        ag = miniyaml.load(os.path.join(repo, "config", "agents.yaml")) or {}
        ai = {str(a.get("jira_account_id")) for a in (ag.get("agents") or []) if a.get("jira_account_id")}
    except (OSError, ValueError):
        pass
    try:
        pr = miniyaml.load(os.path.join(repo, "project-profile.yaml")) or {}
        d = ((pr.get("jira") or {}).get("states") or {}).get("Done")
        if d:
            done.add(str(d))
    except (OSError, ValueError):
        pass
    return ai, done


# ---- helpers ----------------------------------------------------------------------------------------------------
def parse_time(s):
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            return datetime.strptime(s, fmt).timestamp()
        except (ValueError, TypeError):
            pass
    return None


def first_lines(text, n=2):
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip()][:n]


def agent_id(text):
    for ln in first_lines(text):
        m = AGENT_ID_RE.search(ln)
        if m:
            return m.group(1)
    return None


def gate_report_gate(text):
    ls = first_lines(text, 1)
    m = re.match(r"\[GATE REPORT (G\w+)\]", ls[0]) if ls else None
    return m.group(1).upper() if m else None


def is_lead_comment(c, lead_id):
    text = c.get("text") or ""
    if gate_report_gate(text):
        return True
    return bool(lead_id) and agent_id(text) == lead_id


def lead_id_of(claims):
    lead = (claims or {}).get("lead")
    if lead and lead.get("machine") and lead.get("session"):
        return "%s/%s" % (lead["machine"], lead["session"])
    return None


def sorted_comments(t):
    cs = []
    for c in t.get("comments") or []:
        ts = parse_time(c.get("created") or c.get("updated") or "")
        cs.append(dict(c, _t=ts if ts is not None else 0.0))
    cs.sort(key=lambda c: (c["_t"], str(c.get("id"))))
    return cs


def make_item(ticket, c, kind, now, summary, since=None):
    """The clock of an item starts at the later of the comment and the moment THIS lead session took the lead: a new lead is not
    charged for what was already waiting before it existed (it must still handle it, but only the time it held `_lead` counts)."""
    start = max(c["_t"], since or 0.0)
    minutes = max(0.0, (now - start) / 60.0)
    return {"key": "%s:%s:%s" % (ticket, c.get("id"), kind), "ticket": ticket, "comment_id": str(c.get("id")), "kind": kind,
            "author": c.get("author"), "created_epoch": start, "comment_epoch": c["_t"], "minutes": round(minutes, 1), "summary": summary[:80]}


# ---- detection (pure given the clients) -------------------------------------------------------------------------
def status_moved_since(t, since, current, lead_account):
    """True when the LEAD moved the ticket after the comment: the first status change made by the lead's Jira account after `since`
    started from something other than the current status (Jira change history, `jira.py get --history`, timestamps with offsets).
    A worker moving its own ticket after writing "ready for gate" never clears its own item."""
    if not lead_account:
        return False
    moves = []
    for h in t.get("history") or []:
        if str(h.get("by")) != lead_account:
            continue
        at = parse_time(h.get("at") or "")
        for ch in h.get("changes") or []:
            if str(ch.get("field", "")).lower() == "status" and at is not None and at > since:
                moves.append((at, ch.get("from")))
    return bool(moves) and sorted(moves)[0][1] != current


def detect_ticket(key, t, now, ai, done, lead_id, human_ticket, since=None, lead_account=None):
    items, status = [], t.get("status")
    if status in done:
        return items
    allc = sorted_comments(t)
    cs = [c for c in allc if c["_t"] >= now - LOOKBACK_HOURS * 3600]
    if status not in AWAITING:
        seen_gates = set()
        for c in cs:
            m = READY_RE.search(c.get("text") or "")
            if not m or is_lead_comment(c, lead_id):
                continue
            gate = "G" + m.group(1)
            if gate in seen_gates:
                continue
            later = allc[allc.index(c) + 1:]
            if any(gate_report_gate(x.get("text")) == gate or (lead_id and agent_id(x.get("text")) == lead_id) for x in later):
                continue                                 # answered: a gate report, or any comment of the lead after the ready comment
            if status_moved_since(t, c["_t"], status, lead_account):
                continue                                 # the ticket left the status it had at the ready comment: the lead acted on it
            seen_gates.add(gate)
            items.append(make_item(key, c, "ready_for_gate", now, "ready for gate %s" % gate, since))
    if human_ticket:
        # Only an AI account can answer: a human reply that quotes the lead's comment carries the lead's agent-id too.
        # Without a lead_id the lead's comments cannot be recognised, so any AI comment answers: otherwise every answered reply
        # would reappear and get_result() would record it as a miss of the last known lead.
        answers = [i for i, c in enumerate(allc) if str(c.get("authorId")) in ai and (not lead_id or is_lead_comment(c, lead_id))]
        for c in allc[max(answers or [-1]) + 1:]:
            if str(c.get("authorId")) not in ai and c["_t"] >= now - LOOKBACK_HOURS * 3600:
                items.append(make_item(key, c, "human_reply", now, "reply by %s" % c.get("author"), since))
                break
    for c in cs:
        if str(c.get("authorId")) not in ai or is_lead_comment(c, lead_id) or READY_RE.search(c.get("text") or ""):
            continue
        if not REQUEST_RE.search(c.get("text") or ""):
            continue
        later = allc[allc.index(c) + 1:]
        if any(is_lead_comment(x, lead_id) for x in later):
            continue
        items.append(make_item(key, c, "worker_request", now, (c.get("text") or "").strip().replace("\n", " "), since))
    return items


def scan(jira, claims_fn, ai, done, now, first_seen=None, lead_accounts=None):
    """Return the inbox. Never raises: a failing client sets check_failed (and the items found so far stay)."""
    res = {"items": [], "check_failed": None, "lead": None, "scanned_at": now, "overdue_minutes": overdue_minutes()}
    failures = []
    _DEADLINE[0] = time.monotonic() + scan_budget()
    try:
        return scan_inner(res, failures, jira, claims_fn, ai, done, now, first_seen, lead_accounts)
    finally:
        _DEADLINE[0] = None


def scan_inner(res, failures, jira, claims_fn, ai, done, now, first_seen, lead_accounts):
    try:
        claims = within_deadline(claims_fn)
    except CheckFailed as exc:
        claims = None
        failures.append(str(exc))
    lead = (claims or {}).get("lead")
    res["lead"] = {"machine": lead.get("machine"), "session": lead.get("session")} if lead else None
    lead_id = lead_id_of(claims)
    since = None
    if lead_id:
        # when this session took `_lead`: the claim's start; failing that (old claim.py, fixture) the first time this session scanned
        started = lead.get("started")
        since = float(started) if isinstance(started, (int, float)) and started > 0 else (first_seen(lead_id, now) if first_seen else None)
        res["lead"]["since"] = since
    try:
        open_t = within_deadline(jira.search, 'project = XAIOS AND statusCategory != Done AND updated >= -%dd' % (LOOKBACK_HOURS // 24))
        human_t = within_deadline(jira.search, "project = XAIOS AND labels in (human-input, spec-pr) AND statusCategory != Done")
    except CheckFailed as exc:
        open_t, human_t = [], []
        failures.append(str(exc))
    human_keys = {i["key"] for i in human_t}
    done_claims = []
    for c in (claims or {}).get("claims", []):
        if not c.get("stale") or str(c.get("key", "")).startswith("_"):
            continue
        if lead and c.get("machine") == lead.get("machine"):
            continue
        done_claims.append(c)
    keys = sorted({i["key"] for i in open_t} | human_keys | {c["key"] for c in done_claims})

    def fetch(k):
        try:
            return k, jira.get(k), None
        except CheckFailed as exc:
            return k, None, str(exc)

    ex = ThreadPoolExecutor(max_workers=6)
    futs = {k: ex.submit(fetch, k) for k in keys}
    try:
        wait(list(futs.values()), timeout=max(0.0, _DEADLINE[0] - time.monotonic()))
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    got = [f.result() if f.done() and not f.cancelled() else (k, None, "scan deadline (%gs) exceeded" % scan_budget()) for k, f in futs.items()]
    tickets = {}
    for k, t, err in got:
        if err:
            failures.append("%s: %s" % (k, err))
        else:
            tickets[k] = t
    wanted = {i["key"] for i in open_t} | human_keys
    for k in sorted(wanted & set(tickets)):
        res["items"] += detect_ticket(k, tickets[k], now, ai, done, lead_id, k in human_keys, since, (lead_accounts or {}).get(lead.get('machine')) if lead else None)
    stale_min = claim_stale_minutes(os.path.join(HERE, os.pardir))
    for c in done_claims:
        t = tickets.get(c["key"])
        if t and t.get("status") in done:
            waited = max(0.0, float(c.get("age_min") or 0) - stale_min)   # the wait starts when the claim went stale (XAIOS-138)
            res["items"].append({"key": "%s:claim-%s:stale_claim_done" % (c["key"], c.get("sha")), "ticket": c["key"], "comment_id": "claim-%s" % c.get("sha"),
                                 "kind": "stale_claim_done", "author": "%s/%s" % (c.get("machine"), c.get("session")),
                                 "created_epoch": now - waited * 60, "minutes": waited,
                                 "summary": "stale claim on a Done ticket held by %s/%s" % (c.get("machine"), c.get("session"))})
    if any(t.get("history_unavailable") for t in tickets.values()):
        res["notes"] = ["jira.py has no --history: status changes cannot clear a ready item (comment-only rule)"]
    if failures:
        res["check_failed"] = "; ".join(failures)[:300]
    return finish(res, now)


def finish(res, now):
    """(Re)compute ages and the overdue flags; used again on a cached result."""
    thr = overdue_minutes()
    for it in res["items"]:
        it["minutes"] = round(max(0.0, (now - it["created_epoch"]) / 60.0), 1)
        it["overdue"] = it["minutes"] > thr
    res["overdue_minutes"] = thr
    res["overdue"] = [it["key"] for it in res["items"] if it["overdue"]]
    res["oldest_minutes"] = max([it["minutes"] for it in res["items"]] or [0])
    return res


# ---- recording (lead_miss) --------------------------------------------------------------------------------------
def state_dir(repo):
    return os.path.join(repo, ".tmp", "lead_inbox")


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            v = json.load(f)
        return v if isinstance(v, type(default)) else default
    except (OSError, ValueError):
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def local_identity():
    """(machine, session|None) of THIS Claude session from its launch environment; machine None = unknown."""
    return os.environ.get("SDLC_MACHINE_ID") or None, os.environ.get("SDLC_SESSION_ID") or None


def is_lead_session(res):
    # SDLC_SESSION_ID unset => any session on the lead's machine counts as the lead: the `_session-<machine>` lease allows ONE SDLC
    # session per machine, so a worker session cannot share the lead's machine.
    lead, (m, s) = res.get("lead"), local_identity()
    return bool(lead and m and lead.get("machine") == m and (s is None or lead.get("session") == s))


def event_misses(repo):
    """{item key: (session, epoch)} of every lead_miss event on disk (flushed and buffered)."""
    out = {}
    for sub in (("metrics", "events"), (".tmp", "events")):
        d = os.path.join(repo, *sub)
        if not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            if not name.endswith(".jsonl"):
                continue
            try:
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    for ln in f:
                        if '"lead_miss"' not in ln:
                            continue
                        try:
                            e = json.loads(ln)
                        except ValueError:
                            continue
                        if e.get("event") != "lead_miss":
                            continue
                        dd = e.get("data") or {}
                        k = dd.get("item") or "%s:%s:%s" % (e.get("ticket"), dd.get("kind"), e.get("ts"))
                        ts = parse_time((e.get("ts") or "").replace("Z", "+0000")) or 0.0
                        out[k] = (e.get("session"), ts, e.get("machine"), dd)
            except OSError:
                continue
    return out


def ledger_dir():
    return freeze_dir().rstrip("/\\") + "-ledger"


def ledger_misses():
    """Misses remembered outside the repository (one file per session next to the release markers; the lead cannot reach it)."""
    out = {}
    d = ledger_dir()
    try:
        names = [n for n in os.listdir(d) if n.endswith(".misses.json")]
    except OSError:
        return out
    for n in names:
        out.update(load_json(os.path.join(d, n), {}).get("items", {}))
    return out


def all_misses(repo):
    """Union of events, the state file, the out-of-repo ledger and what origin/main already holds:
    {item key: {session, machine, ts, kind, minutes_late}}."""
    out = {}
    for k, (sess, ts, mach, dd) in event_misses(repo).items():
        out[k] = {"session": sess, "machine": mach, "ts": ts, "kind": dd.get("kind"), "minutes_late": dd.get("minutes_late")}
    state = load_json(os.path.join(state_dir(repo), "state.json"), {})
    for k, v in list(state.get("seen", {}).items()) + list(state.get("origin", {}).items()) + list(ledger_misses().items()):
        out.setdefault(k, v)
    return out


def origin_misses(repo):
    """lead_miss events already on origin/main (read-only git; {} when there is no git or no origin/main)."""
    try:
        r = subprocess.run(["git", "-C", repo, "grep", "-h", "-e", '"lead_miss"', "origin/main", "--", "metrics/events"], capture_output=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out = {}
    for ln in r.stdout.decode("utf-8", "replace").splitlines():
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if e.get("event") == "lead_miss":
            dd = e.get("data") or {}
            k = dd.get("item") or "%s:%s:%s" % (e.get("ticket"), dd.get("kind"), e.get("ts"))
            out[k] = {"session": e.get("session"), "machine": e.get("machine"), "ts": parse_time((e.get("ts") or "").replace("Z", "+0000")) or 0.0,
                      "kind": dd.get("kind"), "minutes_late": dd.get("minutes_late")}
    return out


def refresh_origin(repo):
    o = origin_misses(repo)
    if o:
        path = os.path.join(state_dir(repo), "state.json")
        st = load_json(path, {})
        if st.get("origin") != o:
            st["origin"] = o
            save_json(path, st)


def record_mismatch(repo, session):
    """Items the out-of-repo ledger or origin/main know but neither the local events nor the state file do (a local delete)."""
    local = {k for k in event_misses(repo)} | set(load_json(os.path.join(state_dir(repo), "state.json"), {}).get("seen", {}))
    known = {k for k, v in list(ledger_misses().items()) + list(origin_misses(repo).items()) if v.get("session") == session}
    return sorted(known - local)


def session_misses(repo, session):
    return {k: v for k, v in all_misses(repo).items() if v.get("session") == session}


def emit_lead_miss(repo, machine, session, it):
    # key=value data right after the event name: Python < 3.12.7 argparse rejects positionals that follow options ("unrecognized arguments")
    cmd = [sys.executable, os.path.join(HERE, "emit_event.py"), "lead_miss", "kind=%s" % it["kind"], "minutes_late=%s" % it["minutes"],
           "item=%s" % it["key"], "comment_id=%s" % it["comment_id"], "--ticket", it["ticket"], "--machine", machine, "--session", session, "--repo", repo]
    env = dict(os.environ, SDLC_NOW=str(int(now_epoch())))
    try:
        return subprocess.run(cmd, capture_output=True, env=env, timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def record_misses(res, repo, now, emit=emit_lead_miss):
    """First detection of an overdue item -> one lead_miss event (written by this script, not by the lead)."""
    lead = res.get("lead") or {}
    machine = lead.get("machine") or local_identity()[0] or "solo"
    session = lead.get("session") or local_identity()[1] or "unknown"
    seen_path = os.path.join(state_dir(repo), "state.json")
    known = all_misses(repo)
    new = []
    for it in res["items"]:
        if not it["overdue"] or it["key"] in known:
            continue
        state = load_json(seen_path, {})
        state.setdefault("seen", {})[it["key"]] = {"session": session, "machine": machine, "ts": now, "ticket": it["ticket"],
                                                    "kind": it["kind"], "minutes_late": it["minutes"]}
        save_json(seen_path, state)           # remembered first: two concurrent scans must not both emit
        lp = os.path.join(ledger_dir(), "%s.misses.json" % re.sub(r"[^A-Za-z0-9._-]", "_", session))
        led = load_json(lp, {})
        led.setdefault("items", {})[it["key"]] = state["seen"][it["key"]]
        save_json(lp, led)
        if emit(repo, machine, session, it):
            new.append(it["key"])
        else:
            state = load_json(seen_path, {})
            state.get("seen", {}).pop(it["key"], None)
            save_json(seen_path, state)       # not recorded: try again on the next scan
            led = load_json(lp, {})
            led.get("items", {}).pop(it["key"], None)
            save_json(lp, led)                # ... and it must not count towards the freeze either
            res["check_failed"] = ((res.get("check_failed") or "") + "; lead_miss not recorded for %s" % it["key"]).lstrip("; ")
    res["recorded"] = new
    return res


# ---- freeze marker (written only by scripts/lead_unfreeze.py, run by the human) ---------------------------------
def freeze_dir():
    return os.environ.get("AIOS_LEAD_FREEZE_DIR") or os.path.join(os.path.expanduser("~"), ".claude", "aios-lead-freeze")


def marker_path(session):
    return os.path.join(freeze_dir(), "%s.released" % session)


def read_marker(session):
    p = marker_path(session)
    try:
        st = os.stat(p)
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        if d.get("session") != session:
            return None
        return {"ts": float(d["released_at"]), "mtime": st.st_mtime}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


MARKER_SLACK_SECONDS = 120    # a marker dated later than now + this is forged (or the clock is wrong): it never counts


def freeze_status(repo, session):
    """Freeze state of one session. Frozen when FREEZE_THRESHOLD misses happened after the last VALID release.
    A marker is valid only if it names this session and BOTH its content timestamp and its file mtime are not older than the
    miss that started the freeze (the 3rd one): a marker written earlier (pre-written by the lead) is ignored and reported."""
    ts = sorted(float(v.get("ts") or 0) for v in session_misses(repo, session).values())
    mk = read_marker(session)
    raw_marker = mk is not None
    if mk and max(mk["ts"], mk["mtime"]) > now_epoch() + MARKER_SLACK_SECONDS:
        mk = None                                   # dated in the future: written ahead of the freeze to defeat it
    base, released, ignored = None, None, False
    while True:
        later = [t for t in ts if base is None or t > base]
        if len(later) < FREEZE_THRESHOLD:
            return {"count": len(ts), "since_release": len(later), "frozen": False, "released_at": released, "ignored_marker": False}
        start = later[FREEZE_THRESHOLD - 1]
        if mk and mk["ts"] >= start and mk["mtime"] >= start and (base is None or mk["ts"] > base):
            base = released = mk["ts"]
            continue
        ignored = raw_marker                        # a marker exists but did not release THIS freeze
        return {"count": len(ts), "since_release": len(later), "frozen": True, "released_at": released, "ignored_marker": ignored}


# ---- cached entry point used by the hooks -----------------------------------------------------------------------
def session_has_misses(repo):
    """Does the record hold a miss of THIS machine? (a session that never missed gains nothing from a planted cache)"""
    m = local_identity()[0]
    return bool(m) and any(v.get("machine") == m for v in all_misses(repo).values())


def cache_usable(prev, repo, now, ttl):
    """A cached scan is reused only if it is not from the future, is younger than the ttl, and its recorded lead can be compared with
    this session and matches it (a cache naming another lead is trusted only by sessions that never missed anything)."""
    res = prev.get("result")
    try:
        at = float(prev.get("at", 0))
    except (TypeError, ValueError):
        return False
    if not isinstance(res, dict) or res.get("items") is None or at > now or now - at >= ttl:
        return False
    lead = res.get("lead")
    if not lead:
        return bool(prev.get("negative"))           # unknown lead: only a fresh failure entry is reused (the next call must not stall again)
    if not is_lead_session(res) and session_has_misses(repo):
        return False
    return True


def account_map(repo):
    """{machine id: jira account id} from config/agents.yaml."""
    try:
        ag = miniyaml.load(os.path.join(repo, "config", "agents.yaml")) or {}
    except (OSError, ValueError):
        return {}
    return {str(a["id"]): str(a["jira_account_id"]) for a in ag.get("agents") or [] if a.get("id") and a.get("jira_account_id")}


def first_seen_fn(repo, record=True):
    """Fallback for the moment a lead session took `_lead` (a claim without a start time): the first time this session scanned. Kept in
    the state file AND the out-of-repo ledger, the earlier value wins, so deleting one of them does not give the lead a fresh clock."""
    def fn(lead_id, now):
        spath = os.path.join(state_dir(repo), "state.json")
        lp = os.path.join(ledger_dir(), "%s.misses.json" % re.sub(r"[^A-Za-z0-9._-]", "_", lead_id.split("/", 1)[-1]))
        st, led = load_json(spath, {}), load_json(lp, {})
        vals = [v for v in ((st.get("lead_first_scan") or {}).get(lead_id), led.get("first_scan")) if isinstance(v, (int, float))]
        first = min(vals) if vals else now
        if record and len(vals) < 2:
            st.setdefault("lead_first_scan", {})[lead_id] = first
            save_json(spath, st)
            led["first_scan"] = first
            save_json(lp, led)
        return first
    return fn


def get_result(repo, force=False, record=True):
    now = now_epoch()
    cpath = os.path.join(state_dir(repo), "cache.json")
    prev = load_json(cpath, {})
    ttl = float(os.environ.get("LEAD_INBOX_CACHE_TTL") or CACHE_TTL_SECONDS)
    if not force and cache_usable(prev, repo, now, ttl):
        return finish(prev["result"], now)
    jira, claims_fn = build_clients(repo)
    ai, done = load_config(repo)
    res = scan(jira, claims_fn, ai, done, now, first_seen_fn(repo, record), account_map(repo))
    refresh_origin(repo)
    if not res["lead"] and (prev.get("result") or {}).get("lead"):
        res["lead"] = prev["result"]["lead"]    # claims unreachable: keep the last known lead so the controls do not lapse
    spath = os.path.join(state_dir(repo), "state.json")
    if res["check_failed"]:
        # the scan was incomplete: items seen open by the last complete scan stay open (a broken Jira must not shed the deny list)
        have = {i["key"] for i in res["items"]}
        for it in load_json(spath, {}).get("open", []):
            if isinstance(it, dict) and it.get("key") and it["key"] not in have and "created_epoch" in it:
                res["items"].append(it)
        finish(res, now)
    if record:
        record_misses(res, repo, now)
    if res["check_failed"]:
        os.makedirs(state_dir(repo), exist_ok=True)
        with open(os.path.join(state_dir(repo), "check_failed.log"), "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), res["check_failed"]))
    else:
        st = load_json(spath, {})
        st["open"] = res["items"]
        save_json(spath, st)
    # a failed or timed-out scan is cached too (a negative entry, dated when it ENDED): the next tool calls reuse it for the ttl instead of
    # each stalling on the same dead Jira; its items are the last known open ones kept above
    save_json(cpath, {"at": now_epoch() if res["check_failed"] else now, "result": res, "negative": bool(res["check_failed"])})
    return res


def invalidate_cache(repo):
    try:
        os.remove(os.path.join(state_dir(repo), "cache.json"))
    except OSError:
        pass


def exit_code(res):
    if res["overdue"]:
        return EXIT_OVERDUE
    return EXIT_CHECK_FAILED if res.get("check_failed") else EXIT_OK


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")      # the JSON carries Chinese text; a Windows console code page must not break it
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", default=os.path.dirname(HERE))
    p.add_argument("--no-record", action="store_true", help="do not write lead_miss events or the state file")
    a = p.parse_args()
    repo = os.path.abspath(a.repo)
    now = now_epoch()
    jira, claims_fn = build_clients(repo)
    ai, done = load_config(repo)
    res = scan(jira, claims_fn, ai, done, now, first_seen_fn(repo, not a.no_record), account_map(repo))
    if not a.no_record:
        record_misses(res, repo, now)
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    sys.exit(exit_code(res))


if __name__ == "__main__":
    main()
