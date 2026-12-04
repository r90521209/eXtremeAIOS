#!/usr/bin/env python3
"""emit_event.py -- append one metrics event to the local buffer (framework v3, docs/07).

  python scripts/emit_event.py stage_transition --ticket PROJ-42 from=Ready to="In Progress"
  python scripts/emit_event.py session_start --machine m1 --session orch-20261127-ab12

Why this exists: events used to be hand-written JSON appended with a shell heredoc, which trips Claude Code's shell
safety heuristics (braces + quotes) and let every session append to the one shared metrics/events.jsonl. Now:
  * no JSON ever appears in the command line: extra data is `key=value` pairs (numbers/true/false/null parsed, else text);
  * events go to an untracked buffer  .tmp/events/<TICKET>.<machine>.jsonl  (session-level events: _session-<machine>.jsonl),
    which survives branch switches and can never leak into a story diff;
  * scripts/housekeeping.py flushes the buffer into metrics/events/ on a dedicated branch + PR.
One file per (ticket, machine) means two machines never edit the same file: the lead writes gate events for a ticket that a
worker also writes events for, so a per-ticket file alone WOULD conflict (seen in the first two-machine run).

Identity: --machine/--session, else $SDLC_MACHINE_ID/$SDLC_SESSION_ID (machine defaults to "solo").
Line schema (docs/07 §1): {"ts","event","ticket","agent":"<machine>/<session>","machine","session","data":{...}}
$SDLC_NOW (epoch seconds) overrides the clock for tests.
"""
import argparse, json, os, re, sys, time


def parse_value(v):
    try:
        return json.loads(v)
    except ValueError:
        return v


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("event", help="event type, e.g. stage_transition gate_review reopen escalation_used (docs/07)")
    p.add_argument("data", nargs="*", help="key=value pairs for the event's data object")
    p.add_argument("--ticket", help="ticket key; omit for session-level events")
    p.add_argument("--machine"); p.add_argument("--session")
    p.add_argument("--repo", default=".")
    a = p.parse_args()

    machine = a.machine or os.environ.get("SDLC_MACHINE_ID") or "solo"
    session = a.session or os.environ.get("SDLC_SESSION_ID") or "unknown"
    if not re.fullmatch(r"[a-z][a-z0-9_]*", a.event):
        sys.exit("event name must be lower_snake_case: %r" % a.event)
    if a.ticket and not re.fullmatch(r"[A-Za-z][A-Za-z0-9]*-\d+", a.ticket):
        sys.exit("bad ticket key: %r" % a.ticket)
    data = {}
    for kv in a.data:
        if "=" not in kv:
            sys.exit("data must be key=value, got %r" % kv)
        k, v = kv.split("=", 1)
        data[k] = parse_value(v)
    ts = int(os.environ.get("SDLC_NOW") or time.time())
    line = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts)), "event": a.event, "ticket": a.ticket,
            "agent": "%s/%s" % (machine, session), "machine": machine, "session": session, "data": data}
    name = ("%s.%s" % (a.ticket, machine)) if a.ticket else "_session-%s" % machine
    d = os.path.join(os.path.abspath(a.repo), ".tmp", "events")
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, name + ".jsonl"), "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps(line, ensure_ascii=False, separators=(",", ":")) + "\n")
    print(json.dumps({"ok": True, "buffered": name + ".jsonl"}))


if __name__ == "__main__":
    main()
