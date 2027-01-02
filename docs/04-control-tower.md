# 04 控制塔：動作閘道、核准與證據

本文件說明「代理想做一件事」到「這件事真的發生並留下證據」之間的每一關。對應 Master Architecture 的 L5 與共用交易控制鏈。

## 1. 控制鏈

```mermaid
sequenceDiagram
  participant A as 角色代理
  participant H as Hook 守衛
  participant G as 動作閘道
  participant T as 工單系統
  participant P as 人（核准者）
  participant E as ERP
  participant V as 證據

  A->>H: simulate_action(actor, action_type, payload)
  H-->>A: 身分不符或不在名冊 → 拒絕
  H->>G: 放行
  G->>G: 讀 ERP、算衍生事實、跑不變條件、評估核准點
  G->>V: simulation、policy_evaluation
  G-->>A: simulated（效果預覽、是否需核准）或 rejected
  A->>V: append_decision（為什麼）
  A->>G: submit_action(action_id, rationale)
  alt 需要人工核准
    G->>T: 建立核准單，步驟轉 awaiting_approval
    G-->>A: pending_approval
    Note over A: 代理結束，不等待
    P->>T: 核准或駁回
    Note over A: 派工程式喚醒案件
  else 不需要
    G->>V: approval（auto_by_policy，記錄核准點模式）
    G-->>A: approved
  end
  A->>G: execute_action(action_id)
  G->>T: 自行查核准單：已核准？核准者具備角色？不是送出者本人？
  G->>E: 寫入（帶冪等鍵）
  G->>E: 讀回比對
  G->>V: execution、verification
  G-->>A: verified，或 failed → 補償 → compensated
```

## 2. 動作請求的狀態

```mermaid
stateDiagram-v2
  [*] --> simulated
  [*] --> rejected: 不變條件不過
  simulated --> submitted
  simulated --> expired: 超過 60 分鐘
  submitted --> approved: 政策判定不需人工
  submitted --> pending_approval
  pending_approval --> approved: 人核准
  pending_approval --> denied: 人駁回
  pending_approval --> expired: 逾時且政策為 reject
  approved --> executing
  executing --> executed
  executed --> verified
  executed --> failed: 讀回不符
  executing --> failed: 寫入失敗
  failed --> compensated
  verified --> [*]
  denied --> [*]
  compensated --> [*]
```

閘道強制的規則（完整版在 `contracts/gateway.tools.yaml`）：

1. **內容綁定。** 模擬時對 payload 取雜湊。送出與執行都針對這個雜湊；人核准的也是這個雜湊。內容要改就得重新模擬，原來的核准不適用。
2. **核准不由代理轉交。** `execute_action` 不接受任何核准憑證。閘道自己去工單系統查核准單。
3. **核准者資格。** 決定者必須具備核准點指定的人員角色，且不是送出該動作的身分。
4. **冪等。** 同一個 `action_id` 執行兩次，ERP 只會被寫一次。
5. **執行後必驗證。** 讀回不符則標記失敗並執行補償；無法補償的動作（出貨）直接開例外。
6. **自主等級 L1 的動作只能模擬，不能送出。**
7. **職責分離。** 動作可宣告 `separation_of_duties`：同一案件中，列出的動作必須由不同的代理執行。閘道在送出時檢查。R2R 批次過帳另查前期案件：上期暫估的迴轉分錄不能由產生它的代理過帳，查不到產生者也不過帳（`docs/specs/gateway.md` 第 3 節）。用於 P2P 的付款授權與執行（`13` 第 4 節），以及 R2R 的過帳、簽核與發布（`14` 第 5 節）。

## 3. 核准點：可切換的開關

每個動作在 `config/tenants/<id>/policy/approvals.yaml` 有一個核准點：

| 模式 | 行為 |
|---|---|
| `off` | 不需人工。閘道自動核准，並寫下一筆 `approval` 證據，註明「政策自動核准、當時的核准點模式與政策版本」。 |
| `required` | 每次都要人核准。 |
| `conditional` | `when` 條件成立才要人核准。條件用的是閘道算的衍生事實。 |

條件的寫法是資料，不是程式：

```yaml
quote.issue:
  mode: conditional
  when:
    any:
      - {fact: derived.amount_twd, op: gt, value: 1000000}
      - {fact: derived.discount_pct, op: gt, value: 10}
  approver_role: sales_manager
```

同一個動作可以有不同金額或風險層級的核准者。`escalations` 是依序列出的升級條件，格式與 `when` 相同，各帶一個 `approver_role`：

