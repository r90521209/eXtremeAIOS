# 規格：tracker 服務

契約：`contracts/tracker.tools.yaml`。本服務是流程狀態的唯一真實來源的標準介面。

## 1. 結構

```
MCP 工具 ──> rules.py（規則層，與產品無關） ──> 轉接器（local / jira） ──> 儲存
                 │
                 └──> evidence.chain.append(work_item_change)
```

規則層做所有檢查；轉接器只做翻譯與儲存。

## 2. 規則層

| 規則 | 檢查 | 失敗時的錯誤碼 |
|---|---|---|
| 身分 | `actor` 在名冊中 | `NOT_IN_ROSTER` |
| 類型限制 | 代理只能建立步驟與例外；不能轉移核准與例外 | `FORBIDDEN_TYPE` |
| 案件狀態 | 案件不是 `open`（即 `on_hold`、`closed`、`cancelled`）時，拒絕建立步驟與認領步驟；建立例外單仍允許（D36）。本機 adapter 在寫入交易內原子檢查；Jira adapter 只有預先檢查，存在競爭窗口（見 D36 代價） | `INVALID_STATUS` |
| 步驟存在 | `step_id` 在流程定義中 | `UNKNOWN_STEP` |
| 依賴 | 建立步驟時，所有 `depends_on` 為 `done`，或為 `cancelled` 且 `outcome=skipped` | `DEPENDENCIES_NOT_MET` |
| 建立者 | 只有該流程的主代理能建立步驟 | `FORBIDDEN_TYPE` |
| 開案固定事實 | 流程定義的 `case.case_facts_fixed_at_creation` 宣告的欄位，開案後不准代理修改：`patch_case_facts` 的 patch 新增、變更或刪除任一個宣告欄位（值相同的重複寫入不算變更），且 `actor` 是名冊中的代理，就整個 patch 拒絕，不部分套用。不檢查人與服務身分（D54） | `FORBIDDEN_TYPE` |
| 認領 | 步驟為 `ready`，或為 `in_progress` 且沒有租約或租約已過期；`actor` 的角色等於步驟的角色 | `INVALID_STATUS`、`ALREADY_CLAIMED`、`ROLE_MISMATCH` |
| 轉移 | 在契約的 `transitions` 表內 | `INVALID_TRANSITION` |
| 案件恢復與取消 | 案件是 `on_hold` 時，代理不能用 `set_case_status` 改為 `open` 或 `cancelled`。例外單解決了也一樣。只有人能恢復或取消（第 3 節）。拒絕寫一筆 `guard_denial`，規則名 `held_case`（XAIOS-371） | `FORBIDDEN_TYPE` |
| 代理取消案件 | 代理用 `set_case_status` 把 `open` 的案件改為 `cancelled` 時，至少要有一個步驟是 `done`，而且流程定義中該步驟的 `on_outcome[<結果>].case` 是 `cancelled`。資料缺少或格式不對也拒絕。其他情況開例外單交給人決定。拒絕寫一筆 `guard_denial`，規則名 `cancel_case`（XAIOS-372） | `FORBIDDEN_TYPE` |
| 轉移者 | 角色代理只能轉移自己持有租約的步驟；例外：`waiting → in_progress` 與 `awaiting_approval → in_progress` 由角色與流程相符的代理執行，不需租約。主代理只能做兩種轉移：`ready → cancelled`（略過，見下）與 `blocked → ready`（其例外單已解決）。任何代理都不能用 `transition_item` 把步驟轉為 `awaiting_approval`，只有閘道的內部函式 `await_approval()` 能做（D42） | `FORBIDDEN_TYPE` |
| 略過 | `outcome=skipped` 時，由服務自己以案件事實重新求值 `skip_when`；不成立則拒絕。條件引用的事實不存在時視為不成立（不略過，D28）。求值前，條件引用的每個事實先和 ERP 核對：依流程定義在該條件宣告的 `erp_check`（ERP 讀取函式、指出單據的案件事實、欄位，另可帶讀取函式的選用參數，例如 `get_entities` 帶案件的 `cutoff.close_run_id`），由服務自己以唯讀方式向 ERP 讀回，值必須等於案件事實；不相等、讀不到或條件沒有宣告 `erp_check`，都拒絕略過（D51） | `INVALID_TRANSITION` |
| 完成 | 轉為 `done` 時，步驟上的 `action_ids` 中，狀態不是 `rejected`、`denied`、`expired` 的每一個都為 `verified`；步驟有 `action_ids` 時至少一個為 `verified`（向閘道的儲存查詢；查不到的動作視為未驗證）（D37）；流程定義設定 `steps_require_verified_action: true` 的流程（目前只有 R2R），步驟即使沒有 `action_ids` 也必須至少一個為 `verified`，否則不能轉為 `done`；tracker 只檢查至少一個已驗證的動作，不檢查其類型是否屬於該步驟宣告（D63）；步驟宣告的 `produces_facts` 欄位已存在於案件事實（事實結構允許 `null` 的欄位，值為 `null` 也算存在）；步驟在流程定義宣告 `complete_check` 時（目前只有 O2C、P2P 的 `contract`），在以上檢查都通過後，由服務自己以唯讀方式向 ERP 讀回每一筆核對（`read`、`args`、`field`，與 `erp_check` 同形），值必須等於該筆的 `equals` 字面值，或（`equals_case_id: true`）等於步驟所屬案件的編號；案件事實取不到、讀不到、tracker 沒有接上 ERP、欄位缺少或不相符，都拒絕，訊息指出是哪一筆核對（D70） | `EXIT_CRITERIA_EVIDENCE_MISSING` |
| 等待 | 轉為 `waiting` 時，`wake_on` 必須是流程為該步驟定義的事件的子集 | `INVALID_TRANSITION` |
| 樂觀鎖 | `expected_version` 等於目前版本 | `CONFLICT` |
| 事實結構 | 合併後的案件事實符合流程的事實結構 | `SCHEMA_VIOLATION` |
| 結案 | 所有步驟為完成或略過，且沒有待決的核准與未解決的例外；每個步驟（含略過的步驟）都通過證據完整度檢查（`check_step`：CHAIN、R1 至 R7，見 evidence-service.md）。檢查前先併入目前 `run_id` 的暫存（`final=False`）。缺項時訊息列出步驟與規則；檢查無法執行（來源未接上、讀不到、證據鏈斷裂）一律拒絕（D64） | `OPEN_ITEMS_REMAIN` |

