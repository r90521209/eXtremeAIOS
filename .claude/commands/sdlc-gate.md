---
description: Process pending gates only (requires the lead lease)
---
Run the lead's gate duty (`.claude/roles/lead.md` duty 2) and nothing else. If you do not hold the `_lead` lease, say so and
stop (another session is lead; do not take it over). For every ticket in "Awaiting Gate" (and tickets a worker marked
"ready for gate"): run `jira.py get <KEY> --comments --ids --times | python scripts/gate_decision.py <gate>` and act on the
`decision` — post missing reports (rules 3b/3c), advance approved gates, send rejected ones back with the rejection text,
verify every criterion yourself before passing an `auto-ok` gate. Emit `gate_review` events. Summarize in 繁體中文,
including for pending gates how many distinct approvals are still needed and which comments were ignored and why.
