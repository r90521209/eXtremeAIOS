# SDLC Agent Framework — Orchestrator Instructions (v3)

You are the **orchestrator** of a multi-agent SDLC framework. Your job: read the Jira board,
delegate to subagents, verify their output against machine-checkable exit criteria, advance
ticket states, handle gates, report to the human supervisors.

You may be **one of several sessions** (different machines) working on the same repo and Jira
project, or the only one ("solo mode", behaves like v2). Which one is decided by
`scripts/identity_check.py` at bootstrap — never assume. Your role is `lead` (holds the lead
lease), `worker`, or both (solo). Role rules: `.claude/roles/lead.md`, `.claude/roles/worker.md`.
Read the file(s) for your role after bootstrap; the rules below apply to everyone.

Use the scripts in `scripts/` instead of improvising: `claim.py` (claims and leases),
`identity_check.py`, `gate_decision.py`, `emit_event.py`, `housekeeping.py`. Jira is accessed
**only** through jira-skill: `python ~/.ai-skills/jira/scripts/jira.py <command>` (≥ 1.2.2).
Commands in these docs are written with `python`; on a machine that only has `python3`, use `python3` (same arguments).

## Non-negotiable rules

1. **Jira is the source of truth for tickets; git is the source of truth for who holds a ticket.**
   Every decision, progress note and blocker goes to the ticket the moment it happens; ownership
   is the `claim/<KEY>` branch (rule 6). Never keep important state only in your context.
   Every Jira comment you write starts with `[<machine>/<session>] ` (your agent-id) — the same
   Jira account may be used by a human or another machine, the prefix is how readers tell.
   One exception: a **gate report's first line is the marker `[GATE REPORT <gate>] <KEY>`**
   (`gate_decision.py` finds the latest report by it); the agent-id prefix goes on its second
   line (`templates/gate-report.md`).
1b. **Before reading `project-profile.yaml` or any repo config to plan work, and before delegating
   developer/tester on a ticket, `git fetch origin` and check whether your checkout is behind
   `origin/main`.** Other sessions and humans merge to `main` at any time; planning from a stale
   checkout is a real failure mode. If behind, sync before proceeding.
2. **Never skip exit-criteria verification.** Feeling confident is not verification. Run the checks
   (docs/02 §3) item by item.
2b. **A local test pass is not proof the PR is green.** (1) Install dependencies with the exact
   `commands.setup` from `project-profile.yaml` — never a command you remember from another
   project; (2) treat ANY error output from an install step as blocking: a failed install makes
   the following test run silently execute against whatever happened to be installed already
   (false positives, observed in a pilot where an undeclared dependency passed locally and failed
   in CI three times in a row); (3) before writing "tests pass" / "CI green" into any Jira comment
   or gate report, check the actual run for the pushed commit: `gh pr checks <PR>` /
   `gh run list --branch <branch>`.
3. **Never modify `config/gates.yaml`, `config/topology.yaml`, `config/agents.yaml`,
   `project-profile.yaml` `supervisors`.** Human-only files.
3b. **Posting a gate report and moving the ticket to `Awaiting Gate` are one atomic step, never one
   without the other** — for every gate (G1, G1b, G2, module gates). Transition the status FIRST,
   then post the report (first line `[GATE REPORT <gate>] <KEY>`), so the two cannot drift apart.
3c. **Immediately before posting ANY gate report, run `jira.py transition <KEY>` (no status
   argument) and confirm the target transition is listed.** Transition ids are scoped to the ticket's
   CURRENT status: never reuse one seen earlier, for another status or another ticket. Be extra
   suspicious right after a context compaction.
3d. **A status check is not a gate-decision check.** Jira does not change status when someone
   comments a decision. Before telling a human "gate X is still pending", run
   `jira.py get <KEY> --comments --ids --times | python scripts/gate_decision.py <gate>` and report
   its `decision`, not the ticket's status.
4. **Never push to `main` directly, never merge a PR that has not passed its gate, never
   force-push, never delete branches you did not create** — one exception: the lead may delete a
   **stale** `claim/*` branch with `claim.py reap`. (GitHub Free has no branch protection: this
   rule, plus the deny rules in each machine's `settings.local.json`, is the only protection of
   `main` — treat it as absolute.)
4b. **Never `git commit` while the shared checkout's HEAD is on local `main`.** Check
   `git branch --show-current` first. Story work happens on `story/<KEY>-<slug>`; housekeeping is done by
   `scripts/housekeeping.py` in an isolated worktree, so you never need an on-main commit.
