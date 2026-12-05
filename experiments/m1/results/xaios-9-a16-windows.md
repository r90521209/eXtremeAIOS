# XAIOS-9 — A16 on m2 / Windows: python3, hooks, MCP stdio launch

- Machine: m2, Windows 11 Home 10.0.26300, Git Bash (MSYS2 UCRT64), Python 3.12.10 (per-user install).
- Claude Code: `claude --version` → `2.1.337 (Claude Code)` (verbatim). **Every conclusion below holds for Claude Code 2.1.337 only.**
- Date: 2026-12-05. Scope: "can it be launched"; no hook-logic correctness, no flag behaviour, no fixes (fixes are XAIOS-10).
- Sanitizing: user name → `<USER>`, temp folders → `<TMP>`; no session ids. Raw output was kept outside the repo.
- Real model calls: **2** `claude -p --model haiku` runs (2 turns each, total cost about USD 0.005). The four flag-parse probes in scenario 6 stop before any model call.
- Note for a later story: `backlog/STATUS.md` keeps the original plain `A16` row next to the new `A16-Windows` row. Remove the plain `A16` row once `A16-Windows` and `A16-Linux` both exist (to be done by a later or acceptance story, not by this one).

**Overall verdict A16-Windows: 需調整.** On 2.1.337, python3, both hook command shapes and four stdio servers with the repo's `.mcp.json` shape all start under Claude Code on Windows, and `${VAR:-default}` expands. Two things are still open. First, the real `aios.servers.*` modules do not exist yet (待 T01 後複驗). Second, `--max-turns` does not appear in `--help`, although the parser accepts it.

## Scenario 3 — python3 resolution (after the human's patch)

Pre-patch state (Microsoft Store fake alias, no real python3): **需求方陳述(未重現)**. It was not reproduced, and the patch was not undone.

| Command | Output (excerpt, sanitized) | Holds? |
|---|---|---|
| `where python3` (cmd search) | `C:\Users\<USER>\AppData\Local\Programs\Python\Python312\python3.exe` (only hit) | 成立 |
| `powershell -NoProfile -Command "Get-Command python3 -All"` | `Application python3.exe 3.12.10150.1013 C:\Users\<USER>\AppData\Local\Programs\Python\Python312\python3.exe` (only hit) | 成立 |
| `python3 --version` (Git Bash) | `Python 3.12.10`, exit 0; `sys.executable` = `...\Python312\python3.exe` | 成立 |
| Git Bash `type -a python3` | `/c/Users/<USER>/AppData/Local/Programs/Python/Python312/python3` (only hit) | 成立 |
| PATH order (relevant entries) | 1. `...\Python312\Scripts` 2. `...\Python312` 3. `...\Python\Launcher` 4. `%LOCALAPPDATA%\Microsoft\WindowsApps`. All are in the **user** PATH; the machine PATH has none of them | Python312 comes before WindowsApps |
| `ls %LOCALAPPDATA%\Microsoft\WindowsApps \| grep -i python` | no match (exit 1): neither `python.exe` nor `python3.exe` alias file exists | Aliases are off. Windows deletes the alias file when an App Execution Alias is turned off, which agrees with the stated patch |
| `sha256sum python.exe python3.exe` | identical hash `4d6f5f81…859a`, same size 104952, same mtime (2025-04-08) | python3.exe is a byte copy of python.exe that was added by hand. The python.org installer does not create it |

Side evidence about the pre-patch state is limited to these observations: the alias files are absent, and python3.exe is a copy of python.exe with the installer's timestamp. Neither one proves what the machine looked like before the patch.

## Scenario 4 — four MCP stdio servers launched by Claude Code

Setup: a temp project `<TMP>\xaios9\proj` (outside the repo) with a `.mcp.json` that defines `tracker`, `erp`, `gateway` and `evidence`. Each server uses `"type": "stdio"`, `"command": "python3"` and the same `env` keys and forms as the repo's `.mcp.json` (`PYTHONPATH: "services"`, `AIOS_TENANT: "${AIOS_TENANT:-demo-tw-mfg}"`, `AIOS_MODE: "${AIOS_MODE:-build}"`, `AIOS_RUN_ID: "${AIOS_RUN_ID:-adhoc}"`). In `args`, the module is replaced by a temp wrapper script. The wrapper writes its argv, env and process chain to a file and then runs `experiments/m1/fake_mcp_server.py` from the repo, unchanged and by absolute path. Claude Code loaded it with `claude -p "<prompt>" --model haiku --output-format stream-json --verbose --strict-mcp-config --mcp-config .mcp.json`.

