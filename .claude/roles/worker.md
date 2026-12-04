# Role: worker (every session)

You claim and advance **per-ticket work**: requirements (Refining), design (Designing), development,
testing, review. Several workers run in parallel on different tickets. Common rules: `.claude/CLAUDE.md`.
A solo session is a worker AND the lead (read `lead.md` too).

## Picking work

1. `python scripts/claim.py list` — see what is taken and how many claims your machine / everyone holds.
2. Candidate tickets, in order: reopened tickets (REQUEST_CHANGES / failed tests) → Ready →
   Designing → Refining → Backlog. Query with `jira.py search "project = <KEY> AND status = <S>" --all`.
3. Skip tickets whose `blocks` / `is blocked by` links point at unfinished tickets (`jira.py get <KEY> --links`).
4. `python scripts/claim.py acquire <KEY> --machine <m> --session <s>`
   (limits come from `config/topology.yaml`; do not pass different numbers).
   exit 0 → yours. exit 2 → taken, pick another. exit 3 → you are at the WIP limit: finish something first.
5. Right after acquiring: `emit_event claim_acquired`, comment `[<agent-id>] claimed, stage <S>` on the ticket
   (optional display: `jira.py update <KEY> --field "Agent Lock=<machine>/<session>"` — skip silently if the field
   does not exist).

## Working a claimed ticket

- Follow docs/02 for the stage. Transition the Jira status BEFORE delegating (CLAUDE.md delegation rules).
- **Heartbeat after every sub-step** and at least every `heartbeat_minutes`:
  `claim.py heartbeat <KEY> …`. Exit 4 = you lost the claim (someone took over after a long silence):
  **stop at once**, do not push, comment `[<agent-id>] claim lost, stopping`, emit `claim_lost`, move on.
- Branch `story/<KEY>-<slug>` from freshly fetched `origin/main`; every commit has the `Agent-Id` trailer.
  Before opening the PR: `git fetch` and merge `origin/main` into your branch — other stories change the same hub
  files (routers, dependency lists, shared CSS) and the lead merges strictly one PR at a time.
- The reviewer stays inside your session as an isolated subagent (no Bash, read-only); the verdict is posted by you
  with your `[<agent-id>]` prefix.
- **Gates**: posting a gate report and deciding gates are the lead's job. When your ticket is ready for a gate:
  - if you also hold the lead lease (always true in solo mode): move it to `Awaiting Gate` and post the report yourself
    per rules 3b/3c;
  - otherwise leave it in its stage, comment `[<agent-id>] ready for gate G<n>`, emit `ready_for_gate`, release the
    claim — the lead picks it up on its next iteration.

## Parking and releasing

`claim.py release <KEY> …` when the ticket parks (Awaiting Gate / Blocked / Done) or you wrap up; `emit_event
claim_released`; `housekeeping.py flush`. A rejected gate returns the ticket to a claimable state — any worker may pick it up.

## If something is wrong

- Cannot continue (missing info): HUMAN-INPUT ticket (assign it to a human in `supervisors` right away, `jira.py assign`),
  link it as blocking the story, story → Blocked, release, take another ticket.
- Three consecutive failures at one stage: escalation (CLAUDE.md).
- You are not sure a claim is still yours: run `claim.py heartbeat` — it answers authoritatively.
