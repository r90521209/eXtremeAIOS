# A16-Linux: launch commands and MCP startup (m1, Linux)

Date: 2026-12-05. Host: m1 (Linux, aarch64). All raw outputs sanitized (`<SESSION_ID>`, `<USER>`, `<HOME>`, `<PROJECT>`).
Everything ran in temp directories outside the repo; the repo's `var/` was not written by the experiment.

## Versions

| Command | Output |
|---|---|
| `claude --version` | `2.1.337 (Claude Code)` |
| `python3 --version` | `Python 3.13.5` (`which python3` -> `/usr/bin/python3`) |

## Results table

| 指令 | 輸出摘錄 | 成立/不成立/需調整 |
|---|---|---|
| `python3 --version` / `which python3` | `Python 3.13.5`, `/usr/bin/python3` | 成立 |
| hook (settings.json, verbatim): `python3 "${CLAUDE_PROJECT_DIR}/.claude/hooks/pretool_guard.py"`, stdin `{"hook_event_name":"PreToolUse","tool_name":"Read",...}`, CLAUDE_PROJECT_DIR = temp copy | exit 0, no output (AIOS_MODE unset = build mode; a second input with tool `mcp__tracker__x` also exit 0, no output) | 成立 (starts and responds; blocking logic not in scope) |
| hook (settings.json, verbatim): `python3 "${CLAUDE_PROJECT_DIR}/.claude/hooks/posttool_trace.py"`, stdin `{"hook_event_name":"PostToolUse","tool_name":"Read",...}` | exit 0, no output | 成立 |
| `.mcp.json` tracker: same shape (type stdio, command python3, env AIOS_*), module replaced by `experiments/m1/fake_mcp_server.py`, started by `claude -p --output-format stream-json --verbose` in temp project (`enableAllProjectMcpServers`) | init `mcp_servers`: `tracker` status `connected` (source project); tools `mcp__tracker__gateway_echo`, `gateway_ping`, `tracker_get_case` | 成立 (shape/launch path) |
| `.mcp.json` erp: same as above | `erp` `connected`; same three tools under `mcp__erp__*` | 成立 (shape/launch path) |
| `.mcp.json` gateway: same as above | `gateway` `connected`; same three tools under `mcp__gateway__*` | 成立 (shape/launch path) |
| `.mcp.json` evidence: same as above | `evidence` `connected`; same three tools under `mcp__evidence__*` | 成立 (shape/launch path) |
| `claude mcp list` in the same temp project | the four servers shown as `Pending approval (run claude to approve)` (not health-checked) even with `enableAllProjectMcpServers` in project settings; `claude -p` did approve them | 需調整 (use `claude -p` init event, not `claude mcp list`, for pre-flight) |
| real: `PYTHONPATH=services python3 -m aios.servers.tracker` (cwd repo root) | `Error while finding module specification for 'aios.servers.tracker' (ModuleNotFoundError: No module named 'aios')`, exit 1 (`services/` does not exist) | 需調整 / 待 T01 後複驗 (not 成立) |
| real: `... -m aios.servers.erp` | same ModuleNotFoundError, exit 1 | 需調整 / 待 T01 後複驗 |
| real: `... -m aios.servers.gateway` | same ModuleNotFoundError, exit 1 | 需調整 / 待 T01 後複驗 |
| real: `... -m aios.servers.evidence` | same ModuleNotFoundError, exit 1 | 需調整 / 待 T01 後複驗 |
| `--max-turns` in `claude --help` | NOT listed (`grep -c max-turns` = 0). Official CLI reference (https://code.claude.com/docs/en/cli-reference) lists it: "Limit the number of agentic turns (print mode only)...". `claude -p ... --max-turns 1` was accepted and ran (output `ok`, exit 0) | 需調整 (flag exists and works, but is absent from `--help`; docs/08-runtime.md "check against `claude --help`" step cannot rely on help for it) |
| `--permission-prompts` in `--help` | Listed: `--permission-prompts <target>  Who answers permission prompts with --print: "host" ... or "none" ... (choices: "host", "none", ...)`. Accepted by `claude -p` | 成立 |
| `--max-budget-usd` in `--help` | Listed: `--max-budget-usd <amount>  Maximum dollar amount to spend on API calls (only works with --print)`. Accepted | 成立 |
| `--permission-mode dontAsk` in `--help` | Listed: `--permission-mode <mode> ... (choices: "acceptEdits", "auto", "bypassPermissions", "manual", "dontAsk", "plan")`. Accepted | 成立 |
| `--settings` in `--help` | Listed: `--settings <file-or-json>  Settings file or JSON string to load more settings from`. Accepted | 成立 |
| flags in `config/runtime/dispatcher.yaml` (launch.args): `-p --agent --model --output-format --json-schema --settings --permission-mode --permission-prompts --max-turns --max-budget-usd` | all listed in `--help` except `--max-turns` (see above) | 需調整 (only `--max-turns` help-absent) |
| flags in `docs/08-runtime.md` (lines 12-23, 78-86, 91, 107): `--agent --output-format --json-schema --permission-mode --settings --max-turns --max-budget-usd --permission-prompts --bare --mcp-config --agents` | same as above; `--mcp-config` and `--strict-mcp-config` are listed in help | 需調整 (only `--max-turns` help-absent) |

## 需修改清單

1. `.mcp.json` / `services/` (T01 and later): `python3 -m aios.servers.<tracker|erp|gateway|evidence>` fail with ModuleNotFoundError because `services/aios` does not exist yet. Change: none to `.mcp.json` now; re-verify the four real commands (exit/handshake) once the servers exist. Reason: cannot be judged 成立 before then.
2. `docs/08-runtime.md` (preflight table around line 107 and the "re-check against `claude --help`" rule in line 7): note that `--max-turns` is accepted and documented upstream but missing from `claude --help` in 2.1.337, so a help-text check for it will report a false negative; use the official CLI reference or a functional test. Reason: avoids a wrong pre-flight verdict.
3. `config/runtime/dispatcher.yaml` (`pinned_claude_code_version: null`, T03): pin `2.1.337` (or the version re-verified later). Reason: `--max-turns` presence in `--help` differs from the docs, so behaviour is version-sensitive.
4. T00-5b / any pre-flight script: check MCP health with the `system/init` `mcp_servers` event of `claude -p --output-format stream-json --verbose`, not `claude mcp list` (the latter shows `Pending approval` for project `.mcp.json` servers and does not connect). Reason: observed behaviour above.
5. Hooks (`.claude/settings.json`): no change needed for Linux; both commands start and exit 0 on minimal input.

## Cost and side effects

- Model-using invocations: 2 of the 10 allowed (1 stream-json init run, 1 flag-acceptance run); `claude --version`, `claude --help`, `claude mcp list/--help` made no model call.
- Experiments ran in temp directories; no files created under the repo's `var/`.