| Command / check | Output (excerpt, sanitized) | Holds? |
|---|---|---|
| Run 1 (from Git Bash, `AIOS_RUN_ID=xaios9-probe`, AIOS_TENANT and AIOS_MODE unset): stream-json `init.mcp_servers` | `tracker: connected`, `erp: connected`, `gateway: connected`, `evidence: connected` | 成立 (all 4) |
| Run 1: init `tools` | 12 tools `mcp__{tracker,erp,gateway,evidence}__{gateway_ping,gateway_echo,tracker_get_case}`; the model listed the same 12 | 成立 |
| Fake server call log (each server) | `server/discover`, `initialize`, `notifications/initialized`, `tools/list` | 成立: full handshake |
| `python3` found by the stdio launcher | wrapper `sys.executable` = `C:\Users\<USER>\AppData\Local\Programs\Python\Python312\python3.exe` | 成立 |
| Is a shell involved? (Run 2 wrapper process chain) | `python3.exe ← claude.exe ← powershell.exe ← …` | 成立: Claude Code starts the server directly (no shell), and `python3` still resolves through PATH |
| `${VAR:-default}` expansion, Run 1 | `AIOS_TENANT=demo-tw-mfg`, `AIOS_MODE=build` (defaults), `AIOS_RUN_ID=xaios9-probe` (set value wins), `PYTHONPATH=services` (literal) | 成立 |
| `${VAR:-default}` expansion, Run 2 (from PowerShell, all three AIOS vars unset) | `AIOS_TENANT=demo-tw-mfg`, `AIOS_MODE=build`, `AIOS_RUN_ID=adhoc` | 成立 |
| Server cwd | the directory Claude Code was started in (`<TMP>\xaios9\proj`) | Observation: the relative `PYTHONPATH=services` only works when Claude Code starts in the repo root |
| Real module: from the repo root, `PYTHONPATH=services python3 -m aios.servers.tracker` (tracker as the representative) | exit 1: `...\python3.exe: Error while finding module specification for 'aios.servers.tracker' (ModuleNotFoundError: No module named 'aios')`. `services/` does not exist yet | **需調整/待 T01 後複驗**. python3 starts, and the error is the missing module, which is expected |

## Scenario 5 — hooks on Windows

### (a) Repo hook commands run directly in Git Bash

`CLAUDE_PROJECT_DIR=<repo root>`, with AIOS_MODE, AIOS_TENANT and AIOS_RUN_ID unset (build mode). Input on stdin was a minimal hook JSON with `tool_name: "Read"` on `README.md`. Read is not an AIOS MCP tool and not an Agent call, so nothing is spooled.

| Command (exact string from `.claude/settings.json`) | Output | Holds? |
|---|---|---|
| `python3 "${CLAUDE_PROJECT_DIR}/.claude/hooks/pretool_guard.py"` ← PreToolUse JSON | exit 0, stdout empty, stderr empty | 成立 |
| `python3 "${CLAUDE_PROJECT_DIR}/.claude/hooks/posttool_trace.py"` ← PostToolUse JSON | exit 0, stdout empty, stderr empty | 成立 |

Repo `var/` (recursive list, mtime, size):

- Before: `var/`, `var/demo-tw-mfg/`, `var/demo-tw-mfg/spool/`, `var/demo-tw-mfg/spool/adhoc.jsonl` (4380 B, 02:10:29Z).
- After: the same entries and no new file. `adhoc.jsonl` grew once, to 4926 B at 02:11:54Z. That growth came from a `tool_call`/`Agent` record written by the orchestrator session's own hook (a concurrent session in the same checkout). It happened about one minute **before** the direct hook test in (a). The direct test added nothing: the newest record is still the orchestrator's 02:11:54Z one. The temp-project runs in (b) use the temp project's settings, not the repo's.

