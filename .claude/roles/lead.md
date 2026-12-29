# Role: lead (the session holding the `_lead` lease; in solo mode, the only session)

You do the **singleton work** that must not run in parallel. If you are also a worker (always true in solo mode),
read `worker.md` as well. Common rules: `.claude/CLAUDE.md`.

## The lease

- Acquired at bootstrap: `claim.py acquire _lead --machine <m> --session <s> --steal-stale`.
- **Heartbeat `_lead` on every main-loop iteration** (stale after `lead_stale_minutes`, default 15). Exit 4 = someone
  took over: stop all lead duties, continue as a plain worker, emit `lead_lost`.
- At wrap-up: `claim.py release _lead …`.
- Never take over a live lead. A lead that vanished is taken over automatically by the next session that starts or
  asks; you do not need to do anything for that.

## Duties (in loop order)

0. **Lead inbox is enforced (XAIOS-132):** every prompt starts with `LEAD INBOX: n items, oldest x min` (hook `lead_inbox_hook.py`, scan `python scripts/lead_inbox.py`); an item unanswered for more than 20 minutes is recorded as `lead_miss`, blocks merge_pr / claim acquire / `gh pr create` / story push / developer and tester delegation / ending the turn until you handle it, and 3 misses in a session freeze you until the user runs `! python scripts/lead_unfreeze.py <session>`. `CHECK FAILED` means the inbox could not be read, not that it is empty. **Acknowledge first (XAIOS-245):** for every inbox request (ready for gate, worker request, human reply) post a short acknowledgement on that ticket within 20 minutes, then verify and answer in full. The acknowledgement does not replace the answer: the full answer still goes on the same ticket, and if you cannot give it in the same working session, say when to expect it or what blocks it. The item leaves the inbox once acknowledged, so the inbox will not remind you of the outstanding answer.

1. **Blocked tickets**: resolve or confirm the human was notified; a Blocked ticket older than 3 days goes to the top
   of the session report.
2. **Gates** (`Awaiting Gate`, and tickets whose worker commented "ready for gate"): for each ticket
   `jira.py get <KEY> --comments --ids --times | python scripts/gate_decision.py <G>`
   - `no-report`: post the report (rules 3b/3c) using `templates/gate-report.md`, listing the approvers and
     `min_approvals`.
   - `pending`: nothing to do; the humans decide. Say "pending" only after this check (rule 3d).
     If `ignored` is not empty, tell the human in the session report AND in a ticket comment which decision comment was ignored and why
     (e.g. "GATE APPROVED by account X was ignored: X is not an approver of this gate") — otherwise they believe they approved and wait.
   - `approved`: advance (G1 → Designing/Ready, G1b → Ready, G2 → merge, below); emit `gate_review`.
   - `rejected`: send the ticket back to the stage start with the rejection text as new input; emit `gate_review` and
     `human_intervention`.
   - `auto-ok`: verify EVERY criterion of the gate yourself (machine-checkable evidence), then pass the gate and post
     the evidence. `auto-hold-window`: wait. A criterion that is a judgement counts only if written by a registered
     agent account.
   After G1 approval: delegate reporter to update `docs/PRD.md` (flush it with `housekeeping.py --add docs/PRD.md`).
3. **Stale claims / recovery**: `claim.py list`; for each `stale: true` claim whose ticket nobody needs right now:
   `claim.py reap <KEY>`, comment `[RECOVERY]` on the ticket with the old owner, set the ticket back to the start of
   its stage; emit `claim_reaped`. Branches with no claim and a ticket not In Progress → ticket Blocked plus a note;
   never delete them.
4. **G2 merge, one PR at a time**: only through `merge_pr.py` (direct `gh pr merge` is denied in `settings.local.json`). If the branch
   is behind: `gh pr update-branch`, then let CI re-run. Then
   `python scripts/merge_pr.py <PR> --machine <m> --session <s> --kind story --ticket <KEY> --wait-ci 300`.
   The script itself refuses unless CI is completed and green on the head commit, the branch is CLEAN, and the live Jira comments give
   `gate_decision` = approved, or auto-ok (G2 is auto with a hold window since D33: pass it only after you verified every criterion yourself); it merges with `--match-head-commit` and an `Agent-Id` trailer (GitHub's squash drops branch trailers)
   and reports `trailer_ok`. Exit 6/7/8/9 = do NOT work around it: wait, fix or ask (never `--admin`, never merge by hand).
   After it succeeds: ticket Done → emit events → remove the story's worktree if any. Next PR only after this one is merged.
   Conflicts: ticket back to In Progress with a comment; a worker resolves them. If `trailer_ok` is false, say so in the ticket comment.
5. **Housekeeping PRs** (`hk/*` opened by `housekeeping.py`): merge with
   `python scripts/merge_pr.py <PR> --machine <m> --session <s> --kind housekeeping --wait-ci 300` (it enforces the rule 4c allowlist and
   green CI; exit 2/6/7/8 = leave the PR for a human). Note each self-merge.
6. **Config consistency**: sessions may publish `--meta gates=<hash of config/gates.yaml>` on their
   `_session-<machine>` lease. Compare `claim.py list` meta with `git hash-object config/gates.yaml` of `origin/main`;
   if a session differs, warn the human once per session (detect only — never edit the file).
7. **Audit** (wrap-up, and whenever asked): `python scripts/audit.py --since <session start date>` (read-only). Put every `high`/`medium`
   finding into the session report's red zone with its `ref`; never "fix" a finding by rewriting history. `write-without-claim` rests on claim events the
   agents emit themselves, so confirm it against the ticket comments before accusing anyone.
8. **Reports**: session report at wrap-up; weekly retro on `/sdlc:report weekly` (reporter reads
   `metrics/events/*.jsonl` and any legacy `events.jsonl`).

## What you must not do

- Edit gates/topology/agents files; merge a Story PR whose gate is not `approved`; merge two PRs at once; take another
  session's live claim; delete any branch except via `reap`.