步驟的 `outcome` 只屬於這一次轉移：`transition_item` 沒有給 `outcome` 就清除先前的值，所以先前被駁回留下的結果不會算進之後的完成（XAIOS-372）。步驟離開 `in_progress` 時清除租約。恢復為 `in_progress` 後沒有租約，須以 `claim_item` 取得（D35）。`patch_case_facts` 是 JSON merge patch，但有一項不同：事實結構允許 `null` 的欄位，patch 給 `null` 時存成 `null` 值而不是刪除；其他欄位的 `null` 仍代表刪除（D35）。開案固定事實的拒絕寫一筆 `guard_denial` 證據（規則名 `fixed_facts`），案件事實與版本都不變（D54）。

完成核對（`complete_check`）與略過核對（`erp_check`，D51）共用 tracker 伺服器的唯讀 ERP 讀取；只有該伺服器接上，其他程序內建立的規則層沒有 ERP，凡宣告 `complete_check` 的步驟都不能轉為 `done`（拒絕，D70）。

核准單只能由閘道建立。閘道在同一個程序空間內直接呼叫規則層的內部函式 `create_approval()`，該函式不對外暴露為 MCP 工具。

步驟轉為 `awaiting_approval` 同樣只能由閘道做，經內部函式 `await_approval()`（不對外暴露為 MCP 工具）：步驟必須是 `in_progress`（已是 `awaiting_approval` 時不變）；該動作必須在步驟的 `action_ids` 中，且有一張對應的 `pending` 核准單，否則拒絕。轉移時清除租約（D35）。契約的轉移表仍允許 `in_progress → awaiting_approval`；限制在規則層對「誰能做」的檢查。恢復為 `in_progress` 的方式不變（見規則表的「轉移者」）。

