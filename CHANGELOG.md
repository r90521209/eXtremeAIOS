# Changelog

## 3.0.0 — multi-machine, multi-session

Forked from v2 (`v2-final`, f324392). Single-machine projects keep working unchanged ("solo mode").

### Added
- **Multi-session protocol** (docs/09): 2–3 machines, one manually started session each, same repo and Jira project.
  Two-level identity (machine id + session id), `claim/<KEY>` git-branch locks with true compare-and-swap, heartbeat and
  stale takeover, `_lead` lease (auto, `--role` override), `_session-<machine>` one-session-per-machine lease,
  per-machine and global WIP caps with post-claim recount.
- **Scripts** (stdlib only, offline tests): `claim.py`, `identity_check.py`, `gate_decision.py`, `emit_event.py`,
  `housekeeping.py`, `miniyaml.py`; `tests/` simulates machines with a bare repo and racing clones.
- **Gate approvers** (docs/02 §4): `approvers`, `min_approvals`, veto, only-after-latest-report, `hold_minutes`;
  misconfiguration refuses to start instead of lowering the bar.
- `config/topology.yaml`, `config/agents.yaml.template`; `.claude/roles/{lead,worker}.md`; `docs/09`.
- Per-ticket metrics files `metrics/events/<KEY>.jsonl`; events carry `machine` and `session`.
- `project-profile.yaml`: `jira` (site, localized names), `github.account`, `supervisors`.
- `MIGRATION-v2-to-v3.md`, `.claude/settings.local.example.json` (with `git push … main` deny rules).

### Changed
- Requires jira-skill **>= 1.2.2** (1.2.2 fixes UTF-8 on stdin; earlier versions turned piped Chinese text into `?` on Windows).
- Jira access is **jira-skill only** (`jira.py` ≥ 1.2.2); the Atlassian MCP is no longer used. Custom fields (Agent Lock …)
  are display-only; the authoritative lock is git.
- Nothing about a specific Jira site, GitHub account, project key or person is hardcoded in the framework.
- Metrics events are written with `emit_event.py` into an untracked buffer and flushed by `housekeeping.py` through an
  isolated worktree and a PR (replaces the v2 heredoc/`cat >>` procedure and the shared `events.jsonl`).
- Only the lead merges PRs, one at a time. Free-plan GitHub has no branch protection; this is documented as an accepted
  risk, mitigated by rules + per-machine deny rules.
- CLAUDE.md split into common rules + role files; pilot-specific examples removed; rule 2b no longer names a stack.
- CI workflow and CONSTITUTION are neutral skeletons; `.claude/settings.local.json` is no longer tracked.

### Added after the first two-machine run (see docs/09 §11)
- `scripts/merge_pr.py`: the only way to merge; refuses unless CI is green, the branch CLEAN, files allowed (housekeeping) or G2 approved (story);
  adds the `Agent-Id` trailer. `gh pr merge` is denied in the settings example.
- `scripts/audit.py`: read-only rule audit from Jira + GitHub (emptied descriptions, writes without a claim, merges before CI, decisions by
  non-approvers, missing `Agent-Id`, reused keys, stale claims). The lead runs it at wrap-up.
- Event files are per (ticket, machine): `metrics/events/<KEY>.<machine>.jsonl` (the lead and a worker both write events for one ticket).
- `scripts/sync_main.py` = bootstrap STEP 0: fast-forwards the shared checkout to origin/main (refuses on a dirty tree), and flags when
  `.claude/CLAUDE.md` changed so the human restarts the session once (Claude Code does not pull by itself).
- jira-skill 1.2.2: a field given twice (e.g. `--file` + `--field description=`) is refused; `get --history`.

### Fixed (v2 inconsistencies)
- docs/02 and jira-workflow.yaml now include `Designing` and G1b.
- Event names unified (`design_completed`, `design_rejected`); stray truncated line in rule 4c removed.
- docs no longer reference nonexistent `modules/_registry/` or `modules/deployment-skeleton/`.
- README no longer says "v1 only"; structure lists all files.
- Reporter's tools/Jira access are described as they really are (no Bash, no Jira; orchestrator acts for it).
