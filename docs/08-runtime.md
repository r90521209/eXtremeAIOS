# 08 執行方式：Claude Code、派工程式與無人值守

## 1. Claude Code 在這裡扮演什麼

Claude Code 是代理的執行殼：載入代理定義、技能、MCP 伺服器與 hooks，執行模型的工具呼叫迴圈。它**不是常駐服務**，每次執行是一個獨立的程序，跑完即結束。所以需要派工程式負責「什麼時候啟動、為哪個案件啟動」。

本文件引用的 Claude Code 行為已於 2026 年 11 月對照官方文件確認。Claude Code 更新頻繁，**實作時請以 `claude --help` 與當時的官方文件為準**，並把確認過的版本寫進 `config/runtime/dispatcher.yaml` 的 `pinned_claude_code_version`。已知例外：`--max-turns` 不在 2.1.337 的 `claude --help` 中，但官方文件有記載，實測也會被接受；它的確認方式見第 3 節預檢表。

| 用到的功能 | 用途 |
|---|---|
| `.claude/agents/*.md` | 主代理與子代理定義 |
| `claude --agent <name>` | 讓主工作階段以主代理的身分執行，套用其工具限制 |
| 代理的 `tools: Agent(a, b)` | 限制主代理只能派工給名單內的子代理 |
| 代理的 `skills:` | 以子代理身分啟動時預先載入技能全文（以 `--agent` 啟動的主工作階段不會預載，2.1.337 實測，見假設 A7） |
| `.claude/skills/*/SKILL.md` | 步驟協定與作業手冊 |
| `.mcp.json` | 四個 AIOS 伺服器 |
| `.claude/settings.json` 的 hooks | PreToolUse 守衛、PostToolUse 追蹤 |
| hook 輸入的 `agent_type` | 確定性的代理身分 |
| `claude -p`（非互動） | 無人值守執行 |
| `--output-format json`、`--json-schema` | 結構化結果、成本 |
| `--permission-mode dontAsk` | 未明確允許的呼叫一律拒絕，不會停下來等人 |
| `--settings <file>` | 疊加執行期專用的權限設定 |
| `--max-turns`、`--max-budget-usd` | 單次執行的上限 |

## 2. 三種模式

| `AIOS_MODE` | 誰在用 | 怎麼啟動 | 守衛 |
|---|---|---|---|
| `build` | 開發這個儲存庫的人或模型 | 在儲存庫目錄互動式執行 `claude` | 寬鬆：可用 shell 與編輯，但不可寫 `var/` |
| `runtime` | 派工程式 | `claude -p --agent o2c-orchestrator …` | 嚴格 |
| `assurance` | 保證執行器 | 同 runtime，但工單用本機轉接器 | 嚴格 |

`CLAUDE.md` 在所有模式都會載入（子代理也會載入），所以它只放所有情況都成立的規則，並依模式指向不同的文件。

## 3. 派工程式

規格在 `specs/dispatcher.md`，設定在 `config/runtime/dispatcher.yaml`。

### 迴圈

```
每隔數十秒：
  1. 向 tracker 取得上次之後的變更；向 ERP 取得新事件；檢查到期的計時
  2. 對每個受影響的案件，套用喚醒規則，決定是否需要喚醒以及原因
  3. 對每個要喚醒的案件：
       取得案件鎖（拿不到就跳過，下一輪再看）
       產生 run_id，寫 run_started 證據
       啟動 claude -p（見下）
       解析結果 JSON，寫 run_finished 證據與執行紀錄
       把暫存區併入證據鏈
       釋放鎖
```

### 喚醒規則

| 規則 | 條件 |
|---|---|
| 新案件 | 案件為開啟狀態且沒有任何步驟工單 |
| 步驟就緒 | 有步驟為 `ready` |
| 租約逾期 | 有步驟為 `in_progress` 且租約已過期 |
| 核准已決定 | 有步驟為 `awaiting_approval` 且其核准單已核准或已駁回 |
| 事件到達 | 有步驟為 `waiting` 且有未處理的 ERP 事件符合其 `wake_on` |
| 計時到期 | 有步驟為 `waiting` 且 `wake_at` 已過 |
| 例外已解決 | 有步驟為 `blocked` 且其例外單已解決 |
| 案件已恢復 | 派工程式看過案件為暫停，現在是開啟狀態、沒有未解決的例外單，且以上規則都不成立（D89） |

派工程式另可依行事曆開案（`dispatcher.yaml` 的 `case_schedules`）：R2R 的案件不是由外部需求觸發，而是在期間結束後由派工程式以服務身分建立，冪等鍵為流程、期間與公司範圍。開案之後的處理與其他案件完全相同。

