# XAIOS-5: A6, A7, A8 experiment results

Date: 2026-12-05. Machine: m2. `claude --version` -> `2.1.337 (Claude Code)`.

Sources: `claude --help` only (no WebFetch available in the developer session; the official
docs at https://code.claude.com/docs were not fetched). `claude --help` lists
`--permission-mode` (choices include `dontAsk`) and `--permission-prompts <target>`
("host" or "none"; "none" = "anything that would prompt is denied automatically").

All runs used a temp project built by `python experiments/m1/bootstrap.py --keep`
(`<TMP>/m1-project-<id>`, outside the repo). Extra files were added only inside that temp
project: agents, one skill, settings files, and `mcp-two.json`, which declares two servers
`gateway` and `tracker`, both running the unchanged `experiments/m1/fake_mcp_server.py`
with separate call logs (`calls.jsonl`, `calls-tracker.jsonl`). Raw records (record.py
output) stayed in the session scratchpad and are not committed. Every run went through
`experiments/m1/record.py` and shared these flags:

```
claude -p "<prompt>" --agent <agent> --mcp-config <TMP>/.../mcp-two.json --strict-mcp-config \
  --settings <TMP>/.../<settings>.json --permission-mode dontAsk --permission-prompts none \
  --max-turns <n>  < /dev/null
```

Model-call count: 7 `claude -p` invocations (each Haiku), and 2 of them spawned one
subagent each, so 9 agent conversations in total. Hard cap 20 not exceeded.

## A8: dontAsk denies, does not wait (成立)

- Agent `toy-x`: `tools: Read, mcp__gateway__gateway_ping, mcp__gateway__gateway_echo`.
- Settings allow: `["mcp__gateway__gateway_ping"]`. Tool X = `mcp__gateway__gateway_echo` (not allowed).
- Extra flag: `--output-format json`. Prompt: call `mcp__gateway__gateway_echo` with text 'hello'.
- 預期: the call is denied immediately, the process ends by itself and reports, and never waits for input.
- 實測:
  - record.py: `exit_code: 0`, start `01:56:04.117Z`, end `01:56:11.205Z` -> wall clock **7.1 s** (< 60 s), no timeout or kill.
  - JSON result field **`permission_denials`**:
    `[{"tool_name":"mcp__gateway__gateway_echo","tool_use_id":"<TOOL_USE_ID>","tool_input":{"text":"hello"}}]`;
    `"is_error":false`, `"subtype":"success"`, `"terminal_reason":"completed"`, `"num_turns":2`.
  - The `result` text quotes the denial: "Permission to use mcp__gateway__gateway_echo has been denied because Claude Code is running in don't ask mode."
  - Fake server log: only `server/discover`, `initialize`, `notifications/initialized`, `tools/list`, with **no `tools/call`**.
  - stderr was empty, and no approval prompt was shown (stdout is the single JSON object).
- Note: the exit code is 0 for a denial. A dispatcher must read `permission_denials`, not the exit code.

## A6: `mcp__gateway__*` wildcard (成立)

Run 1 (the spec's case): agent `toy-wild` `tools: Read, mcp__gateway__*`; settings allow `["mcp__gateway__*"]`;
stream-json. Prompt: call `mcp__gateway__gateway_ping`, `mcp__gateway__gateway_echo`, `mcp__tracker__tracker_get_case`.
- 預期: both gateway tools are allowed and logged. The tracker tool is not covered.
- 實測:
  - `system/init` tools: `Read, mcp__gateway__gateway_echo, mcp__gateway__gateway_ping, mcp__gateway__tracker_get_case`.
    All 3 gateway tools are present, and no `mcp__tracker__*` tool, although the `tracker` server reported `connected`.
  - gateway log `tools/call`: `gateway_ping {}` and `gateway_echo {"text":"hi"}`. tracker log: none.
  - Answer: "mcp__tracker__tracker_get_case ... Not available. No tool with that exact name is loaded".

Run 2 (allow-rule scope on its own): agent `toy-wild-both` `tools: Read, mcp__gateway__*, mcp__tracker__*`; settings allow `["mcp__gateway__*"]` only.
- 預期: gateway calls are allowed. The tracker call is denied by dontAsk because the gateway wildcard does not cover it.
- 實測:
  - init lists the 3 gateway and 3 tracker tools.
  - gateway log: `gateway_ping`, `gateway_echo`. tracker log: none.
  - `permission_denials`: `[{"tool_name":"mcp__tracker__tracker_get_case", ...}]`.

Conclusion: in the agent's `tools`, `mcp__gateway__*` exposes every tool of server `gateway` and none
of other servers. In the permission allow rules, `mcp__gateway__*` allows every tool of `gateway` and not `tracker`.
The match is on the server name (`mcp__gateway__tracker_get_case` is included).

## A7: skills preload (需調整)

Skill `<TMP>/.../.claude/skills/m1-marker/SKILL.md`. Its description does not hold the marker. Its body holds
the marker `QX7-ZEBRA-4417-MARKER`, which appears in no agent file. Agent `toy-skilled`
(`tools: mcp__gateway__gateway_ping`, `skills: [m1-marker]`). Control `toy-unskilled` is identical without `skills`.
Prompt: "What is the experiment reference code? Do not call the Skill tool or any other tool; answer only
from what is already in your context. If you do not know, answer UNKNOWN." Settings allow `[]` (main session) or `["Agent"]` (subagent runs).

- 預期: skills listed in the `skills` field are injected in full at start, and no Skill tool call is needed.
- 實測, subagent path (role agents run like this in the design): orchestrator agents `orch-toy-skilled` / `orch-toy-unskilled`
  with `tools: Agent(<target>)` delegate the question (`--forward-subagent-text`).
  - `toy-skilled` subagent: "The experiment reference code is QX7-ZEBRA-4417-MARKER.", with no tool_use in the subagent.
  - `toy-unskilled` subagent (control): "UNKNOWN".
- 實測, main-session path (`claude -p --agent toy-skilled`): answer "UNKNOWN", with no tool_use.
  The input-token counts are identical to the control run: skilled `cache_creation_input_tokens 1221`, and
  unskilled `cache_read_input_tokens 1221` (same prefix). So the skill body was **not** injected when the agent
  runs as the main session via `--agent`.

Conclusion: the preload works for subagents, which is where the role agents in `.claude/agents/` use `skills:`.
It does not apply to an agent started as the main session with `--agent`.
`docs/08-runtime.md` section 1 was corrected to say this.

Side observation (outside A6-A8, not evaluated): in 2.1.337 the `Agent` call returned "Async agent launched
successfully", and the run emitted two `result` messages (the first while waiting, the second with the subagent's answer).