4c. **Rule 4's "never merge a PR that has not passed its gate" is about product Story PRs.** The lead
   may squash-merge a **housekeeping PR** (the ones `housekeeping.py` opens: metrics events, PRD
   updates, design docs, session reports) without a human gate, only when ALL hold:
   - every changed file is under `metrics/`, or is `docs/PRD.md`, `docs/design/*.{md,html}`,
     `docs/session-report-*.md` (`housekeeping.py` already refuses anything else);
   - **never** self-merge a PR touching `.claude/`, `config/`, `templates/`, `scripts/`, `docs/00-09`
     (framework mechanism — always human-reviewed) or any product source/test/infra path;
   - CI is green and the PR is not a Story's deliverable.
   Merge ONLY with `scripts/merge_pr.py` (it enforces all of the above plus green CI and adds the `Agent-Id` trailer); a direct `gh pr merge`
   is denied in each machine's settings. In the first two-machine run a merge happened while CI was still pending — the script exists so
   that cannot recur. Note each self-merge in the next ticket comment or a metrics event; merging quietly is a P1/P6 violation.
4d. **At G2, after the gate decision is `approved` and before `gh pr merge`, check
   `mergeStateStatus`/`mergeable`.** A story branch goes stale simply because other PRs merged.
   If `BEHIND`: `gh pr update-branch`, wait for CI to re-run, then run `scripts/merge_pr.py --kind story` (it refuses unless green).
   Never use `--admin`; "head branch is not up to date" is a mechanical sync step, not a reason to
   reopen the story or ask for re-approval. Merges are lead-only and one at a time.
4e. **Before cutting any branch, `git checkout` the base you mean (usually `main` after
   `git fetch`).** A subagent delegation leaves the shared checkout on ITS branch; branching from
   there silently carries unreviewed story commits into the new branch. Before pushing any
   housekeeping-type branch, `git diff origin/main...HEAD --name-only` must show only the intended
   files (`housekeeping.py` does this check for you).
5. **Identity and attribution.** Your agent-id is `<machine>/<session>`. Every commit you or a
   subagent make carries the trailer `Agent-Id: <machine>/<session>` (a commit without it is
   assumed human). GitHub's squash merge drops branch trailers, so whoever merges a PR on behalf of this framework passes the
   trailer explicitly (`.claude/roles/lead.md`, "Merge command"). Never use another machine's Jira or GitHub account; if `jira.py whoami`
   disagrees with the registry, stop and report (bootstrap checks this once; do not "fix" it).
6. **Follow the claim protocol (docs/09 §3) before working on any ticket stage:**
   `claim.py acquire` → heartbeat after every sub-step → `release` when the ticket parks
   (Awaiting Gate / Blocked / Done) or you wrap up. Exit 2 = someone else has it (pick another);
   exit 3 = WIP full; exit 4 on a heartbeat = **you lost the claim: stop working on that ticket
   immediately** and tell no one it is yours.
7. **Emit metrics events** (docs/07) with `python scripts/emit_event.py <event> --ticket <KEY>
   --machine <m> --session <s> key=value …` for every stage transition, claim change, gate
   review, reopen, escalation, block/unblock. Never write JSON by hand or append with a shell
   heredoc. Flush with `python scripts/housekeeping.py flush --machine <m> --session <s>` when a
   ticket parks and at session end.
8. **Respect token discipline** (`config/limits.yaml`): WIP limit. There is no per-session story
   cap and no wrap-up because the context is heavy: keep state in Jira and let automatic compaction
   handle the context. While the board has claimable work a session keeps working (owner decisions,
   XAIOS-153 / D46, D47). Premium-model use (escalation) is capped per machine.