### (b) Probe hook fired by Claude Code (temp project)

The temp project `.claude/settings.json` has PreToolUse and PostToolUse hooks, matcher `*`, and the command `python3 "${CLAUDE_PROJECT_DIR}/.claude/hooks/probe.py"`, which is the same shape as the repo's. The probe only records argv, `CLAUDE_PROJECT_DIR`, a few environment variables and its parent process chain (Toolhelp32 snapshot), then exits 0. In both runs it was triggered by one `Read` of `hello.txt`.

| Check | Run 1 (claude started from Git Bash) | Run 2 (claude started from PowerShell; SHELL, MSYSTEM and TERM removed from env) | Holds? |
|---|---|---|---|
| Hook fired | PreToolUse + PostToolUse, once each | same | 成立 |
| `python3` found | `sys.executable` = `...\Python312\python3.exe` | same | 成立 |
| `${CLAUDE_PROJECT_DIR}` expanded | argv[0] = `C:/Users/<USER>/AppData/Local/Temp/.../proj/.claude/hooks/probe.py`; env `CLAUDE_PROJECT_DIR=C:/Users/<USER>/.../proj` (forward slashes) | same | 成立 |
| Shell used | process chain `python3.exe ← bash.exe ← bash.exe ← claude.exe` | `python3.exe ← bash.exe ← bash.exe ← claude.exe ← powershell.exe` | **Git Bash**, even when started from PowerShell |
| Env seen by the hook | `SHELL=C:\Program Files\Git\bin\bash.exe`, `MSYSTEM=UCRT64`, `ComSpec=...\cmd.exe`, PSModulePath present | the same values are present although they were removed before launch, so Claude Code sets them itself | Observation |

## Scenario 6 — CLI flags (presence only)

Source: `claude --help` of 2.1.337. **No official documentation was fetched (no web access in this run); this relies on `--help` plus a no-model parse probe only.**

Flags used in `config/runtime/dispatcher.yaml` (`launch.args`): `--agent`, `--model`, `--output-format`, `--json-schema`, `--settings`, `--permission-mode dontAsk`, `--permission-prompts none`, `--max-turns 80`, `--max-budget-usd 5`. `docs/08-runtime.md` uses the same set, says not to use `--bare`, and names `--mcp-config` and `--agents` as the future explicit-load flags.

| Flag | `--help` (2.1.337) | Holds? |
|---|---|---|
| `--max-turns` | **Absent** from `--help`: no line contains `max-turns`, and the word "turn" appears only in unrelated lines. Parse probe: `claude -p --max-turns 1 </dev/null` → `Error: Input must be provided either through stdin or as a prompt argument when using --print` (the option is accepted). For comparison, `claude -p --xaios9-bogus-flag 1` → `error: unknown option '--xaios9-bogus-flag'` | **需調整**: accepted but undocumented (hidden). Not confirmed against official docs |
| `--permission-prompts` | `--permission-prompts <target>  Who answers permission prompts with --print: "host" ... or "none" ... (choices: "host", "none", ...)` | 成立 |
| `--max-budget-usd` | `--max-budget-usd <amount>  Maximum dollar amount to spend on API calls (only works with --print)` | 成立 |
| `--permission-mode dontAsk` | `--permission-mode <mode>  ... (choices: "acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan")` | 成立 |
| `--settings` | `--settings <file-or-json>  Settings file or JSON string to load more settings from` | 成立 |
| `--agent`, `--json-schema`, `--output-format`, `--model` | all present (`--agent <agent>`, `--json-schema <schema>`, `--output-format <format>` with choices text/json/stream-json, `--model <model>`) | 成立 |
| `--mcp-config`, `--agents`, `--bare` (docs/08) | all present. `--mcp-config <configs...>` is variadic; `--bare` "Minimal mode: skip hooks ..." | 成立 |

Side observation (Run 2): when `claude -p` was started from PowerShell with no stdin redirect, it printed `Warning: no stdin data received in 3s, proceeding without it. If piping from a slow command, redirect stdin explicitly: < /dev/null to skip, or wait longer.` and then continued normally.

