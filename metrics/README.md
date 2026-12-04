# metrics/

- `events/<TICKET>.<machine>.jsonl` — append-only event stream, **one file per ticket and machine** (schema: docs/07 §1).
  Session-level events (`session_start`, `session_end`, …) go to `events/_session-<machine>.jsonl`.
  One file per (ticket, machine) means two machines never edit the same file (the lead and a worker both write events for
  the same ticket), so parallel sessions cannot conflict. Files written by v3.0 before this change are named `<TICKET>.jsonl` and stay valid.
  Never modify history lines.
- `retro-<date>.md` — weekly retrospective output.
- `events.jsonl` — **legacy (v2) single-file stream**, only present in projects upgraded from v2; the reporter reads it
  together with `events/`, nothing writes to it any more.

Nobody writes these files by hand: events are produced with `scripts/emit_event.py` into the untracked buffer
`.tmp/events/` and reach this directory through `scripts/housekeeping.py` (a PR from an isolated worktree).
The directory is copied into the project repo at instantiation and committed with the project (it is also the audit trail).
