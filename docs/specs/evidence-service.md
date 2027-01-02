# 規格：證據服務

契約：`contracts/evidence.tools.yaml`。紀錄結構：`config/schemas/evidence-record.schema.yaml`。概念：`docs/04-control-tower.md` 第 6 節。

## 1. 程式庫 `aios.evidence.chain`

所有元件（閘道、tracker、派工程式、MCP 伺服器）透過這個程式庫寫入，不直接寫檔。

```python
append(case_id, kind, actor, summary, data=None, step_id=None, action_id=None, refs=None) -> record_id
verify(case_id) -> ChainResult
read(case_id, kinds=None, step_id=None, limit=None) -> list[Record]
```

`verify` 的逐行檢查在 `check_content(content, case_id, tenant, check_blob)`：呼叫端給檔案位元組，它不開檔、不取鎖。`verify` 取鎖讀檔後呼叫它；唯讀操控台（`docs/specs/ops-console.md` 第 5.16 節）自行讀檔後呼叫同一個函式。

`append` 的步驟：

1. 取得該案件鏈的檔案鎖（`fcntl.flock`）。
2. 讀最後一行取得 `prev_hash`；空檔案用 64 個零。
3. 組出紀錄，除 `hash` 外所有欄位以標準化 JSON（鍵排序、無多餘空白、UTF-8）序列化後取 SHA-256。
4. 附加一行，`fsync`，釋放鎖。

整批寫入（暫存併入、工作項目紀錄；XAIOS-362）只取一次鎖：逐筆串接並附加，每行交給作業系統（flush），整批只 `fsync` 一次，在釋放鎖與回傳之前完成。寫到一半失敗時，已寫入的行仍是有效的鏈並會 `fsync`，重跑依去重鍵補上其餘的；若中斷留下不完整的最後一行，與單筆寫入相同，回報 `ChainBroken`，不修補。重跑時紀錄都已在鏈上也會 `fsync` 一次，因為上次中斷的執行可能只把行交給了作業系統。

檔案：`var/<tenant>/evidence/<case_id>.jsonl`。與案件無關的紀錄用 `_platform`。

`data` 中的大型內容（超過 8 KB）存成 `var/<tenant>/evidence/blobs/<sha256>`，紀錄中只留參照。

寫入前檢查 `data` 不含疑似機密的鍵名（`token`、`password`、`secret`、`authorization`），有則以遮罩取代並記錄警告。

## 2. 暫存區併入

Hooks 以最簡單的方式寫到 `var/<tenant>/spool/<run_id>.jsonl`（不加鎖、不算雜湊，以免拖慢或卡住工具呼叫）。`spool.ingest(run_id)` 把它們轉成正式紀錄：

- 派工程式在 claude 程序結束後呼叫 `spool.ingest(run_id, final=True)`：併入全部剩餘的行，之後才把暫存檔改名為 `.ingested`。
- 證據伺服器在 `get_case_evidence`、`verify_chain`、`check_step_completeness` 被呼叫時，以及 tracker 結案檢查證據完整度時（D64），先併入目前 `run_id` 的暫存（`final=False`）。執行仍在進行，hook 可能還在附加，所以這種併入**不改名**；已併入的行以去重鍵（暫存檔的行號加原始行的 SHA-256）略過，重複併入不產生重複紀錄。
- 依暫存行的順序附加；`ts` 保留 hook 記錄的時間，另加 `data.ingested_at`。
- 改名只發生在 `final=True`，且不刪除檔案。若 hook 在改名前最後一刻附加了一行，`final=True` 的這次併入會把它一起讀進來；改名之後該 `run_id` 不會再有 hook 寫入。
- 暫存行的 `case_id` 來自環境變數 `AIOS_CASE_ID`。
- 暫存區只接受 hook 寫的種類：`tool_call`、`tool_intent`、`guard_denial`；其他種類的行依既有規則視為無效行。`tool_intent` 由守衛在放行後、呼叫送出前寫入（D72）。

## 3. 完整性檢查 `completeness.check_step`

輸入案件與步驟，回傳缺少的項目清單。規則即 `04` 第 6 節的七項。實作時從三個來源交叉比對：證據鏈、tracker 的步驟工單（`action_ids`）、閘道的動作請求儲存。

回傳的每個缺項要具體，例如：`動作 01J… (invoice.issue) 缺少 verification 紀錄`。

### R5：每筆寫入對到自己的 tool_call（D69）

R5 檢查步驟內（`step_id` 等於該步驟）每一筆閘道與 tracker 的寫入紀錄，要有造成它的 `tool_call`（同一個呼叫可以對到它造成的多筆紀錄）。以下條件要同時成立：

