# 07 整合：埠、轉接器與契約

## 1. 概念

系統對外只有兩種介面，稱為「埠」。每個埠有一份契約（代理看到的工具）和一到多個轉接器（實際連到哪個產品）。

```
代理 ──用標準工具──> MCP 伺服器（契約） ──轉接器介面──> 轉接器 ──> 外部產品
                     tracker                           local / jira / …
                     erp + gateway                     mock / 未來的真實 ERP
```

| 埠 | 契約 | 現有轉接器 | 租戶在哪裡選 |
|---|---|---|---|
| 工單 | `contracts/tracker.tools.yaml` | `local`（SQLite）、`jira` | `tenant.yaml` → `adapters.work_tracker.kind` |
| ERP 讀取 | `contracts/erp.tools.yaml` | `mock` | `tenant.yaml` → `adapters.erp.kind` |
| ERP 寫入 | `actions.yaml` 的 `erp_op`（只有閘道呼叫） | `mock` | 同上 |
| 對外訊息 | 動作 `message.send` | `mock_outbox` | `tenant.yaml` → `adapters.outbound_messaging.kind` |

**換產品時不動的東西**：代理檔、技能、流程定義、動作目錄、政策、hooks、閘道。**要做的事**：寫一個轉接器、一份對應表，改租戶設定一行，重跑保證情境。

## 2. 工單埠

### 標準模型

四種項目：案件、步驟、核准、例外。各有固定的狀態集合與轉移規則，定義在契約的 `model` 區段。代理只知道這套模型。

### 轉接器介面

每個工單轉接器實作同一組方法（Python 抽象類別，規格在 `specs/tracker-service.md`）：

| 方法 | 說明 |
|---|---|
| `get(item_id)` | 取一個項目，轉成標準形式 |
| `search(type, status, case_id, role, updated_since)` | 查詢 |
| `create(type, fields, idempotency_key)` | 建立；冪等 |
| `update(item_id, fields, expected_version)` | 更新欄位；樂觀鎖 |
| `transition(item_id, to_status, expected_version)` | 轉移狀態 |
| `comment(item_id, body)` | 留言 |
| `get_facts(case_id)` / `set_facts(case_id, facts, expected_version)` | 案件事實 |
| `resolve_human(user_ref)` | 回傳某使用者具備哪些人員角色 |
| `changes_since(cursor)` | 給派工程式用的變更串流 |
| `item_url(item_id)` | 該項目在工單系統的網址，供營運總覽頁連結；沒有網頁介面的轉接器回傳空值 |

狀態轉移規則、角色檢查、依賴檢查、完成條件檢查都在 tracker 服務的共用層，**不在轉接器裡**。轉接器只負責翻譯與儲存，所以寫新轉接器的工作量小，也不會漏掉規則。

### Jira 對應

對應表在 `config/tenants/<id>/adapters/work-tracker.jira.yaml`：

| 標準 | Jira |
|---|---|
| 案件 | Epic |
| 步驟 | Task（父項目為該 Epic） |
| 核准 | 自訂議題類型 Approval |
| 例外 | 自訂議題類型 Exception |
| 狀態 | 每種類型各自的工作流程狀態 |
| 標準欄位 | 自訂欄位（建置時取得代號並填回對應表） |
| 案件事實 | 議題的實體屬性 `aios.facts`（機器讀），並同步一份易讀摘要到描述欄（人讀） |
| 人員角色 | Jira 群組 |
| 版本號 | 議題的更新時間戳加上實體屬性中的計數器 |

Jira 專案的建置步驟在 `specs/jira-bootstrap.md`。

### 關於官方 Atlassian MCP 伺服器

代理**不使用**它。原因：它暴露的是 Jira 的語彙與完整的編輯能力，代理可以用它直接把核准單改成已核准，繞過所有規則。tracker 服務的 Jira 轉接器直接呼叫 Jira REST API。執行期的守衛（G3）會擋掉任何非 AIOS 的 MCP 伺服器。

人在開發或查問題時要用官方伺服器沒有問題，那不在執行期的範圍內。

### 換成別的工單系統

需要對方具備：可自訂狀態與欄位、可存一段結構化資料、可查「某時間之後的變更」、可辨識操作者及其群組。大多數專案管理與服務管理工具都符合。步驟見 `09-extension-guide.md`。

## 3. ERP 埠

### 讀與寫分開

| | 讀 | 寫 |
|---|---|---|
| 誰可以用 | 所有代理 | 只有閘道 |
| 介面 | `erp` MCP 伺服器的唯讀工具 | 閘道內部呼叫轉接器的 `erp_op` |
| 憑證 | 唯讀 | 讀寫 |

這對應 Master Architecture 對連接器的要求：讀、寫、交易權限分離。

### 轉接器介面

| 類別 | 方法 |
|---|---|
| 讀 | 契約中的每個工具各一個方法 |
| 寫 | `actions.yaml` 中每個 `erp_op` 與 `compensation` 各一個方法；每個方法都接受冪等鍵 |
| 模擬 | `preview(erp_op, payload)`：回傳將產生的變更，不實際寫入 |
| 事件 | `events_since(cursor)`：外部世界的事件 |

`preview` 是模擬的基礎。真實 ERP 若沒有試算功能，轉接器要自己依讀取結果計算預覽。

### 模擬 ERP

SQLite 實作，同時扮演「外部世界」：客戶接受報價、簽回合約、生產完工、交貨確認、銀行入帳都由它依設定產生事件，讓一個案件可以在示範中從頭跑到尾。可切換模擬時鐘，把數週的流程壓縮成幾分鐘。規格在 `specs/mock-erp.md`。

### 換成真實 ERP

1. 寫新轉接器，實作上述介面。
2. 逐一確認每個 `erp_op` 在該 ERP 的對應交易，以及補償方式。無法補償的要在 `actions.yaml` 把 `compensation` 改為 `null`，並重新評估該動作的核准點。
3. 確認欄位語意對應（客戶、產品、價格表、信用額度、單據狀態）。
4. 事件來源：該 ERP 的事件機制、資料庫變更擷取，或定期輪詢。
5. 在測試環境重跑全部保證情境。所有自主等級重新取得。

## 4. 新增第三種埠

例如電子郵件收件、電子發票平台、銀行。判斷放哪裡：

| 情況 | 作法 |
|---|---|
| 是「生意上門」的新入口 | 寫一個入口連接器：把來信或表單轉成一張案件工單。不需要新埠，也不動代理。 |
| 是代理要讀的新資料來源 | 加到 `erp` 契約，或開新的唯讀 MCP 伺服器並寫契約 |
| 是會改變外部狀態的新操作 | 在動作目錄加新動作，由閘道呼叫新轉接器。**一律走閘道** |

入口連接器的最小規格：收到訊息 → 建立案件（`process_id: o2c`、`facts.inquiry.raw_text`、`facts.inquiry.channel`）→ 用來源訊息的識別碼當冪等鍵。之後的一切由派工程式接手。

## 5. 契約的版本規則

- 契約檔有 `schema_version`。加工具、加選填欄位不升版；改名、刪除、改語意要升版。
- 代理檔的 `tools` 引用契約中的工具名稱。驗證腳本會檢查每個引用都存在。
- MCP 伺服器名稱（`tracker`、`erp`、`gateway`、`evidence`）是公開介面的一部分，改名會影響代理檔、hooks 與權限設定。