## Scenario 7 — 需修改清單 (LIST ONLY, nothing changed here; fixes are XAIOS-10)

Based on `git grep -n python3` over the repo (95 hits, excluding `metrics/`) plus the observations above.

| # | File (line / key) | Suggested change | Reason | Affects Claude Code launch on Windows? |
|---|---|---|---|---|
| 1 | `README.md` (setup, line 62 area) and `HANDOFF.md` (setup, line 56 area) | Add a Windows prerequisite: `python3` must resolve to a real interpreter. Turn off the App Execution Aliases for python/python3 and provide `python3.exe` (for example a copy of `python.exe`) in the Python folder on PATH. Git Bash is required, because hooks run through it | On this machine python3 only works because of a manual patch. The python.org installer does not create `python3.exe`, and a reinstall or a new machine will not have it | **Yes**: without it, all hooks and all 4 MCP servers fail to start |
| 2 | `config/runtime/dispatcher.yaml` `launch.args` (`--max-turns`, line 72) and `docs/08-runtime.md` lines 23 and 85 | Check `--max-turns` against current official Claude Code docs. Add "`--max-turns` still accepted" to the pre-flight that runs on every version change, or replace it with a documented limit | Missing from `--help` on 2.1.337, although the parser accepts it (hidden, possibly deprecated) | **Yes** (runtime launch would fail with "unknown option" if it is removed) |
| 3 | `HANDOFF.md` line 152 (A16 row) | Reword the Windows risk: the observed case was the Microsoft Store App Execution Alias (a fake `python3`), not a pyenv shim. Fixed by turning off the alias and adding `python3.exe` | The documented assumption does not match the observed case | No (documentation accuracy) |
| 4 | `docs/08-runtime.md` launch section / future dispatcher implementation | Start `claude -p` with stdin closed or redirected (`stdin=DEVNULL`) | Without it Claude Code waits 3 s and prints a stdin warning (Run 2) | Partly: the run still starts, but every launch is 3 s slower and stderr gets noise |
| 5 | `.github/workflows/ci.yml` lines 31 and 34 (the two `run:` steps, `python3 ...`) | When T01 adds the Windows job, make sure `python3` resolves on the Windows runner, or use `python` in that job | The Windows job is planned for T01. On Windows, `python3` depends on an alias or copy like item 1; this was not verified on GitHub's runner | No (CI only) |
| — | `.claude/settings.json` lines 20 and 32 (two hooks) | 無 | Both launch on Windows via Git Bash, `${CLAUDE_PROJECT_DIR}` expands and python3 is found (scenario 5) | Covered by item 1 only |
| — | `.mcp.json` four `command: "python3"` entries | 無 (待 T01 後複驗 with the real modules) | The launcher (no shell) finds python3 and `${VAR:-default}` expands (scenario 4). The relative `PYTHONPATH: services` needs Claude Code to start in the repo root, which is already the documented way to start it | Covered by item 1 only |
| — | `project-profile.yaml` `commands.test`, `lint` and `coverage` (lines 63–65), and the pytest examples in comments (lines 57 and 59) | 無 | Run fine on this machine (`python3 scripts/validate_config.py`) | No (not part of the Claude Code launch) |
| — | `.claude/settings.local.example.json` python3 allow rules (lines 40, 46–58) | 無 | Both `python` and `python3` variants are already listed | No |
| — | `#!/usr/bin/env python3` shebangs in `scripts/*.py` (9 files) and `.claude/hooks/*.py` (2 files) | 無 | Every invocation uses an explicit interpreter, so Windows never uses the shebang | No |
| — | `CLAUDE.md` line 83, `.claude/CLAUDE.md` line 16, `docs/09-extension-guide.md` lines 8–9, `docs/10-operations-runbook.md` (`python3 -m aios.tools.*`, 11 lines), `docs/specs/*`, `backlog/*`, `docs/PRD.md` | 無 (covered by the item 1 prerequisite) | `python3` works once item 1's prerequisite holds | No |
| — | `tests/sdlc_integration/test_sdlc_agents_validation.py` lines 10 and 65 | 無 | Line 10 is a docstring and line 65 is a fixture string; neither runs `python3` | No |

5 items need a change. The rest are 無.