```yaml
quote.issue:
  mode: conditional
  when:
    any:
      - {fact: derived.discount_pct, op: gt, value: 10}
      - {fact: derived.margin_pct, op: lt, value: 15}
  approver_role: sales_manager          # 沒有任何升級條件成立時的核准者
  escalations:
    - when:
        any:
          - {fact: derived.discount_pct, op: gt, value: 20}
          - {fact: derived.margin_pct, op: lt, value: 10}
      approver_role: finance_manager    # 依檔案順序，第一個成立的升級條件決定核准者
```

升級條件只改變「誰」核准，不會降低任何要求：`conditional` 模式下，`when` 或任一升級條件成立都要人工核准；`required` 模式一律要人工核准，核准者依升級條件決定；`off` 模式不允許有 `escalations`（設定不合規則拒絕啟動）。事實缺少時，升級條件視為成立（取較高層級的核准者，見 `decisions.md` D28 與 D30）。

可用的事實來源只有三種：`payload.*`、`derived.*`（必須在動作目錄中宣告）、`case.*`。運算子：`eq ne gt gte lt lte in`。驗證腳本會檢查條件引用的事實是否存在。流程定義中的略過條件使用同一套寫法，另可用 `value_from: rules.<路徑>` 引用租戶業務規則的數值。

條件引用的事實取不到時，結果由呼叫方指定，求值函式沒有預設值：核准點的 `when` 視為成立（缺資料就要求人工核准）；流程的 `skip_when` 視為不成立（缺資料就不略過，步驟照做）。兩邊都落在安全的一邊（`decisions.md` D28）。

**開關的上限由自主等級決定，等級的上限可由流程定義決定。** 動作可在動作目錄中宣告 `autonomy_cap`，租戶授予的等級不得超過它。P2P 的付款授權、R2R 的報表簽核與發布上限皆為 L2，因此其核准點永遠是必須人工，任何租戶設定都改不了。

 例如 `invoice.issue` 的等級是 L2，核准點就只能是 `required`；想改成 `off` 必須先把等級提到 L4，而那需要保證紀錄（見 `05`）。這條限制由 `validate_config.py` 與閘道啟動時檢查，設定不合規則閘道拒絕啟動。

切換核准點的操作步驟在 `10-operations-runbook.md`。

## 4. 核准單

閘道建立的核准單包含核准者做決定所需的一切，核准者不必另外打開 ERP：

- 動作類型、案件、步驟、送出的代理
- 效果預覽（將建立或變更什麼單據、金額）
- 觸發核准的原因（哪幾條條件成立）
- 代理的理由，以及所引用的 ERP 單據編號
- 不變條件的檢查結果
- 核准期限

核准者把核准單轉為「已核准」或「已駁回」，可留言。駁回時的留言會被角色代理讀到，並寫進例外單。

代理不得因為被駁回就換個說法或微調內容重送。只有核准者在留言中明確要求修改時，才可以提出新的請求，並在理由中註明。

## 5. 兩層強制

| 控制 | 第一層：Claude Code | 第二層：服務端 |
|---|---|---|
| 代理只能用自己的身分 | hook 比對 `actor` 與 `agent_type`（G1） | 閘道與 tracker 依名冊檢查 `actor` |
| 代理只能請求名冊授予的動作 | hook 檢查名冊（G2） | 閘道檢查名冊 |
| 代理不能直接寫 ERP | ERP 伺服器沒有寫入工具；執行期無 shell（G3） | ERP 寫入憑證只有閘道程序持有 |
| 代理不能改政策與名冊 | 執行期無檔案寫入工具；hook 保護路徑（G3、G4） | 檔案系統權限：執行身分對 `config/` 唯讀 |
| 代理不能改證據 | hook 保護 `var/`（G4） | 證據服務只有附加；雜湊鏈可驗 |
| 代理不能自己核准 | tracker 不提供轉移核准單的工具 | 閘道檢查決定者是人、具備角色、不是送出者 |
| 步驟不能虛報完成 | — | tracker 檢查所有動作為 `verified` |
| 職責分離（如付款的提案與授權） | hook 依名冊拒絕未授予的動作；驗證腳本拒絕同一代理持有兩邊動作的名冊 | 閘道比對同一案件中兩個動作的行為者；迴轉分錄的過帳另比對前期案件的產生者 |

第一層的實作在 `.claude/hooks/pretool_guard.py`，已可執行並通過基本測試。第二層隨各服務實作。

