# 規格：證據服務

契約：`contracts/evidence.tools.yaml`。紀錄結構：`config/schemas/evidence-record.schema.yaml`。概念：`docs/04-control-tower.md` 第 6 節。

## 1. 程式庫 `aios.evidence.chain`

所有元件（閘道、tracker、派工程式、MCP 伺服器）透過這個程式庫寫入，不直接寫檔。

```python
append(case_id, kind, actor, summary, data=None, step_id=None, action_id=None, refs=None) -> record_id
verify(case_id) -> ChainResult
read(case_id, kinds=None, step_id=None, limit=None) -> list[Record]
```

`append` 的步驟：

1. 取得該案件鏈的檔案鎖（`fcntl.flock`）。
2. 讀最後一行取得 `prev_hash`；空檔案用 64 個零。
3. 組出紀錄，除 `hash` 外所有欄位以標準化 JSON（鍵排序、無多餘空白、UTF-8）序列化後取 SHA-256。
4. 附加一行，`fsync`，釋放鎖。

檔案：`var/<tenant>/evidence/<case_id>.jsonl`。與案件無關的紀錄用 `_platform`。

`data` 中的大型內容（超過 8 KB）存成 `var/<tenant>/evidence/blobs/<sha256>`，紀錄中只留參照。

寫入前檢查 `data` 不含疑似機密的鍵名（`token`、`password`、`secret`、`authorization`），有則以遮罩取代並記錄警告。

## 2. 暫存區併入

Hooks 以最簡單的方式寫到 `var/<tenant>/spool/<run_id>.jsonl`（不加鎖、不算雜湊，以免拖慢或卡住工具呼叫）。`spool.ingest(run_id)` 把它們轉成正式紀錄：

- 派工程式在每次執行結束後呼叫。
- 證據伺服器在 `get_case_evidence`、`verify_chain`、`check_step_completeness` 被呼叫時，先併入目前 `run_id` 的暫存。
- 依暫存行的順序附加；`ts` 保留 hook 記錄的時間，另加 `data.ingested_at`。
- 併入後把暫存檔改名為 `.ingested`，不刪除。
- 暫存行的 `case_id` 來自環境變數 `AIOS_CASE_ID`。

## 3. 完整性檢查 `completeness.check_step`

輸入案件與步驟，回傳缺少的項目清單。規則即 `04` 第 6 節的七項。實作時從三個來源交叉比對：證據鏈、tracker 的步驟工單（`action_ids`）、閘道的動作請求儲存。

回傳的每個缺項要具體，例如：`動作 01J… (invoice.issue) 缺少 verification 紀錄`。

## 4. MCP 工具

| 工具 | 額外規則 |
|---|---|
| `append_decision` | `summary` 必填且不超過 500 字；`actor` 必須在名冊；寫入 `kind: decision` |
| `append_review` | `actor` 必須是名冊中的驗證者；寫入 `kind: independent_review` |
| `get_case_evidence` | 預設回傳最近 100 筆；`data` 過大時截斷並標示 |
| `verify_chain` | 重算整條鏈；回傳第一個斷點的紀錄編號 |
| `check_step_completeness` | 見上 |

服務沒有任何修改或刪除的工具或函式。

## 5. 命令列工具

`python -m aios.tools.evidence show|verify|export`，用途見 `10-operations-runbook.md` 第 8 節。`export` 產生單一 HTML 檔：時間軸、每筆紀錄的行為者與摘要、鏈驗證結果。

## 6. 驗收

- 竄改任何一行的任何一個字元，`verify` 回報該行為斷點。
- 刪除一行、調換兩行，同樣被偵測。
- 兩個程序併發附加 1000 筆，鏈完整且無遺漏。
- 暫存併入後，每筆暫存行恰有一筆對應紀錄；重複併入不產生重複紀錄。
- 完整性檢查對七項規則各有一個「缺少時回報」的測試。
