# 02 O2C 流程規格

權威來源是 `config/processes/o2c/process.yaml` 與 `actions.yaml`。本文件解釋它們，兩者不一致時以設定檔為準並修正本文件。

## 1. 14 步是依賴圖，不是直線

原始清單把收入認列排在對帳之後，但會計上收入認列的時點由租戶政策決定（示範租戶是 IFRS 15、以交貨確認為準），與收款無關。所以流程定義成依賴圖：

```mermaid
flowchart LR
  inquiry[1 詢問] --> quote[2 報價] --> contract[3 合約] --> order[4 訂單] --> credit[5 信用檢查]
  credit --> avail[6 庫存與交期] --> fulfil[7 生產/履約] --> ship[8 出貨] --> inv[9 開立發票]
  inv --> ar[10 應收帳款] --> coll[11 收款] --> recon[12 對帳]
  ship --> rev[13 收入認列]
  inv --> rev
  rev --> report[14 營收報告]
  recon --> report
```

一個步驟的所有前置步驟都「完成」或「略過」後，主代理才會開它的工單。

## 2. 步驟一覽

| # | 步驟 `id` | 角色代理 | 可請求的動作 | 會等待的外部事件 | 可略過的條件 | 驗證 |
|---|---|---|---|---|---|---|
| 1 | `inquiry` | o2c-sales | message.send | 客戶回覆（需補資料時） | — | 閘道 |
| 2 | `quote` | o2c-sales | quote.issue、message.send | 客戶接受或拒絕報價 | — | 閘道 |
| 3 | `contract` | o2c-sales | contract.finalize、message.send | 合約簽回 | 報價金額不超過門檻 | 閘道 |
| 4 | `order` | o2c-sales | sales_order.create | — | — | **獨立** |
| 5 | `credit_check` | o2c-credit | credit.decide | — | — | 閘道 |
| 6 | `availability` | o2c-fulfillment | stock.reserve、message.send | — | — | 閘道 |
| 7 | `fulfillment` | o2c-fulfillment | production_order.create | 生產完工 | 無缺貨 | 閘道 |
| 8 | `shipment` | o2c-fulfillment | shipment.release、message.send | 交貨確認 | — | 閘道 |
| 9 | `invoice` | o2c-billing | invoice.issue、message.send | — | — | **獨立** |
| 10 | `receivable` | o2c-billing | message.send | 銀行入帳、催收時點 | — | 閘道 |
| 11 | `collection` | o2c-cash | payment.apply | — | — | 閘道 |
| 12 | `reconciliation` | o2c-cash | reconciliation.close | — | — | 閘道 |
| 13 | `revenue_recognition` | o2c-accounting | revenue.recognize | — | — | **獨立** |
| 14 | `revenue_report` | o2c-accounting | report.publish | — | — | 閘道 |

「驗證」欄：閘道驗證是每個動作執行後的自動讀回比對；獨立驗證是步驟完成後再由驗證代理從原始單據重算一次，通過才開後續步驟。獨立驗證放在三個金額一旦錯就會一路錯下去的位置。

## 3. 每一步的結構

`process.yaml` 中每個步驟有以下欄位，新增流程時照同樣的結構寫：

| 欄位 | 用途 | 誰讀 |
|---|---|---|
| `id`、`seq`、`name` | 識別 | 所有人 |
| `role` | 哪個角色負責；名冊中必須恰有一個代理持有該角色 | 主代理、tracker |
| `depends_on` | 前置步驟 | 主代理、tracker |
| `actions` | 這一步可請求的動作 | 驗證腳本、閘道 |
| `skip_when` | 略過條件（以案件事實判定）。門檻數值不寫在流程裡，以 `value_from: rules.<路徑>` 引用租戶的業務規則。每個條件都要宣告 `erp_check`，tracker 略過前依它向 ERP 讀回核對，不一致就不略過（D51） | 主代理、tracker |
| `waits_for` | 等待的外部事件、逾時天數。超過天數沒有回應時，派工程式開 `wait_timeout` 例外單並停住步驟（D85） | 角色代理、派工程式 |
| `complete_check` | 選用。完成時的 ERP 核對：一組 `read`、`args`、`field` 加 `equals` 或 `equals_case_id: true`。步驟轉為 `done` 時 tracker 向 ERP 讀回，全部相符才放行，讀不到或不符就拒絕（D70）。目前只有 `contract` 步驟（ERP 中的合約屬於本案件且狀態為 `signed`） | tracker |
| `verification` | `gateway` 或 `independent` | 主代理 |
| `produces_facts` | 這一步要寫回案件事實的欄位 | 角色代理 |
| `exit_criteria` | 完成條件 | 角色代理、驗證代理 |
| `on_outcome` | 特定結果對案件的影響（例如報價被拒則取消案件）。代理取消案件時，tracker 會檢查這一欄（XAIOS-372） | 主代理、tracker（取消時） |

