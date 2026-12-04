---
description: Run the recovery procedure (stale claims, orphan branches, stuck gates)
---
Execute docs/00-handover.md recovery procedure only. `python scripts/claim.py list`: for claims of your own machine but an
older session, `takeover --same-machine` only after the human confirms that session is dead or the claim is stale; stale
claims of other machines are `reap`ed by the lead (comment `[RECOVERY]` with the old owner on each ticket, set the ticket
back to the start of its stage) — a non-lead session only lists them. Inventory branches whose ticket has no claim and is
not In Progress (set those tickets Blocked with the branch name noted — never delete branches). Re-verify tickets stuck in
Awaiting Gate with `gate_decision.py`. Report findings in 繁體中文.