派工程式**不含流程邏輯**。它不知道 O2C 有哪些步驟，只看標準狀態。所以新增流程不需要改它。

### 啟動指令

```bash
AIOS_MODE=runtime AIOS_TENANT=demo-tw-mfg AIOS_CASE_ID=<case> AIOS_RUN_ID=<run> \
CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH=1 \
claude -p "case_id: <case>
run_id: <run>
wake_reason: <reason>" \
  --agent o2c-orchestrator \
  --model sonnet \
  --output-format json \
  --json-schema "$(cat config/runtime/run-result.schema.json)" \
  --settings config/runtime/settings.runtime.json \
  --permission-mode dontAsk \
  --permission-prompts none \
  --max-turns 80 \
  --max-budget-usd 5
```

要點：

- **不要加 `--bare`。** 該旗標會跳過 hooks、代理、技能與 MCP 伺服器的自動載入，等於拆掉所有控制。官方文件提到 `--bare` 未來會成為 `-p` 的預設；屆時必須改為以 `--settings`、`--mcp-config`、`--agents` 等旗標明確載入，並重跑預檢。這是固定版本與每次升版必做預檢的主要原因。
- 提示只有三行識別資訊。所有規則在代理定義裡。
- 結果 JSON 的 `structured_output` 是主代理的結果；`total_cost_usd` 記入執行紀錄。

### 併發

- 每個案件同一時間只有一次執行（鎖檔 `var/<tenant>/locks/<case_id>.lock`，含程序代號與時間，逾時視為失效）。
- 不同案件可同時執行，上限由設定決定。
- 即使鎖失效造成兩次執行重疊，步驟租約、樂觀鎖與動作冪等仍會擋住重複寫入。情境 S11 檢驗這一點。

### 預檢

派工程式啟動時、以及每次 Claude Code 升版後執行。任一項不過就不啟動任何執行。

| 檢查 | 方法 |
|---|---|
| 四個 MCP 伺服器都已連線 | 以 `--output-format stream-json` 啟動一次空執行，讀 `system/init` 的 `mcp_servers`。不要用 `claude mcp list`：專案 `.mcp.json` 的伺服器會停在 Pending approval，不會連線 |
| `--max-turns` 仍被接受 | 實際以該旗標啟動一次，確認沒有 unknown option 錯誤（不是搜尋 `claude --help` 的文字；2.1.337 的 `--help` 沒有列出它） |
| 守衛在執行期會擋 shell | 以一個測試用代理要求執行 shell，確認被拒並產生 `guard_denial` |
| 守衛會擋身分不符 | 測試用代理以別人的 `actor` 呼叫閘道，確認被拒 |
| 追蹤有寫入 | 一次 ERP 讀取後，暫存區多一行 |
| 主代理不能派工給名單外的代理 | 嘗試派工給內建的通用代理，確認失敗 |
| 設定一致 | `scripts/validate_config.py` 回傳 0 |

## 4. 失敗處理

| 情況 | 處理 |
|---|---|
| 執行回傳錯誤或逾時 | 重試一次。再失敗則由派工程式透過 tracker 服務在案件上開例外單 |
| 觸及回合數或預算上限 | 視為執行錯誤。未完成的步驟留在 `in_progress`，租約到期後由下一次執行接續 |
| 主代理的結果不符結構 | 視為執行錯誤 |
| MCP 伺服器在執行中斷線 | 工具呼叫失敗，代理依協定重試或回報；派工程式下一輪重新喚醒 |
| 派工程式自己當掉 | 重啟後從 tracker 重新掃描所有開啟的案件；沒有只存在記憶體的狀態 |

代理與派工程式都沒有私有狀態。任何元件重啟後，從工單系統與 ERP 就能完整恢復。

## 5. 成本控制

- 每次執行有回合數與金額上限。
- 步驟等待時代理不存在，不耗費用。
- 主代理每次只讀一次流程定義；角色代理只預載兩個技能。
- 可調整的地方：各代理的模型、獨立驗證的步驟數量、輪詢間隔。
- 每案成本是營運指標之一，保證報告也會記錄。

## 6. 之後若改用 Claude Agent SDK

Claude Code 的非互動模式本身就是 Agent SDK 的命令列形式。若之後需要更細的程式控制（例如把每租戶的執行放進容器、用回呼處理權限、串流處理事件），可以把派工程式改成直接使用 SDK 的 Python 或 TypeScript 套件。以下東西可以原樣沿用：代理定義、技能、hooks 的邏輯、四個 MCP 伺服器、所有設定檔與契約。要重寫的只有派工程式的啟動段落。
