# Migrating a v2 project to v3

## 0. Nothing breaks if you only upgrade the jira-skill

jira-skill 1.1/1.2 are additive: every v2 command keeps its output. A v2 session can pull the new jira-skill
(`git -C ~/.ai-skills/jira pull`) and keep working against its existing Jira project. v2 sessions that still use the
Atlassian MCP are unaffected as well.

## 1. Upgrade to v3 as a single machine (solo mode)

1. Add `jira`, `github`, `supervisors` to `project-profile.yaml` (see `config/project-profile.template.yaml`).
   `jira.site` must be the site jira-skill is configured for. Leave `supervisors: []` if you want v2's "any human comment
   counts" gate behaviour (a warning is printed); fill it to get approver checking.
2. Replace framework files: `.claude/` (CLAUDE.md, roles/, agents/, commands/), `config/`, `docs/`, `templates/`,
   `scripts/`, `modules-enabled.yaml` (`framework_version: 3.0.0`). Keep your own `project-profile.yaml`,
   `CONSTITUTION.md`, `docs/design-system.md`, `docs/PRD.md`, `docs/design/`.
3. `.claude/settings.local.json` is no longer tracked: `git rm --cached .claude/settings.local.json`, keep the file locally,
   add it and `.tmp/` to `.gitignore`, and add the `git push … main` deny rules from `settings.local.example.json`.
   Remove `mcp__atlassian__*` allow rules.
4. `metrics/events.jsonl` stays as read-only history; new events go to `metrics/events/<KEY>.jsonl`.
5. CI: keep your existing workflow (the v3 `ci.yml` is only a neutral template). If it still uses an install command that
   differs from `project-profile.yaml` `commands.setup`, fix the profile so they agree.
6. Run `python scripts/identity_check.py` — without `config/agents.yaml` it reports `mode: solo` and exits 0.
7. Run the docs/04 Phase C smoke test once on a throw-away story before real work.

Open v2 tickets: a v2 `Agent Lock` field value is ignored by v3 (the claim is the git branch). Tickets that were locked when you
stopped v2 simply have no claim, so any session can take them.

## 2. Add machines later (multi mode)

Follow docs/04 Phase D: create `config/agents.yaml` (one entry per machine with that machine's Jira accountId), set
`topology.yaml` limits, `git pull` everywhere, run `identity_check.py` on each machine, do the two-machine smoke test.
Do not reuse another machine's Jira account without `shared_jira_account: true` on both entries.

## 3. Behaviour differences worth knowing

| v2 | v3 |
|---|---|
| Lock = Jira fields + 5 s read-back | Lock = `claim/<KEY>` git branch (atomic) |
| Any human comment "GATE APPROVED" | Only approvers' first-line comments after the latest `[GATE REPORT …]`; veto; quorum |
| Events appended to `metrics/events.jsonl` by heredoc | `emit_event.py` → buffer → `housekeeping.py` PR |
| `settings.local.json` tracked | untracked, per machine |
| Atlassian MCP | jira-skill |