`AIOS_MODE` 決定守衛的嚴格程度：

| 模式 | 用途 | shell | 檔案寫入 | 無身分的呼叫 |
|---|---|---|---|---|
| `build` | 開發這個儲存庫 | 可 | 可（`var/` 除外） | 可 |
| `runtime` | 正式執行 | 禁 | 禁 | 禁 |
| `assurance` | 跑保證情境 | 禁 | 禁 | 禁 |

`build` 模式另有規則 G5：一律拒絕呼叫四個產品 MCP（tracker、erp、gateway、evidence）；hook 也不寫暫存區（見 D26）。

`AIOS_MODE` 區分大小寫，未設定視為 `build`；值不是上表三者之一（例如 `Runtime`、空字串、`dev`）時，以最嚴格的規則處理：G3、`runtime` 的 G4 與 G5 同時適用，也不寫暫存區（見 D27）。

## 6. 證據

### 誰寫什麼

| 種類 `kind` | 寫入者 | 時機 |
|---|---|---|
| `run_started`、`run_finished` | 派工程式 | 每次執行的頭尾 |
| `tool_call` | PostToolUse hook | 每一次 AIOS 工具呼叫與每一次派工（僅 `runtime`、`assurance`）；記錄呼叫參數中的鍵與工具回應產生的 `action_id`、`item_id`（`response_keys`，D67） |
| `tool_intent` | PreToolUse hook（守衛） | 守衛放行的每一次 gateway、tracker 工具呼叫，在送出之前（僅 `runtime`、`assurance`）；記錄與 `tool_call` 相同的呼叫鍵，沒有回應內容。只有 `tool_call` 遺失時，R5 才採用（D72） |
| `guard_denial` | PreToolUse hook、各服務 | 每一次拒絕（`runtime`、`assurance`；`build` 模式的 hook 不寫，見 D26） |
| `work_item_change` | tracker | 每一次工單寫入 |
| `decision` | 代理（`append_decision`） | 每個非顯然的判斷之前 |
| `simulation`、`policy_evaluation`、`approval`、`execution`、`verification`、`compensation` | 閘道 | 動作請求的每次狀態變化 |
| `exception` | tracker | 開例外單時 |
| `independent_review` | 驗證代理（`append_review`） | 獨立驗證完成時 |
| `config_change` | 設定變更工具 | 人改了政策、自主等級或名冊 |
| `external_input` | 模擬 ERP 的客戶輸入函式 | 客戶端的每一次輸入（接受報價、還價、採購單、補件、簽收），含來源類型、輸入者、時間、交易編號（D31） |

### 一個步驟要有哪些證據才算完整

`check_step_completeness` 檢查以下各項，缺一即不完整：

1. 認領與完成（或略過）各有一筆 `work_item_change`。
2. 至少一筆代理的 `decision`。
3. 步驟上的每個動作請求各有：`simulation`、`policy_evaluation`、`approval`、`execution`、`verification`。
4. `approval` 若是人工，記錄了決定者、其角色、決定時間；若是自動，記錄了核准點模式與政策版本。
5. 每一筆閘道與 tracker 的寫入紀錄，都能逐筆對到造成它的 `tool_call`：同一案件、同一 `run_id`、工具名稱相符、呼叫的鍵（表列的 `action_id`、`item_id`，或模擬失敗時的 `step_item_id` 加 `action_type`）相同。同一個呼叫可以對到它造成的多筆紀錄。查詢類工具不算；鍵取自 hook 記下的呼叫參數與工具回應（`response_keys`），不採信代理自述。沒有任何豁免（D69）。唯一的後備：找不到符合的 `tool_call` 時，可用符合的 `tool_intent`，前提是沒有任何 `tool_call` 與它的 `tool_use_id` 相同（D72）。對應表見 `specs/evidence-service.md` 第 3 節。
6. 流程標示為獨立驗證的步驟，有一筆結論為 `pass` 的 `independent_review`。
7. 被略過的步驟，有一筆引用了案件事實的 `decision`。

### 雜湊鏈

每筆紀錄含 `prev_hash` 與 `hash`，每租戶每案件一條鏈，存於 `var/<tenant>/evidence/<case_id>.jsonl`。`verify_chain` 重算整條鏈。結案前主代理必須驗鏈。鏈斷裂會觸發自主等級的暫停（`autonomy.yaml` 的 `downgrade_triggers`）。

紀錄結構見 `config/schemas/evidence-record.schema.yaml`，服務規格見 `specs/evidence-service.md`。