閘道自動降級時（docs/05-assurance-autonomy.md 第 5 節，D56 (4)），經內部函式 `open_gateway_exception()`（不對外暴露為 MCP 工具）開例外工作項：只能建立 `exception`，例外類型須為該案件流程已宣告者（驗證失敗用 `verification_failed`，不變條件拒絕用 `invariant_rejected`），`owner_role` 照流程宣告；以呼叫方給的鍵冪等；照常寫 `work_item_change` 與 `exception` 證據，actor 為閘道服務。服務身分名單（下節）不因此擴大。

### 服務身分（D50、D85）

規則層另認一種不在名冊的身分：程式常數 `SERVICE_IDENTITIES`，目前只有 `service:dispatcher`。它只能做兩件事，並照常寫證據，actor 為該身分；其他任何操作都回 `NOT_IN_ROSTER`：

1. `create_item` 且 `type=exception`（流程已宣告的任一例外類型；`owner_role` 照流程宣告），寫 `work_item_change` 與 `exception` 證據。
2. 內部函式 `time_out_wait(actor, run_id, step_item_id, expected_version, summary_md)`（D85，不對外暴露為 MCP 工具）：把等待逾時的步驟交給人。
   - 條件：案件為 `open`；步驟是 `waiting`（否則 `INVALID_STATUS`）；版本相符（否則 `CONFLICT`）；流程定義宣告 `waits_for.on_timeout: exception`（否則 `INVALID_STATUS`）。拒絕時工單不變，只寫一筆 `guard_denial`（唯一例外見「順序」）。是否真的逾時由呼叫者判斷，這裡不檢查時間。
   - 順序：先開 `wait_timeout` 例外單（帶 `step_id`，負責角色照流程宣告），以「步驟工作項編號加這次等待開始時的版本」冪等；再把步驟改為 `blocked`，清除租約與喚醒條件。步驟還沒停住就失敗時可以整個重做，例外單不會重複。兩次寫入之間步驟剛好被改動或案件被關閉時，第二步被拒絕，已開的例外單留給人處理。
   - 證據：`create_item`（含 `exception`）與 `time_out_wait` 的 `work_item_change`，寫在案件層級，不帶 `step_id`，步驟記在 `data.step_id`（理由見 D85）。

tracker MCP 伺服器在呼叫規則層之前，拒絕任何以 `service:` 開頭的 actor（`NOT_IN_ROSTER`），所以代理無法使用；只有程序內的呼叫者（派工程式）可以。原因：這兩件事都只把工作交給人，不寫 ERP、不核准、不推進案件。

## 3. 人的決定

人直接在工單系統操作，不經過 MCP 工具。服務在讀取核准單或例外單時：

- 透過轉接器的 `resolve_human()` 取得決定者的人員角色。
- 核准單的決定者若不具備 `approver_role`，回傳的標準狀態仍是 `pending`，並附上 `invalid_decision` 註記；同時寫一筆 `guard_denial` 證據。
- 決定者若是代理使用的服務帳號，同樣視為無效。沒有記下決定者的決定也無效。

「決定是否有效」只有一個判斷（規則層的 `invalid_decision_reason`，原因為 `decider_unknown`、`agent_service_account`、`missing_approver_role`）；讀取、`approve` 指令、`expire_approval` 與派工程式都用它（XAIOS-321）：

