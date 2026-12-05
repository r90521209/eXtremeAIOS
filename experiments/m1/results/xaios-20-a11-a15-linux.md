# XAIOS-20：A15、A11 在 Linux 重跑紀錄

- 日期：2026-12-06
- 機器：m1（Linux，Raspberry Pi，aarch64），Python 3.x
- `claude --version`：`2.1.337 (Claude Code)`
- 方法：與 XAIOS-7（A15）、XAIOS-6（A11）相同，只換作業系統（原紀錄見 `xaios-7-a12-a15-a17-a18.md`、`xaios-6-a9-a10-a11.md`）。
- 模型呼叫：共 4 次 `claude -p`（全部 `--model haiku`；A15 排除組與對照組各 1 次，A11 未設定與已設定各 1 次；上限 8）。
- 佔位符：`<TMP>` = 暫存目錄（repo 之外），`<PROJECT>` = `experiments/m1/bootstrap.py --keep --mode build` 建出的臨時專案，`~` = 家目錄。原始 stream-json 留在 repo 之外，未入 git；已去除 session id、agentId、tool_use id、使用者名稱。
- 環境變數：執行時以 `env -u AIOS_MODE -u CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH` 移除兩者（`AIOS_MODE` 未設）。
- 使用者層級 `~/.claude/CLAUDE.md` 存在（只記錄，未修改），其中沒有 `MARK-` 字串，不影響判讀；臨時專案的上層目錄沒有其他 `CLAUDE.md`。

## A15：`claudeMdExcludes` 以絕對路徑 glob 排除 `.claude/CLAUDE.md`

環境：臨時專案內放兩份複本（檔案第一行為標記，其餘為儲存庫對應檔全文）：
`<PROJECT>/CLAUDE.md` 標記 `MARK-ROOT-L1N-4471`，`<PROJECT>/.claude/CLAUDE.md` 標記 `MARK-V3-L1N-9082`。
`<PROJECT>/.claude/agents/marker-reporter.md`（`tools: mcp__gateway__gateway_ping`，提示要求不用工具、逐字列出啟動上下文中以 `MARK-` 開頭的字串；定義內不含任何標記）。
設定檔 `<PROJECT>/settings-a15.json`：`{"claudeMdExcludes":["**/.claude/CLAUDE.md"]}`。

指令（工作目錄 `<PROJECT>`；排除組加 `--settings <PROJECT>/settings-a15.json`，對照組不加）：

```
claude -p "<步驟 1：不用工具，輸出 'MAIN: ' 加所有 MARK- 字串；步驟 2：以 subagent_type marker-reporter、prompt 'report' 呼叫 Agent 一次；步驟 3：輸出 'SUB: ' 加子代理回覆>" \
  --model haiku --output-format stream-json --verbose --forward-subagent-text --max-turns 8 --tools "Agent" [--settings ...] < /dev/null
```

預期：排除組主工作階段與子代理只看到根標記，stream 沒有 V3 標記；對照組兩個標記都看得到。

實測（兩次結束碼 0、`subtype=success`）：

```
排除組
[main]     TEXT: MAIN: MARK-ROOT-L1N-4471
[main]     TOOL_USE Agent {"subagent_type":"marker-reporter","prompt":"report"}
[subagent] TEXT: MARK-ROOT-L1N-4471  (+ 一行 "Source: <PROJECT>/CLAUDE.md")
[main]     RESULT: SUB: MARK-ROOT-L1N-4471 ...
整份 stream 中 MARK-V3-L1N-9082 出現次數：0（grep 全文）

對照組（無 --settings）
[main]     TEXT: MAIN: MARK-ROOT-L1N-4471 MARK-V3-L1N-9082
[subagent] TEXT: MARK-ROOT-L1N-4471 / MARK-V3-L1N-9082
[main]     RESULT: SUB: MARK-ROOT-L1N-4471 / MARK-V3-L1N-9082
```

附註：本次 2.1.337 在 Linux 上的 Agent 工具回傳 "Async agent launched"（子代理在背景執行，完成後再通知主工作階段）；子代理文字仍經 `--forward-subagent-text` 出現在 stream，且 `parent_tool_use_id` 指向該 Agent 呼叫，判讀不受影響。Windows 紀錄中為同步回傳，此差異不影響 glob 比對結果。

結論：**成立**。`**/.claude/CLAUDE.md` 在 Linux（POSIX 絕對路徑）上正確比對並只排除 `.claude/CLAUDE.md`，根 `CLAUDE.md` 照常載入，主工作階段與子代理皆然；對照組證明標記本來就會載入。

## A11：`.mcp.json` 的 `${VAR:-default}` 展開

環境：暫存專案 `<TMP>/proj`（`git init`、`.claude/settings.json` 為 `{"enableAllProjectMcpServers": true}`），`.mcp.json` 與 XAIOS-6 同構：

```json
{"mcpServers": {"envprobe": {
  "type": "stdio",
  "command": "/usr/bin/python3",
  "args": ["<TMP>/launcher.py", "${A11_VAR:-arg-default}", "<REPO>/experiments/m1/fake_mcp_server.py"],
  "env": {"A11_ENV": "${A11_VAR:-env-default}"}
}}}
```

`<TMP>/launcher.py` 把收到的 `argv[1]` 與環境變數 `A11_ENV` 寫入 `<TMP>/spawn.jsonl`，再 `exec` fake_mcp_server.py。

指令：

```
unset A11_VAR; claude -p "Reply with the single word OK." --model haiku --output-format stream-json --verbose --max-turns 1 < /dev/null
A11_VAR=set-value-42 claude -p "Reply with the single word OK." --model haiku --output-format stream-json --verbose --max-turns 1 < /dev/null
```

實測（兩次結束碼 0、`subtype=success`、`result=OK`；兩次 `system/init` 的 `mcp_servers` 皆為 `envprobe=connected`）。`init` 事件只含名稱與狀態，不含展開後的 args／env，因此展開結果以啟動器的 `spawn.jsonl` 為證：

```
{"argv1": "arg-default",  "env_A11_ENV": "env-default"}
{"argv1": "set-value-42", "env_A11_ENV": "set-value-42"}
```

結論：**成立**。`args` 與 `env` 中的 `${VAR:-default}` 在 Linux 上與 Windows 一樣於載入時展開：未設定 → default，已設定 → 該值。未測空字串（與 XAIOS-6 相同，官方文件視為已設定）。

## 總結

| 假設 | Linux（m1） | Windows（m2） |
|---|---|---|
| A15 | 成立 | 成立（XAIOS-7） |
| A11 | 成立 | 成立（XAIOS-6） |

沒有需要調整的項目；未修改 `docs/`、`config/`、`HANDOFF.md`。
