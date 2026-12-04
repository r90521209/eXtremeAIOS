---
description: Produce session report, or weekly retro when called as /sdlc-report weekly
---
Delegate to the reporter subagent. Default: session report (templates/session-report.md) from this session's activity +
recent metrics events (include role, machine, and any identity warnings). If the argument is "weekly" (lead only):
aggregate `metrics/events/*.jsonl` (plus a legacy `events.jsonl` if present) per docs/07 §2-3, with the per-machine split,
into templates/retro-report.md and publish it as `metrics/retro-<YYYY-MM-DD>.md` through `housekeeping.py flush --add`.
Present the result to the human in 繁體中文.