- `tool_call` 與該紀錄在同一案件鏈、同一 `run_id`。`tool_call` 沒有 `step_id`，從整條案件鏈取。
- `data.tool_name` 等於下表列出的工具完整名稱（`mcp__gateway__<tool>` 或 `mcp__tracker__<tool>`），不比前綴。
- 鍵相同：只取該工具在表中列的來源（呼叫參數，或 hook 記下的 `response_keys`，D67）。鍵缺少、空值、非字串一律不相符。
- 查詢類工具（`get_*`、`search_items` 等）不能讓任何紀錄通過。
- tracker 代理紀錄的工具名稱要等於紀錄的 `data.operation`。
- `action_type`、`step_item_id` 取自閘道的動作請求，不依賴紀錄的 `data`（`data` 超過 8 KB 會變成 `_blob`）。
- **沒有豁免。** 人工核准、駁回，以及步驟轉為等待核准的紀錄，也要有對應的 `tool_call`（第 7、15 列）。
- **`tool_intent` 後備（D72）。** 某筆紀錄找不到符合的 `tool_call` 時，可由符合的 `tool_intent` 對應。`tool_intent` 的同案件鏈、同 `run_id`、工具完整名稱、鍵的條件與 `tool_call` 相同，另須：它的 `data.tool_use_id` 是非空字串，且同案件鏈、同 `run_id` 中沒有任何 `tool_call` 的 `data.tool_use_id` 與它相同（有的話只看那筆 `tool_call`，對不上就是缺項）。第 1 列（`simulate_action` 的回應 `action_id`）改比：案件鏈相同、`tool_intent` 的 `keys.step_item_id` 與 `keys.action_type` 等於動作請求的 `step_item_id`、`action_type`。第 10 列（`create_item` 的回應 `item_id`）改比：`tool_intent` 的 `keys.step_id` 等於紀錄的 `step_id`。其餘各列的鍵取自 `tool_intent` 的呼叫參數鍵。這兩種比對精確度較低，見已知限制。

對應表（所有列都有 `case_id`；`simulate_action` 在契約中標為 read，但會寫紀錄）：

| # | 紀錄（寫入處） | actor；紀錄帶的鍵 | 對應的 `tool_call` 與鍵 |
|---|---|---|---|
| 1 | `policy_evaluation`、`simulation`（閘道模擬） | 代理；`action_id`、`action_type` | `simulate_action`：回應的 `action_id`；回應沒有 `action_id`（失敗）時，用參數 `step_item_id` 加 `action_type` |
| 2 | `simulation` 作廢（送出時） | 代理；`action_id`、`action_type` | `submit_action`：參數 `action_id` |
| 3 | `simulation` 作廢（執行時） | 同上 | `execute_action`：參數 `action_id` |
| 4 | `simulation` 作廢（取消時） | 同上 | `cancel_action`：參數 `action_id` |
| 5 | `exception`，模擬內部錯誤 | 代理；只有 `action_type` | `simulate_action`（回應為錯誤）：參數 `step_item_id` 加 `action_type` |
| 6 | `approval`，自動 | `service:gateway`；`action_id`、`action_type` | `submit_action`：參數 `action_id` |
| 7 | `approval`，人工核准或駁回 | `service:gateway`；`action_id`、`item_id`（核准單） | `execute_action`：參數 `action_id`（代理呼叫 `execute_action` 時，閘道讀到核准單上的決定才寫入） |
| 8 | `execution`、`verification`、`compensation` | `service:gateway`；`action_id`、`action_type` | `execute_action`：參數 `action_id` |
| 9 | `exception`，補償失敗 | `service:gateway`；`action_id`、`action_type` | `execute_action`：參數 `action_id` |
| 10 | `create_item` 的 `work_item_change`；例外單另有 `exception` | 代理；`item_id` | `create_item`：回應的 `item_id` |
| 11 | `claim_item`、`transition_item`、`add_comment` 的 `work_item_change` | 代理；`item_id` | 同名工具：參數 `item_id` |
| 12 | `link_action` 的 `work_item_change` | `service:gateway`；`item_id`（步驟）、`action_id` | `submit_action`：參數 `action_id` |
| 13 | `create_approval` 的 `work_item_change` | `service:gateway`；`item_id`（核准單）、`action_id`、`step_item_id` | `submit_action`：參數 `action_id` |
| 14 | `expire_approval` 的 `work_item_change` | `service:gateway`；`item_id`（核准單）、`action_id` | `cancel_action`：參數 `action_id` |
| 15 | `await_approval` 的 `work_item_change`（步驟轉為等待核准） | `service:gateway`；`item_id`、`action_id` | `submit_action`：參數 `action_id`（代理呼叫 `submit_action` 時由閘道寫入） |

第 12 至 15 列的紀錄，鍵只用 `action_id`，因為對應的呼叫沒有步驟或核准單的 `item_id`。

不在 R5 範圍（沒有 `step_id`，或不是 R5 檢查的種類）：`patch_case_facts`、`set_case_status`；送出與執行的內部錯誤 `exception`；自動降級的 `exception` 與例外單；派工程式開的例外單，以及它停住逾時步驟的 `time_out_wait`（D85）；`guard_denial`；`tool_intent`（本身不是 R5 檢查的對象）；人的指令（`approve` 只改 tracker、不寫證據；客戶輸入只寫 `external_input`；`aios.tools.case` 的兩個指令寫不帶 `step_id` 的 `work_item_change`，D73）。