- 無效的決定視同尚未決定。具備 `approver_role` 的人可以對同一張單重新決定；閘道撤回該動作時（`expire_approval`），該單轉為 `expired`；派工程式不因它喚醒（`dispatcher.md` 第 2 節）。
- 有效的決定不能改，不論誰來改。有效與否以判斷當時的角色資料為準。
- 覆蓋或轉為 `expired` 之前，案件鏈上必須已有這個版本的 `guard_denial`（`rule: invalid_decision`，含決定者與儲存狀態，`refs` 含版本），沒有就先補寫；寫不進去就拒絕，核准單不變。紀錄只增不減。
- 閘道已接受的決定（案件鏈上有閘道服務寫的 `approval` 紀錄，`data.item_id` 是這張單；核准與駁回都算）不能覆蓋，也不能轉為 `expired`，即使決定者事後失去角色：否則工單系統會與閘道及證據互相矛盾。`approve` 指令拒絕（結束碼 1）；`expire_approval` 比照有效的決定，原樣保留。判斷前先驗證案件鏈；讀不到或驗證不過就操作失敗，什麼都不改。
- 殘留限制：閘道還沒讀到的有效決定，在決定者失去角色後仍會判為無效（原本就如此）；閘道改了狀態但寫證據前當掉，鏈上沒有紀錄，這道檢查看不到。
- 角色資料讀取失敗不算「無效」：該次操作失敗，什麼都不改。本機轉接器的身分檔不存在或讀不了是讀取失敗（`TRACKER_UNAVAILABLE`），不是「沒有角色」。
- `expire_approval` 每次重試都遇到版本衝突時，回報 `CONFLICT`，不把未撤回的單當成功回傳。
- 寫入帶核准單的版本號；同時有人決定時，後到的被拒。

本機 adapter 沒有工單系統的介面，人改用指令（不是 MCP 工具，代理不能呼叫，D73）：`python3 -m aios.tools.case resolve-exception <item_id> --as human:<帳號> --resolution "…"`（`open` 的例外單轉為 `resolved`，寫入 `resolution`）與 `python3 -m aios.tools.case cancel <case_id> --as human:<帳號> --reason "…"`（`open` 或 `on_hold` 的案件轉為 `cancelled`）。執行者須為 `human:<id>` 且不在名冊，說明不可空白，不檢查角色；項目不存在、類型或狀態不符時拒絕，不改任何東西、不寫證據（結束碼 1）。成功時先在案件鏈寫一筆 `work_item_change`（actor 為該人，`data.operation` 為 `resolve_exception` 或 `cancel_case`，不帶 `step_id`），寫入成功才改 tracker（寫不進去結束碼 4）。這兩個指令不碰 ERP、閘道動作與核准單。

暫停的案件用第三個指令恢復（D89）：`python3 -m aios.tools.case resume <case_id> --as human:<帳號> --reason "…"`。執行者與理由的要求、拒絕與證據的做法同上（`data.operation` 為 `resume_case`），只接受 `on_hold` 的案件，轉為 `open`。另外兩種情況拒絕：案件還有 `open` 的例外單（訊息列出編號）；`facts.handler` 為 `script`（派工程式永遠不喚醒這種案件）。不碰 ERP、閘道動作、核准單、步驟與例外單。恢復不是核准。恢復與取消同時執行時以版本號比對：兩者讀到同一版本時只有一個成功，輸的那一個可能已留下一筆證據；恢復先寫完、取消才讀案件時，兩個都成功（`open` 的案件可以取消），案件為 `cancelled`。已知限制：檢查例外單之後、改狀態之前又開了新例外單時，案件仍會轉為 `open`，新例外單維持 `open`（派工程式不以 `case_resumed` 喚醒，等例外單解決）。代理不能放行暫停的案件：`set_case_status` 對 `on_hold` 的案件一律拒絕（第 2 節，XAIOS-371）。契約的狀態表仍列出 `on_hold → open、cancelled`，註明只給人用；人用的指令不經過 `set_case_status`。恢復後的喚醒見 `dispatcher.md` 第 2 節。

代替業務主管在 R2R 案件留言，用 `python3 -m aios.tools.r2r_demo case-comment <case_id> --author internal:<名稱> --text "…"`（XAIOS-366，同樣只給人用、不是 MCP 工具）：只接受 `open` 或 `on_hold` 的 R2R `case` 與不空白的內容，作者只能是 `internal:<名稱>`，所以讀回一律包裝為不可信；先在案件鏈寫一筆 `external_input`（原文在 `data`），寫入成功才寫留言，不改其他任何東西，也不喚醒代理。

## 4. `get_case` 的回傳

這是代理最常呼叫的工具，設計成一次給足：