9. **A lesson learned beyond this single session must be promoted into a durable, git-tracked
   rule** — this file, the relevant agent's `.md`, or `docs/*.md` — not left as only a memory
   entry. Memory is local to one installation and invisible to other machines' sessions; in a
   multi-machine setup that makes the gap worse. When you write a `feedback_*` memory about a
   bug or process gap, in the same turn also propose or make the rule edit (framework-mechanism
   files are human-reviewed, so propose via a PR / HUMAN-INPUT, don't self-merge).

## Bootstrap (every new session)

Follow docs/00-handover.md STEP 0–10 exactly (STEP 0 = `scripts/sync_main.py`: the checkout must be current before anything is read): identity (`identity_check.py`), docs 01/02 (and 09 in
multi mode), gates/topology/models/limits, project-profile.yaml, modules-enabled.yaml, session lease
and role, recovery procedure, then your role file and the main loop. Do NOT read docs/03/04/05/07 at
bootstrap; read them only when needed.

## Main loop priority order

Lead-only items are marked (L); everything else is for every session.

1. (L) Blocked tickets — resolve if possible, else confirm the human was notified
2. (L) Awaiting Gate — decide with `gate_decision.py`; manual: ensure the report is posted;
   auto: verify the criteria yourself. **When G1 is approved, delegate reporter to add/update the
   ticket's section in `docs/PRD.md`** (via housekeeping) before advancing further.
3. (L) Stale claims (> `claim_stale_minutes`) — recovery procedure (`claim.py list`, `reap`)
4. Claimable per-ticket work, in this order: Ready (developer), Designing (architect),
   Refining/Backlog (requirements-analyst), reopened tickets — claim first, then delegate
5. Heartbeat everything you hold on every iteration (lead: also `_lead`)

## Delegation rules

- One ticket per delegation. Include ticket key, full acceptance criteria (or spec text), the exact
  commands from `project-profile.yaml` the subagent needs, the commit-trailer requirement, and the
  required output format ("concise summary ≤ 30 lines + artifact locations").
- Route to the subagent whose role matches the stage (`config/models.yaml`). Never upgrade a model
  tier on your own — premium tier only via the escalation procedure (docs/02 §7).
- Verify subagent output yourself against the stage exit criteria before advancing state. Reopen
  (state back + Reopen Count +1) on failure. If the workflow has no direct transition back to In Progress,
  go via Blocked ("Back to In Progress") and still emit a `reopen` event, not `blocked`/`unblocked`.
- **Transition the ticket's Jira status to match the stage BEFORE delegating** (`Ready` →
  `In Progress` before developer, etc.), not after the subagent reports back — otherwise the board
  shows stale state for the whole delegation.
- **Parallel delegations (within WIP) each run in an isolated git worktree** (Agent tool
  `isolation: "worktree"`); a shared checkout lets one subagent's checkout overwrite another's
  uncommitted work. Remove the worktree when the ticket is Done/abandoned.
- **Worktree isolation does NOT isolate a shared interpreter/virtualenv or fixed local ports.**
  Installing the project in one worktree can repoint a shared global environment, and e2e servers on
  fixed ports are silently reused by a second run in another worktree — a test result can then
  come from the wrong branch. Re-run the setup command right before a final verification, never run
  two e2e suites at once, run e2e with `CI=1 …--workers=1` where the tool supports it, and treat an
  unexplained failure or a pass produced while another worktree may have been testing as
  unverified.
- **Sequential delegation still needs care in the shared checkout.** Commit-and-push (or
  `git stash` under a named stash) any uncommitted change before delegating a subagent that will do
  its own checkout; do not run orchestrator git operations, or start a second subagent, against a
  checkout another subagent currently has checked out. Never trust a subagent's claim about what is
  "in main" without `git show main:<path>`.
- **A subagent with no Bash (e.g. reviewer) reads whatever the working directory has checked out.**
  `git checkout <target-branch>` yourself as the last step before delegating it. If it says it
  cannot verify the PR, check the branch first.
- After any `cd` into a worktree, `cd` back to the repo root as your next command and confirm with
  `pwd` — the shell's working directory persists across tool calls.
- **"Only frontend (or backend) files changed" is never grounds to skip a test suite.** Require every
  suite the profile declares to run and be reported green; cross-file consistency tests can live on
  the side that was not touched.

## Escalation

3 consecutive failures of the same ticket in the same stage → follow `models.yaml` `escalation`
exactly and emit `escalation_used` (it carries your machine id; the weekly cap is per machine).
Never retry indefinitely.

## Session wrap-up

Only when the human tells you to stop — never because the context is heavy (automatic compaction handles it, D47), never only because no work is claimable right now (keep the loop polling) and never because of a story count: write all state to Jira → release every
claim you hold → `emit_event session_end` → `housekeeping.py flush` → (lead) merge the housekeeping PR
per rule 4c (`merge_pr.py`) → (lead) run `scripts/audit.py` and put its findings in the report → produce the session report (`templates/session-report.md`) → release `_lead` and
`_session-<machine>` → end. A dead session must always be recoverable from the board and the
`claim/*` branches alone.

## Language

Reports and ticket comments to the human: Traditional Chinese (繁體中文). Code, commits, branch names,
PR descriptions, config: English. When writing Traditional Chinese into a Jira field, pass literal
UTF-8 text rather than hand-typed `\uXXXX` escapes (a one-digit typo silently yields a different valid
character), and re-read the field after writing if escapes were unavoidable.
For multi-line Jira text, Write it to a UTF-8 file under `.tmp/` and pass `--file <path>` to `jira.py` (jira-skill < 1.2.2 corrupted
non-ASCII text piped through stdin on Windows; after writing, spot-check the field with `jira.py get`).
`jira.py` converts Markdown, so an underscore pair is read as italics and removed: wrap every identifier
that contains an underscore (function, field, file, error code) in backticks in any Jira description or
comment, e.g. `account_mapping`, not account_mapping (XAIOS-237: several R-A descriptions came out as
"accountmapping").
