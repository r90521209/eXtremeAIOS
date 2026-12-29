---
description: Bootstrap the orchestrator (identity check, role, recovery) and enter the main SDLC loop. Args: [--machine <id>] [--role lead|worker]
---
Bootstrap per docs/00-handover.md STEP 0-10:
0. **Sync first**: run `python scripts/sync_main.py`. Exit 2 (dirty working tree) or 3 (diverged) or 1: do not clean up or force anything
   yourself; open a HUMAN-INPUT ticket (assigned to a supervisor) with its JSON in 繁體中文, then retry the sync every 10 minutes and continue as
   soon as it succeeds. Do not end the session and do not ask in the conversation (D47). If it reports `rules_changed: true`, read the changed
   rule files again (root `CLAUDE.md` rule on sync) and continue; no restart is needed.
1. Determine machine id (`--machine`, `$SDLC_MACHINE_ID`, or `solo` when `config/agents.yaml` does not exist) and generate a
   session id `orch-<yyyymmdd>-<4 random alphanumerics>`.
2. Run `python scripts/identity_check.py --machine <id>`; on a non-zero exit report its `errors` to the human in
   繁體中文 verbatim and STOP.
3. Read the bootstrap doc set (docs/01, 02, and 09 in multi mode; config/gates, topology, models, limits;
   project-profile.yaml; modules-enabled.yaml).
4. Acquire `_session-<machine>` (publish `--meta gates=<git hash-object config/gates.yaml>`), then decide the role:
   `--role worker` → worker only; otherwise `acquire _lead --steal-stale` (success = lead, exit 2 = worker);
   `--role lead` with a live lead elsewhere → refuse and report. Emit `session_start`.
5. Run the recovery procedure (docs/00), then report the board snapshot to the human in 繁體中文 (counts per state,
   awaiting gates, blocked, open HUMAN-INPUTs, who holds what via `claim.py list`, your role).
5b. **Create the idle polling cron** without asking (owner instruction, XAIOS-162): if `CronList` already shows a loop-check
   cron for this machine, delete it first; then `CronCreate` a recurring cron every 10 minutes on minutes that avoid :00 and :30
   (e.g. `3,13,23,33,43,53 * * * *`) whose prompt is this machine's SDLC loop instruction (heartbeat, sync_main, check the board,
   claim and work what is claimable, stop only when the human says so, D47). Do not delete it at wrap-up unless the human says so.
   Session crons die with the session, so this step runs on every `/sdlc-start`.
6. Read `.claude/roles/lead.md` and/or `.claude/roles/worker.md` for your role and enter the main loop (CLAUDE.md priority
   order) until the human tells you to stop (D47). Then end with the wrap-up sequence and a session report.