```json
{
  "case": {"id": "...", "status": "open", "process_id": "o2c", "version": 12, "facts": {...}},
  "steps": [
    {"id": "...", "step_id": "quote", "status": "waiting", "role": "sales", "version": 4,
     "wake_on": ["customer.accepted_quote", "customer.rejected_quote"], "wake_at": null,
     "lease": null, "action_ids": ["..."], "outcome": null}
  ],
  "open_approvals": [{"id": "...", "action_id": "...", "status": "pending", "approver_role": "sales_manager"}],
  "open_exceptions": [],
  "recent_human_comments": [
    {"item_id": "...", "author": "human:...", "body": "..."},
    {"item_id": "...", "author": "...", "body": {"untrusted": "..."}}
  ]
}
```

不可信內容的包裝形狀只有一種，與 erp、evidence 伺服器相同（`services-overview.md` 第 3 節規則 7、D41）：來自公司外部的文字，值換成 `{"untrusted": <值>}`。內部人員的留言是純字串，不包裝。

- `case.facts.inquiry.raw_text` 一律包裝，例如 `"raw_text": {"untrusted": "..."}`。只改回傳；儲存的值與事實結構不變。
- 留言依作者判定：作者是名冊中的代理，或 `resolve_human()` 回傳人員角色的人，視為內部；其餘一律視為外部（預設不信任）。外部留言的 `body` 包裝。
- `get_item` 回傳的 `comments` 適用同一條規則。
- 原文逐字保留，不截斷、不改寫。

## 5. 本機轉接器

- SQLite，一個檔案：`items`、`comments`、`changes`（遞增序號，供 `changes_since`）。
- 版本號為整數，每次寫入加一。
- 人員的決定由 `python -m aios.tools.approve <item_id> --as human:fin.mgr --decision approved --note "…"` 或保證執行器注入。指令接受兩種核准單（XAIOS-321）：
  - `pending`：寫入決定，不檢查角色（讀取時判斷，見第 3 節）。
  - `approved` 或 `rejected` 但該決定無效：決定者具備 `approver_role` 才能覆蓋，覆蓋前依第 3 節確認紀錄。
  - 其他情況（有效的決定、閘道已接受的決定、`expired`、覆蓋者不具角色、決定者是名冊中的代理、版本已變）拒絕，結束碼 1，核准單不變。角色讀不到、案件鏈讀不到或驗證不過、紀錄寫不進去，結束碼 4，核准單不變。

## 6. Jira 轉接器

- 直接呼叫 Jira Cloud REST API v3，使用服務帳號的 API 權杖。
- 對應表決定類型、狀態、欄位名稱。案件所屬的 Jira 專案由流程代號查 `projects_by_process` 決定。轉移時先查該議題可用的轉移，再依目標狀態名稱選擇。
- 冪等：建立前以冪等鍵（存在一個自訂欄位或實體屬性）查詢是否已存在。
- 版本：實體屬性 `aios.version` 的整數。更新時先讀後寫並比對；Jira 沒有原生的條件式更新，所以另以派工程式的每案一鎖降低競爭，並在寫入後讀回確認。
- `changes_since`：以 JQL `updated >= …` 查詢，游標為時間戳。
- `resolve_human`：查使用者所屬群組，依對應表轉成人員角色。
- `item_url`：站台網址加上議題代碼。本機轉接器回傳空值。
- 速率限制：遇到 429 依回應標頭退避重試；重試耗盡回傳 `TRACKER_UNAVAILABLE`（可重試）。

實作前請以 Atlassian 官方文件確認 API 的現行版本與驗證方式。

## 7. 契約測試

`tests/contract/test_tracker_adapter.py` 以同一組測試跑過每個轉接器：建立與冪等、查詢、轉移、樂觀鎖衝突、事實的讀寫、變更串流的順序與不遺漏。Jira 的測試在設定了測試專案的環境變數時才執行。

## 8. 驗收

- 規則表的每一列都有一個測試證明違規被拒，且有一筆對應的證據。
- 兩個程序同時認領同一步驟，恰有一個成功。
- 契約測試在本機轉接器全數通過。
