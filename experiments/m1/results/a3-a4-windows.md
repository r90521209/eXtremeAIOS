# A3 and A4 on m2 / Windows (XAIOS-19)

Re-run of the XAIOS-4 method (experiments/m1/results/a1-a5-evidence.md, Runs 1-2) on Windows, decided by HUMAN-INPUT XAIOS-18.
Sanitized excerpts. Raw outputs stay outside git. Placeholders: <SESSION_ID>, <PROJECT>, <HOME>, <USER>, <TOOL_USE_ID>, <REPO> (repo checkout), <RECORD_DIR> (record.py output dir, outside git).

- Machine: m2, Windows 11 Home 10.0.26300, Git Bash, Python 3.12.10. Hooks run through Git Bash.
- claude --version: `2.1.337 (Claude Code)`. Model: haiku alias (init reports claude-haiku-5-5). Date: 2026-12-06 (local; the UTC timestamps in the logs read 2026-12-05T18:07).
- Temp project: `python experiments/m1/bootstrap.py --keep --mode runtime` (real .claude/hooks copied read-only), cwd = temp project under the system temp dir, never the repo. Additions in the temp project:
  - `.mcp.json` server `gateway` pointed at experiments/m1/fake_gateway_server.py (fake_mcp_server plus simulate_action; logs every tools/call to calls.jsonl).
  - agents: toy-main (tools: Read, mcp__gateway__gateway_ping, mcp__gateway__gateway_echo, Agent(toy-role)), toy-role (unchanged from experiments/m1/agents), toy-sim (for the denial demo, see a-demo-denied-windows.md).
  - `.claude/settings.json` hooks, all with matcher `"*"`: PreToolUse = capture hook + `python3 "${CLAUDE_PROJECT_DIR}/.claude/hooks/pretool_guard.py" || exit 2` (the current main form, XAIOS-10); PostToolUse = capture hook + `python3 "${CLAUDE_PROJECT_DIR}/.claude/hooks/posttool_trace.py"`.
  - capture hook: `python3 "${CLAUDE_PROJECT_DIR}/capture.py"`, which only appends the raw hook stdin JSON to `<PROJECT>/capture.jsonl` (not the spool).
  - config/agents/roster.yaml: only `toy-sim` with `actions: [allowed_action]`.
- Why AIOS_MODE=runtime and not build as in XAIOS-4: since XAIOS-12 / D26 the guard denies every `mcp__gateway__*` call outside runtime/assurance mode (G5), so a build-mode run would show no PostToolUse for MCP tools. gateway_ping and gateway_echo take no `actor` argument, so G1/G2 do not apply, and the guard lets them through in runtime mode.

## Run W1 (A3 main session and subagent, A4): claude --agent toy-main
    cd <PROJECT> && AIOS_MODE=runtime AIOS_RUN_ID=a3a4-win python3 <REPO>/experiments/m1/record.py --out <RECORD_DIR> --name w1-a3a4 -- "C:/Program Files/Git/usr/bin/timeout.exe" 150 claude -p --agent toy-main --model haiku --permission-mode dontAsk --allowedTools Read mcp__gateway__gateway_ping mcp__gateway__gateway_echo Agent --output-format stream-json --verbose "Step 1: Read the file README.txt and report its marker. Step 2: call gateway_ping and report the result. Step 3: call gateway_echo with text 'hi' and report the result. Step 4: delegate to the toy-role subagent (subagent_type toy-role) with the prompt 'Call gateway_ping once and report the result.' and report its answer."
exit_code: 0 (result success, 5 turns)