缺項訊息要指出紀錄編號、種類，以及預期的 `tool_call`（工具名稱與鍵）。

稽核證據包（`audit_package.assemble`）逐步驟呼叫本檢查，範圍是步驟 1 至 13。略過的步驟 9、10 依規則 R7 判定：要有引用案件事實的決定紀錄。步驟 14 在組包時尚未完成、步驟 15 尚未開始，兩步不納入證據包的完整度。tracker 結案時對每個步驟執行本檢查，缺項則拒絕結案（D64）；保證情境執行器的 `every_step_evidence_complete`（見 assurance-runner.md）尚未實作。

XAIOS-253 的實作說明：閘道的 `audit_package.assemble` 是本檢查的另一個呼叫者，和 tracker 結案一樣先併入本次執行的暫存（`final=False`），再用共用的 `sources.StepSource`、`sources.ActionSource` 呼叫 `check_step`；R1 至 R7 不變。證據包另外要求：未略過且流程定義宣告動作的步驟，至少有一個 `verified` 且屬於該步驟宣告的動作（D58）；這是證據包自己的條件，不是 `check_step` 的規則。

## 4. MCP 工具

| 工具 | 額外規則 |
|---|---|
| `append_decision` | `summary` 必填且不超過 500 字；`actor` 必須在名冊；寫入 `kind: decision` |
| `append_review` | `actor` 必須是名冊中的驗證者；寫入 `kind: independent_review`。選填 `reviewed`：陣列，每項 `document_type`、`document_id`、`content_hash` 為非空白文字；只檢查格式並寫進紀錄的 `data`，不判斷內容（由閘道判斷：報表簽核，XAIOS-323；付款授權，D86） |
| `get_case_evidence` | 預設回傳最近 100 筆；`data` 過大時截斷並標示 |
| `verify_chain` | 重算整條鏈；回傳第一個斷點的紀錄編號 |
| `check_step_completeness` | 見上 |

服務沒有任何修改或刪除的工具或函式。

## 5. 命令列工具

`python -m aios.tools.evidence show|verify|export`，用途見 `10-operations-runbook.md` 第 8 節。`export` 產生單一 HTML 檔：時間軸、每筆紀錄的行為者與摘要、鏈驗證結果。

## 6. 驗收

- 竄改任何一行的任何一個字元，`verify` 回報該行為斷點。
- 刪除第一行或中間任一行、調換兩行，同樣被偵測。
- 兩個程序併發附加 1000 筆，鏈完整且無遺漏。
- 暫存併入後，每筆暫存行恰有一筆對應紀錄；重複併入不產生重複紀錄；`final=False` 的併入不改名暫存檔，`final=True` 才改名。
- 完整性檢查對七項規則各有一個「缺少時回報」的測試。
- R5：拿掉任一筆紀錄自己的 `tool_call`，R5 列出該筆；同一次執行中別的步驟或動作有完整的 `tool_call`、或有查詢類呼叫帶相同的鍵，都不能讓它通過；人工 `approval` 與 `await_approval` 沒有對應呼叫時也列出（D69）。
- `tool_intent`（D72）：只有 `tool_intent`、沒有 `tool_call` 的紀錄不列為缺項（含第 1、10 列的比對）；同一 `tool_use_id` 已有 `tool_call` 但它對不到該紀錄時，仍列為缺項；守衛拒絕的呼叫只有 `guard_denial`。

## 7. 已知限制

- **鏈尾截斷驗不出來。** 刪掉最後一筆或最後幾筆完整紀錄後，剩下的仍是一條有效的鏈，單靠鏈本身無法發現，因為鏈尾沒有存在別處的錨點。目前的緩解只有檔案權限與守衛 G4（代理不能寫 `var/`）。錨點（例如結案時把最後一筆的 hash 與筆數記到 tracker 的案件上，或寫進閘道的動作紀錄）列為後續項目，由人寫規格後另開工單；在此之前 `verify` 不提供 `expected_head` 之類的預留介面（XAIOS-38）。
- **R5 只查「有沒有」，不查次數與順序。** 同一次執行中同一工具、同一鍵的多次呼叫可以互相涵蓋。被拒絕的呼叫仍算。PostToolUse 沒寫出 `tool_call` 時，可由 `tool_intent` 對應（D72）：只證明呼叫發出且守衛放行，不證明收到回應；模擬與建立項目只比案件、步驟（模擬另比動作類型），同步驟同類型沒有 `tool_call` 的 `tool_intent` 可以涵蓋該類型的任一筆紀錄。守衛沒寫出 `tool_intent`（逾時、略過）時，缺項補不回來，一律從嚴（D69）。
