---
description: Report current board and claim status without doing any work
---
Read-only. Query the Jira board (`jira.py search … --all`), `python scripts/claim.py list`, and the metrics under
`metrics/events/` (plus `.tmp/events/` for events not yet flushed). Report in 繁體中文: tickets per state, awaiting gates
(and, via `gate_decision.py`, what each is waiting for — approvals so far vs `min_approvals`), blocked tickets (age +
reason), open HUMAN-INPUT tickets, which machine/session holds which claim (heartbeat age, stale or not), who the lead
is (or that nobody is), WIP per machine vs limits, this week's premium-model usage count per machine vs cap.
Do NOT modify anything (no claims, no transitions, no comments).