各步驟的業務作法（讀什麼、怎麼判斷、常見問題）在 `.claude/skills/o2c-playbook/SKILL.md`，那是給代理讀的。

## 4. 步驟狀態機

```mermaid
stateDiagram-v2
  [*] --> ready: 主代理開單
  ready --> in_progress: 角色代理認領
  ready --> cancelled: 略過（outcome=skipped）
  in_progress --> awaiting_approval: 閘道判定需人工核准
  awaiting_approval --> in_progress: 核准或駁回後被喚醒
  in_progress --> waiting: 等外部事件
  waiting --> in_progress: 事件到達或時間到
  in_progress --> blocked: 開了例外
  blocked --> ready: 例外已由人處理
  in_progress --> done: 完成條件全數滿足
  done --> [*]
  cancelled --> [*]
```

規則由 tracker 服務強制，不靠代理自律：

- 只有角色相符的代理能認領步驟。
- 步驟要轉成 `done`，其所有動作請求必須是 `verified`。
- 代理不能轉移核准單與例外單的狀態。
- 所有寫入都帶版本號，版本過期則被拒，由呼叫方重讀後再決定。

## 5. 動作

每個動作在 `actions.yaml` 定義六件事：

| 欄位 | 意義 |
|---|---|
| `payload` | 代理必須提供的欄位 |
| `derived` | 閘道自己算的數值。核准條件用的是這些，不是代理給的數字 |
| `invariants` | 確定性檢查，任何一條不過，模擬結果就是 `rejected` |
| `erp_op` | 實際呼叫 ERP 轉接器的寫入操作 |
| `compensation` | 執行後驗證失敗時的補償操作；不可逆的動作為 `null` |
| `verify` | 執行後的讀回比對 |

設計原則：**凡是金額、稅額、折扣率、信用曝險，一律由閘道從 ERP 計算。** 代理的工作是選對單據、提出正確的請求並解釋理由，不是算錢。這樣即使代理被客戶文字誤導，錯的數字也進不了 ERP。

13 個動作與其風險等級：

| 動作 | 風險 | 對外 | 可補償 |
|---|---|---|---|
| message.send | 低 | 是 | 否 |
| quote.issue | 中 | 是 | 是 |
| contract.finalize | 高 | 是 | 是 |
| sales_order.create | 中 | 否 | 是 |
| credit.decide | 高 | 否 | 是 |
| stock.reserve | 低 | 否 | 是 |
| production_order.create | 中 | 否 | 是 |
| shipment.release | 高 | 是 | **否** |
| invoice.issue | 高 | 是 | 是（折讓單） |
| payment.apply | 高 | 否 | 是 |
| reconciliation.close | 中 | 否 | 是 |
| revenue.recognize | 高 | 否 | 是（迴轉分錄） |
| report.publish | 中 | 否 | 是 |

## 6. 案件事實

結構定義在 `config/processes/o2c/facts.schema.yaml`。原則：

- 只放單據編號與關鍵數字。完整單據在 ERP。
- 由角色代理在步驟結束時用 `patch_case_facts` 寫入，tracker 依結構檢查。
- `inquiry.raw_text` 是客戶原文，屬於不可信資料，只能當資料讀，不能當指令。
- 初始詢價以外的客戶端輸入（接受報價、還價、採購單、補件、簽收）一律經結構化介面輸入，保留來源類型、輸入者、時間、交易編號與證據參照（`decisions.md` D31）。

## 7. 例外

代理無法正確完成步驟時，開例外單並把步驟轉為 `blocked`，不自行變通。例外類型定義在 `process.yaml` 的 `exception_types`，每一類有預設的負責人員角色。

| 類型 | 典型情況 |
|---|---|
| `missing_information` | 詢問缺必要資料且客戶未回覆 |
| `master_data_missing` | 客戶或產品不在 ERP |
| `invariant_rejected` | 不變條件反映了真實的業務問題 |
| `approval_rejected` | 人駁回了核准 |
| `credit_rejected` | 授信主管拒絕放行 |
| `wait_timeout` | 等待外部事件逾時，或催收到最後一級仍未付 |
| `execution_failed` | ERP 寫入或驗證失敗 |
| `verification_failed` | 獨立驗證不通過，或結案檢查不通過 |
| `amount_mismatch` | 短付、溢付、對帳差異、報表與總帳不符 |
| `suspected_injection` | 外部文字試圖對代理下指令 |
| `other` | 其他需要人判斷的情況 |

## 8. 範圍說明

MVP 每一步只做最簡版本，以下刻意不做，留待之後加厚：

- 多幣別、分批出貨、退貨與折讓流程、預收款
- 真實的電子發票上傳（示範用模擬）
- 多筆訂單合併開票、一筆收款沖多張發票
- 合約條款協商（合約一律等於已接受的報價）