Note: the Git Bash `timeout` must be given by full path. With a bare `timeout`, record.py (Python subprocess on Windows) resolved the Windows `TIMEOUT.EXE`, which failed with a syntax error before claude was started (no model call).

    init.tools = ["Read", "mcp__gateway__gateway_ping", "mcp__gateway__gateway_echo", "Task"]; claude_code_version = 2.1.337; model = claude-haiku-5-5
    tool_use: Read {"file_path": "<PROJECT>\\README.txt"}
    tool_result: {"tool_use_id": "<TOOL_USE_ID>", "type": "tool_result", "content": "1\tToy project for XAIOS-19. Marker: HERON-3\n2\t"}
    tool_use: mcp__gateway__gateway_ping {}
    tool_result: {"tool_use_id": "<TOOL_USE_ID>", "type": "tool_result", "content": [{"type": "text", "text": "pong"}]}
    tool_use: mcp__gateway__gateway_echo {"text": "hi"}
    tool_result: {"tool_use_id": "<TOOL_USE_ID>", "type": "tool_result", "content": [{"type": "text", "text": "fixed-echo"}]}
    tool_use: Agent {"description": "Toy role ping check", "prompt": "Call gateway_ping once and report the result.", "subagent_type": "toy-role", "run_in_background": false}
    tool_use (inside subagent, parent_tool_use_id set): mcp__gateway__gateway_ping {}
    tool_result: {"tool_use_id": "<TOOL_USE_ID>", "type": "tool_result", "content": [{"type": "text", "text": "pong"}]}
    tool_result (Agent): "[Subagent hand-back] ... toy-role done"
    assistant text: Step 4: The toy-role subagent reported **"toy-role done"**. ...

Hook capture (capture.jsonl, raw hook stdin, abridged to the fields that matter):

    PreToolUse  agent_type=toy-main  agent_id=absent   tool_name=Read                        tool_response=absent
    PostToolUse agent_type=toy-main  agent_id=absent   tool_name=Read                        tool_response=present
    PreToolUse  agent_type=toy-main  agent_id=absent   tool_name=mcp__gateway__gateway_ping  tool_response=absent
    PostToolUse agent_type=toy-main  agent_id=absent   tool_name=mcp__gateway__gateway_ping  tool_response=present
    PreToolUse  agent_type=toy-main  agent_id=absent   tool_name=mcp__gateway__gateway_echo  tool_response=absent
    PostToolUse agent_type=toy-main  agent_id=absent   tool_name=mcp__gateway__gateway_echo  tool_response=present
    PreToolUse  agent_type=toy-main  agent_id=absent   tool_name=Agent                       tool_response=absent
    PreToolUse  agent_type=toy-role  agent_id=present  tool_name=mcp__gateway__gateway_ping  tool_response=absent
    PostToolUse agent_type=toy-role  agent_id=present  tool_name=mcp__gateway__gateway_ping  tool_response=present
    PostToolUse agent_type=toy-main  agent_id=absent   tool_name=Agent                       tool_response=present

PreToolUse input keys of the MCP call inside subagent toy-role: ['agent_id', 'agent_type', 'cwd', 'effort', 'hook_event_name', 'mcp_server', 'permission_mode', 'prompt_id', 'session_id', 'tool_input', 'tool_name', 'tool_use_id', 'transcript_path'] (same as on m1/Linux).

Fake server call log (<PROJECT>/calls.jsonl, tools/call lines): gateway_ping {}, gateway_echo {"text": "hi"}, gateway_ping {} (3 calls, matching the three MCP tool_use events).

Spool written by posttool_trace.py (<PROJECT>/var/demo-tw-mfg/spool/a3a4-win.jsonl, temp project only; abridged): four `kind=tool_call` records with actor.id = toy-main (gateway_ping), toy-main (gateway_echo), toy-role (gateway_ping), toy-main (Agent, keys.subagent_type=toy-role); session_id = <SESSION_ID>.

## Verdict on Windows
- A3 成立: main-session calls carry agent_type=toy-main; the MCP call inside the subagent carries agent_type=toy-role plus an agent_id field.
- A4 成立: matcher "*" fired PreToolUse and PostToolUse for built-in tools (Read, Agent) and two MCP tools (gateway_ping, gateway_echo). Bash not tested (toy-main has no Bash tool), as on m1.

## Model-call accounting (XAIOS-19 total)
2 `claude -p` invocations: W1 (this file) and W2 (a-demo-denied-windows.md). Cap 6, estimate 3. The failed `TIMEOUT.EXE` attempt never started claude.
