# 規格：動作閘道

契約：`contracts/gateway.tools.yaml`。動作定義：`config/processes/<p>/actions.yaml`。概念說明：`docs/04-control-tower.md`。

閘道是整個系統最關鍵的元件。它的正確性優先於一切。

## 1. 啟動

1. 載入並驗證：動作目錄、名冊、租戶的核准點、自主等級、業務規則。
2. 檢查每個動作都有核准點與自主等級，核准點模式在等級允許的範圍內，等級不超過動作的 `autonomy_cap`，且名冊中沒有代理同時持有需職責分離的兩邊動作。不合規則拒絕啟動。
3. 載入執行期的降級狀態 `var/<tenant>/gateway/autonomy_state.json`，與設定檔取較低者。
4. 檢查暫停旗標 `var/<tenant>/gateway/suspended.json`。存在時所有寫入工具回傳 `SUSPENDED`。
5. 取得 ERP 轉接器（讀寫憑證）與 tracker 規則層的內部介面。

啟動檢查與介面的細節（D34）：

- 第 2 點的核准點模式檢查，閘道**一律執行**，不受租戶 `autonomy.enforce_ceiling` 影響；`validate_config` 的行為不變。比對的是設定檔等級；執行期降級使模式超出有效等級時仍可啟動，由第 5 節視為 `required`。
- ERP 轉接器與 tracker 規則層是兩個注入點，缺任一個即拒絕啟動。本層不定義憑證機制。
- 動作目錄、名冊、核准點、自主等級、業務規則任一檔案為空時拒絕啟動。
- `autonomy_state.json` 是一個 JSON 物件，「動作類型 → 1 至 5 的整數」。檔案不存在代表沒有降級；內容讀不懂（不是合法 JSON、重複的鍵、等級超出範圍、目錄中不存在的動作類型）時拒絕啟動，啟動後的查詢則失敗，不退回設定檔等級。每次查詢重新讀取。檔案由閘道在降級時寫入（見 docs/05-assurance-autonomy.md 第 5 節），人只會刪除或調高項目；閘道不會調高。
- 暫停旗標只看是否存在（空檔、損毀皆算），每次呼叫重新檢查；契約中不是 `access: read` 的工具一律受其限制。

## 2. `simulate_action`

1. 檢查：`actor` 在名冊且被授予此動作；步驟工單存在、屬於該案件、由此 `actor` 持有有效租約；此動作在該步驟的 `actions` 清單內。
2. 以該動作的 payload 結構驗證輸入。
3. 呼叫動作模組的 `derive(payload, erp, rules)`：從 ERP 與業務規則計算衍生事實。**代理提供的金額類欄位一律忽略或僅作比對用。**
4. 呼叫 `check_invariants(payload, derived, erp, rules)`：回傳每條不變條件的結果。
5. 評估核准點（第 5 節）。
6. 呼叫 ERP 轉接器的 `preview(erp_op, payload, derived)` 取得效果預覽。
7. 計算 `payload_hash`（payload 的標準化 JSON 的 SHA-256）。
8. 儲存動作請求（狀態 `simulated` 或 `rejected`），寫 `simulation` 與 `policy_evaluation` 證據。
9. 回傳結果。被拒時，`invariant_results` 中每條失敗都附一句人看得懂的說明。

ERP 預覽被拒絕時（第 6 步），請求以 `rejected` 儲存，`invariant_results` 多一筆保留 id `erp_preview`（`passed: false`，附 ERP 的拒絕原因），因為契約的輸出沒有別的欄位可放原因。`erp_preview` 是保留 id：動作模組不得宣告或回報同名的不變條件（回報者視為 `INTERNAL_ERROR`）；`submit_action` 與完整性檢查要把它當成模擬產生的項目，不是動作宣告的不變條件。

同一步驟、同一動作類型、同一 `payload_hash` 的重複模擬，依既有動作請求的狀態處理（D39）：

- `simulated` 且未超過 60 分鐘：回傳既有請求。
- `simulated` 但已超過 60 分鐘：先轉為 `expired`（寫證據），再建立新請求。
- `rejected`、`expired`：建立新請求。
- 其他狀態（含 `pending_approval`、`approved`、`executing`、`executed`、`denied`、`verified`、`failed`、`compensated`）：回傳既有請求與其實際狀態，不建立新請求。因此被人駁回的內容不能原封不動重送，已執行過的內容也不會再寫一次 ERP。

## 3. `submit_action`

0. 向 tracker 讀取案件狀態：`cancelled` 或 `closed` 時回傳 `INVALID_STATUS`，寫 `guard_denial`（`rule: case_status`），不改任何東西；讀不到回傳 `TRACKER_UNAVAILABLE`（D74）。
1. 動作請求為 `simulated`、未超過 60 分鐘、`actor` 相同。
2. 自主等級為 L1 則回傳 `AUTONOMY_LEVEL`。
3. **重新執行衍生與不變條件檢查**（ERP 的狀態可能在模擬後改變）。有變化則轉為 `expired`，要求重新模擬。
4. 依核准點評估結果：
   - 不需人工：狀態轉為 `approved`，寫 `approval` 證據（`decision: auto_by_policy`，含核准點模式、政策版本、自主等級）。
   - 需人工：呼叫 tracker 規則層建立核准單（內容見 `04` 第 4 節），把步驟轉為 `awaiting_approval`，狀態轉為 `pending_approval`。
5. 把 `action_id` 加到步驟工單的 `action_ids`。

送出前另檢查職責分離：動作若宣告 `separation_of_duties`，查同一案件中列出的動作的動作請求，其 `actor` 不得與本次相同，否則回傳 `SEPARATION_OF_DUTIES`。

跨案件（XAIOS-335）：動作模組可提供 `produced_elsewhere`，回傳本次要處理、但由別的動作產生的單據（動作類型與單據編號）；目前只有 `journal_batch.post` 提供，內容是批次內各迴轉分錄的原分錄（`adjusting_journal.post`）。閘道以自己的動作紀錄找產生者（`execution.erp_refs.document_id`），不分案件、不分狀態；不採 ERP 分錄列上的案件或代理寫的內容。產生者是本次送出者、找不到產生者、或批次讀不完整時，回傳 `SEPARATION_OF_DUTIES`；`guard_denial` 另記衝突的 `action_ids` 或查不到產生者的 `journal_ids`（原分錄編號）。沒有提供此函式的動作只做同案件檢查。讀取批次時的 `ERP_UNAVAILABLE`、`TIMEOUT` 原樣回傳。

## 4. `execute_action`

0. 請求狀態為 `pending_approval` 或 `approved` 時，向 tracker 讀取案件狀態：`cancelled` 或 `closed` 時回傳 `INVALID_STATUS`，寫 `guard_denial`（`rule: case_status`），不改請求狀態、不呼叫 ERP；讀不到回傳 `TRACKER_UNAVAILABLE`。`executing`、`executed` 照第 5 點接續，終態照舊回傳（D74）。
1. `actor` 與送出者相同。
2. 狀態為 `pending_approval` 時，向 tracker 查核准單：
   - 仍待決 → 回傳 `pending_approval`，不改變任何東西。
   - 已駁回 → 轉為 `denied`，寫證據，回傳。
   - 已核准 → 檢查決定者具備 `approver_role`、不是送出者使用的身分、核准單上的 `payload_hash` 與動作請求相同。通過則轉為 `approved` 並寫 `approval` 證據；不通過則寫 `guard_denial`，回傳 `NOT_APPROVED`。
3. 狀態為 `verified` → 直接回傳既有結果（冪等）。
4. 狀態為 `approved`：
   1. 核准紀錄的 `decision` 為 `auto_by_policy` 時，先以目前的有效自主等級（含 `autonomy_state.json`）重新評估核准點；現在需要人工核准，則不寫 ERP，轉為 `expired`，寫 `guard_denial`（`rule: autonomy`），回傳 `EXPIRED`（要求重新模擬，重新送出時走人工核准）。人工核准的請求不重新評估（D62）。接著再跑一次不變條件。失敗則轉為 `expired` 並回傳。
   2. 轉為 `executing`。
   3. 以 `action_id` 為冪等鍵呼叫 ERP 轉接器的 `erp_op`。可重試的錯誤依政策重試。動作模組若匯出 `approval_facts(record)`（目前只有 `supplier_payment.authorize`），其回傳值併入本次寫入的衍生事實，用來讓 ERP 記錄核准的人；來源只有閘道自己的動作紀錄。
   4. 轉為 `executed`，寫 `execution` 證據（含 ERP 回傳的單據編號）。
   5. 呼叫動作模組的 `verify(payload, derived, erp_refs, erp)`：讀回比對。
   6. 通過 → `verified`，寫 `verification` 證據。
   7. 不通過 → `failed`，`verification` 記錄含 `at`（UTC 時間）；若有補償操作則執行並轉為 `compensated`，寫 `compensation` 證據；然後依 docs/05-assurance-autonomy.md 第 5 節評估降級（失敗次數每次從動作紀錄重新數，沒有計數器）。
5. 狀態為 `executing`（前一次執行中斷）：以相同冪等鍵重試 `erp_op`，然後接續。狀態為 `executed`（已寫入、尚未讀回）：不呼叫 ERP 寫入，只用請求中已存的 `execution.erp_refs` 重新執行第 4 點第 5 至 7 步的讀回、轉移與補償。

## 5. 核准點評估

```
gate   = approvals.gates[action_type]
level  = min(autonomy.grants[action_type].level, runtime_downgrade.get(action_type))
if gate.mode not in level_rules[level].allowed_gate_modes:
    effective_mode = "required"           # 執行期降級後，設定檔的模式可能已不被允許
else:
    effective_mode = gate.mode

facts     = {payload, derived, case}
escalated = [e for e in gate.escalations if evaluate(e.when, facts)]    # 缺少事實視為成立

approval_required =
    effective_mode == "required"
    or (effective_mode == "conditional" and (evaluate(gate.when, facts) or escalated))

approver_role = escalated[0].approver_role if escalated else gate.approver_role
```

`escalations` 只決定核准者，不能降低核准要求；`mode: off` 的核准點不得宣告 `escalations`（啟動時檢查）。核准單記下決定出來的 `approver_role`，步驟 4 的「決定者具備 `approver_role`」以它為準，不是 `gate.approver_role`。`policy_evaluation` 證據要寫出成立的升級條件與選定的角色。

`evaluate` 在 `common/conditions.py`：只支援 `all`/`any` 與七個運算子，事實以點號路徑從三個來源取值，取不到的事實由呼叫方指定處理方式，沒有預設值；閘道評估核准點時視為條件成立（**缺資料時傾向要求人工核准**）。略過條件相反，見 `tracker-service.md` 與 D28。

評估結果連同成立的條件逐條寫入 `policy_evaluation` 證據。

## 6. 動作模組

每個動作一個檔案 `gateway/actions/<domain>_<verb>.py`，匯出三個純函式：

```python
def derive(payload, erp, rules) -> dict: ...
def check_invariants(payload, derived, erp, rules) -> list[InvariantResult]: ...
def verify(payload, derived, erp_refs, erp) -> VerificationResult: ...
```

`actions.yaml` 中宣告的每個 `derived` 欄位與每條 `invariants` 都必須在模組中有對應實作；閘道啟動時檢查兩者一致，不一致則拒絕啟動。

實作要點（易錯之處）：

| 動作 | 要點 |
|---|---|
| quote.issue | 單價取自 ERP 價目表的數量級距；折扣率 = 1 − 報價單價／牌價；毛利率用標準成本 |
| sales_order.create | 逐行比對來源單據；`deviates_from_quote` 任何差異即為真 |
| credit.decide | 曝險 = 未收應收 + 本單金額；`release` 需在額度內且無超過門檻的逾期 |
| stock.reserve | 可用量 = 在庫 − 已保留（不含本單既有的保留）；本單該品項的保留量加已出貨量（released 或 delivered）不得超過訂購量（D71） |
| shipment.release | 出貨量不超過本單已保留量，且該品項已出貨量加本次出貨量不得超過訂購量（D71）；地址比對 ERP 登記地址；執行前重查信用狀態 |
| invoice.issue | 金額完全由閘道計算；一張出貨單只能開一次 |
| payment.apply | 付款人、金額、參考號三者皆符合時信心為 1.0，否則依不符項目降低 |
| revenue.recognize | 觸發條件依租戶規則從 ERP 單據判定；期間取觸發日所在期間；金額不含稅 |
| message.send | 收件人必須是 ERP 客戶主檔的聯絡人；內容由範本與變數產生 |

所有 ERP 寫入動作所引用的單據（報價、合約、訂單、出貨單、發票、工單）必須屬於呼叫的案件；不屬於時由 ERP 拒絕：模擬階段的預覽即不通過（`erp_preview`），執行階段寫入時再檢查一次；不產生任何變更（D68）。例外：`message.send` 只發訊息給所引用單據自己的客戶，不改 ERP 單據，只核對客戶。

P2P 的實作要點：

| 動作 | 要點 |
|---|---|
| purchase_requisition.create | 估計金額 = 數量 × 最近採購價（無則用標準成本） |
| budget.commit | 剩餘 = 預算 − 已保留 − 已支出；`requester_limit_exceeded` 比對請購人的權限金額 |
| sourcing.shortlist | 所需家數依估計金額與租戶規則；候選必須在該品項的合格名單且未凍結 |
| rfq.issue | 內容由閘道以請購明細產生，不接受代理提供的自由文字；檢查不含預算與價格 |
| rfq.award | 以完整數量的總成本比較所有有效報價；`price_vs_last_purchase_pct` 以最近採購價為基準 |
| purchase_order.issue | 明細、價格、條件一律取自得標報價；交貨地址必須是公司登記的廠址 |
| goods_receipt.post | 數量取自送貨單；短交與溢交各自計算 |
| quality.record_result | 合格與不合格數量取自檢驗報告；決定必須與報告結果一致 |
| supplier_invoice.register | 統編與銀行帳號逐字比對主檔；重複檢查兩種：同供應商同發票號碼、同供應商同金額同日期 |
| supplier_invoice.match | 數量對品檢合格量、單價對採購單；容許差異取自租戶規則 |
| ap.post | 到期日 = 發票日 + 採購單付款條件 |
| supplier_payment.propose | 帳號取自主檔；`bank_account_changed_days_ago` 在帳號從未變更時回傳一個大數值，不可回傳空值（空值會被視為條件成立） |
| supplier_payment.authorize | 不變條件之一 `independent_review_passed`（D86）：步驟 `payment_proposal` 的獨立驗證中，略過 `reviewed` 只列出其他付款提案的，剩下最新一筆必須是 pass、排在本提案最後一筆 `execution` 之後，而且 `reviewed` 列出本提案（`document_type` 為 `payment_proposal`），`document_id` 與 `content_hash` 都和 ERP 目前的相同；沒有列出任何提案、或列出的編號不是本案件執行過的付款提案（打錯，或誤寫成其他單據的編號）的驗證不略過，所以不會通過；授權當下重讀供應商與發票的付款凍結，有凍結即拒絕（D52）；此動作的 ERP 寫入必須記錄核准的人 |
| supplier_payment.execute | 執行前重讀主檔與發票；金額與帳號必須等於已授權的提案；供應商或發票有付款凍結即拒絕（D52）；無補償，失敗即開例外 |
| payment_reconciliation.close | 比對採購單、合格收貨、發票、應付沖銷、銀行扣款五個數字 |

R2R 的實作要點：

| 動作 | 要點 |
|---|---|
| close.initiate | 列出單據日期在期間內但未過帳的子帳單據（客戶發票沒有總帳分錄，或分錄已沖銷到淨額為 0，已折讓的不算；供應商發票未過帳；O2C、P2P 單據不帶公司，歸母公司，母公司在範圍內才計入；數量超過一次讀取上限時為未知，視同需核准）；列出截止時未結的 O2C、P2P 案件（向 tracker 查詢，action 模組透過 `NEEDS_CONTEXT` 取得）；讀取案件的 close.period、close.entities，供「期間與公司等於案件範圍」的不變條件核對。有未過帳單據時依政策需核准，否則自動通過，期間改為 closing |
| close_data.certify | 檢查項目取自租戶的結帳檢查清單，逐項判定為「已取得」「缺漏」或「不適用」。不適用只由閘道依固定規則判定，不採用代理的說法：結帳範圍內每家公司的幣別（ERP `entities` 的幣別）都是 TWD 時，匯率不適用；案件不是集團結帳（`close.is_group` 為 false）時，子公司報表包不適用。完整度 = 已取得項目數 ÷ 適用項目數 × 100。資料證明逐項列出狀態，不適用的項目也列出。衍生事實 `checklist` 就是這份逐項狀態（XAIOS-203 新增），由閘道傳給 ERP 寫入；`close.is_group` 由 action 模組從案件事實讀取（`NEEDS_CONTEXT`），事實缺漏時不當作 false |
| journal.park | 範本分錄的明細與金額完全由閘道依計算基礎產生，忽略代理提供的任何金額；手工分錄才採用代理提供的明細，並標示 `is_manual` |
| journal_batch.validate | 規則集取自租戶設定，分為錯誤與警告；報告記錄每張分錄的內容雜湊 |
| journal_batch.post | 逐張比對內容雜湊與驗證報告；整批在單一 ERP 交易中過帳；職責分離比對的是同一案件中 `journal.park`、`adjusting_journal.post` 的行為者，以及批次內各迴轉分錄原分錄的 `adjusting_journal.post` 行為者（可在前期案件；查不到產生者就拒絕，第 3 節） |
| account_reconciliation.certify | 未解釋差額 = 總帳餘額 − 佐證餘額 − 所選調節項目合計；調節項目必須是該科目該公司 `open_items` 中的項目，其金額正負號與「總帳餘額 − 佐證餘額」同向（佐證已有、總帳尚未入帳者為負數）；項目天數 = 期末日 − 項目日期。佐證餘額由閘道依租戶對帳清單的來源讀 ERP 計算：`bank_statement` = 該公司銀行對帳單的期初餘額明細，加上本期截至期末的明細（存入為正、扣款為負）；四個子帳來源同子帳關帳；`goods_received_not_invoiced_report` = 該期間該公司已收貨未到票計算基礎的金額；`contract_liability_schedule` = 合約負債明細表該公司截至期末的合計。來源查詢成功、沒有資料列時，佐證餘額為 0；來源不存在、查詢失敗、權限不足時不得視為 0：`balances_from_erp` 不通過，模擬階段拒絕（D59） |
| adjusting_journal.post | 金額取自計算基礎或已認證的調節項目；`shifts_revenue_or_expense_between_periods` 在分錄碰到損益科目且其基礎文件日期不在本期時為真；應計類型自動帶迴轉日；已收貨未到票（`goods_received_not_invoiced`）借 1215 暫估存貨－未開票收貨（GRNI Inventory Accrual，非統制科目）、貸 2179 暫估應付，金額為該計算基礎合計，不得借記 1210 等統制科目（D59） |
| intercompany.certify | 兩邊餘額各自從該公司的帳讀取，不採用報表包或確認函中的數字作為餘額 |
| financial_statements.generate | 要不要比較、比較哪一期由租戶政策 `close.comparison` 決定（`none`、`prior_period`、`prior_year_same_period`），閘道依政策與案件的 `close.period` 算出應有的比較期間；不變條件 `comparison_matches_policy`：政策為 `none` 時 payload 不得帶 `comparison_period`，其他值時必須帶且等於算出的期間，不一致在模擬階段拒絕（D57）。示範政策為 `none`，因此沒有重大差異。差異說明中的文字要掃描是否含直接輸入的金額；每個說明必須引用至少一個存在的分錄、單據或案件；本結帳案件、本結帳執行，以及本結帳執行產生的文件（報表版本、對帳憑證、資料憑證、調整分錄的計算基礎等）不算證據；至少一個證據必須與該差異的報表行有關：過帳到對應該報表行之科目的分錄，或這種分錄的來源單據（D78） |
| disclosure_package.prepare | 解析敘述中的每個 `{{ref:…}}`；無法解析的參照與直接輸入的金額皆不通過。金額的判定方式：連續數字（含千分位）搭配貨幣或百分比符號，或五位以上的數字；日期、期間、單據編號、條文編號不算。中文數字：先把全形字元轉為半形；連續兩個以上的中文數字字元（零一二三四五六七八九十百千萬億兩等），後面接「元」「圓」「％」「萬」「億」，視為金額。數字一致（`cross_document_consistent`，D61）：引用報表行的數字必須等於該報表版本的值；引用附表或科目餘額的數字必須等於 ERP 當下重算的值，而且範圍內各公司的總帳位置（範圍同簽核）與報表版本產生時記錄的相同；報表版本產生後帳有任何變動就不通過 |
| financial_statements.sign_off | 內容雜湊涵蓋報表版本與揭露資料；不變條件包含：財務報表步驟的獨立驗證通過、案件無未解決例外、無未說明的重大差異、範圍內每家公司 1215 截至該期間的餘額等於該期已收貨未到票計算基礎的金額（`grni_accrual_agrees`；任一邊讀不到即不通過，D76） |
| audit_package.assemble | 證據索引涵蓋步驟 1 至 13 的每一步（含略過的步驟 8、9、10，依規則 R7 判定：要有引用案件事實的決定紀錄；步驟 8 另依 R6 要有 `pass` 的獨立驗證），逐步驟呼叫 `check_step`；未略過的步驟若沒有至少一個狀態為 verified、且屬於該步驟宣告的動作，即使 `check_step` 無缺項也算不完整（`check_step` 會略過 rejected、denied、expired 的請求；tracker 自 XAIOS-252 起拒絕 R2R 步驟在沒有已驗證動作時完成，D63；本檢查仍保留，D58）；`evidence_completeness_pct` = 完整的步驟數 ÷ 13 × 100。衍生事實 `journals_without_trail` = 範圍內各公司本期在 ERP journals 表中已過帳、但證據軌跡不完整的分錄數：範本與手工分錄要同時有狀態為 verified 且證據齊全的編製動作（`journal.park`）與過帳動作（`journal_batch.post`），調整分錄要有 `adjusting_journal.post`；直接寫入總帳 `gl_entries` 的分錄不計入（已知限制）。不變條件 `journals_have_trail`：該數必須為 0，否則模擬階段拒絕，不能由人核准放行，案件停在步驟 14 等人處理（D58）。步驟 14（本動作自己）與步驟 15 不在範圍內。目前結案時沒有任何檢查強制這兩步的證據完整度（tracker 結案只檢查步驟狀態、待決核准與未解決例外）；`every_step_evidence_complete` 是保證情境執行器的檢查，執行器尚未實作。本版由 RA-6 的測試檢查全部 15 步，記為已知限制；結案時強制檢查另開票處理（XAIOS-251，D55 補註）。完整度未達 100% 依政策送會計主管 |
| financial_report.publish | 比對內容雜湊等於簽核紀錄；衍生事實 `late_postings_since_signoff`（簽核後過帳到該期間，或任何更早的期間，基準見 mock-erp.md「簽核時的總帳位置」，D60），不變條件 `nothing_posted_since_signoff`，與 period.lock 同名同義。不通過時模擬階段拒絕，開 `verification_failed` 例外（見 14-r2r-process.md 第 8 節），不產生已發布的報告 |
| period.lock | 之後閘道對該期間的所有寫入動作在模擬階段即回絕。O2C、P2P 的過帳動作以不變條件 `period_open` 判定（XAIOS-337，D82）：`revenue.recognize`（期間＝發票開立月份，須與 payload 相符）、`ap.post`（供應商發票日期的月份）、`goods_receipt.post` 與 `payment.apply`（ERP 模擬時鐘當月）；判斷規則與 ERP 寫入相同（mock-erp.md「鎖帳後拒絕寫入」），公司為母公司，狀態讀不到即不通過。R2R 的寫入動作要求本結帳執行仍為 active、期間結帳中，鎖帳後即不通過。`report.publish` 不擋：只讀總帳、另存營收報告，不新增分錄 |

XAIOS-205 的實作說明：

- `account_reconciliation.certify`：總帳餘額讀 `get_account_balance`，佐證餘額讀只給閘道用的 `get_reconciliation_support`，來源名稱取自租戶對帳清單，代理不能提供或影響任何餘額。讀取錯誤使 `balances_from_erp` 不通過；ERP 暫時無法使用（`ERP_UNAVAILABLE`、`TIMEOUT`）時原樣回報，已核准的請求維持不變，可以重試。`items_exist` 也檢查方向：每個項目的正負號必須與「總帳餘額 − 佐證餘額」相同，該差額為 0 時不得選任何項目，避免正負項目互相抵銷湊出差額。`ledger_posted` = 本結帳執行本期有已過帳的批次，且本期沒有暫存分錄；結帳執行與期間狀態的檢查也在這一條。
- `adjusting_journal.post`：只實作 `goods_received_not_invoiced`。借貸科目只寫在 `gateway/actions/adjusting_journal_post.py` 的 `ADJUSTMENT_ACCOUNTS`。清單外的類型不通過 `type_allowed`；清單內未實作的三種類型不通過 `amount_from_basis`。`rationale_present` 要求理由含基礎文件編號。`reconciliation_certificate_id` 可為空，給了就必須是本結帳執行、同公司的有效憑證。核准單的效果預覽另附 `approval_facts`（基礎文件、金額、`exceeds_materiality`、`shifts_revenue_or_expense_between_periods`），並含過帳分錄與暫存迴轉分錄。
  - XAIOS-275：計算基礎明細可帶 `delivery_note_id`。該送貨單的收貨若在結帳期間或更早已入總帳（以收貨分錄 `gl_entries` 的期間為準），`amount_from_basis` 不通過並列出送貨單；下期才入帳的收貨不擋。送貨單不存在、值格式不對、收貨清單可能不完整（滿 100 筆）、收貨查不到分錄時一律不通過。沒有帶 `delivery_note_id` 的明細不檢查。

「直接輸入的金額」的判定規則會有誤判。規格要求偏向誤擋（寧可把非金額當成金額擋下，由代理改用參照或由人核准），不可漏放。判定規則要有獨立的測試資料集，含中文數字寫法與全形數字。測試資料集放在資料檔，由一個驗收測試逐筆檢查。已知限制（D61）：沒有貨幣符號、沒有千分位、四位以下的純阿拉伯數字（例如「營收 5000」），以及單一中文數字加「元」「圓」（例如「五元」），不視為金額、不擋；會計主管核准揭露資料（必須人工）時會看到全文。帶有幣別文字的數字（例如 `500 US dollars`、`USD: 500`、`500新台幣`、`新台幣總額 500`、`USD amount: 500`、`500 法郎`、`500 CNH`）不在這條限制內，仍須擋下。但掃描器以列舉的幣別寫法辨識，列舉外的寫法（例如 `Rs. 500`、`RM500`、`kr 500`、`500 zł`、`500 BTC`、`500 in Hong Kong dollars`、`USD around 500`、`Amount (USD, approx.) : 500`）可能漏放，列為已知限制，由會計主管核准揭露資料時檢視全文；之後不再逐一追加寫法（D75）。

依產品別的營收附表（`revenue_by_product`）：示範資料沒有產品維度（營收只有 4101 一個科目），附表只列一行，參照 4101 的分錄，並註明「無產品維度」；此項列為揭露的未結事項（open item），不是錯誤。

XAIOS-228 的實作說明（`financial_statements.generate`）：

- 閘道用 `get_trial_balance` 與只給閘道用的 `get_account_mapping` 自行計算四張報表，和 ERP 寫入、預覽用的是同一個函式；`source_is_ledger` 把結果和 `get_statement_calculation`（ERP 依總帳當下計算，不寫入）逐行比對。結帳執行必須屬於本案、只含一家公司、期間等於 `close.period`。
- payload 的 `variance_explanations` 是 `{line, text, evidence}` 的陣列或 null。`line` 是資產負債表或損益表的明細行（例如 `balance_sheet.inventory`）；`evidence` 是分錄、總帳分錄編號或參照、ERP 單據、報表版本、本期分錄的計算基礎、案件的編號，至少一個且全部存在；`text` 以 `{{ref:<報表>.<行>[.comparison|.change]}}` 引用數字（不含版本編號），解析不到或含直接輸入的金額即不通過。
- 衍生事實 `content_hash` 涵蓋各行的值（含比較值）、勾稽、重大差異與說明，不含版本編號與總帳位置；寫入函式在交易內重算並比對，不同即拒絕。
- 重大差異只看資產負債表與損益表的明細行（含「本期淨利（未結帳）」），不看小計、合計、權益變動表與現金流量表。比較需要的門檻讀不到時，`comparison_matches_policy` 不通過。
- 有關的證據（D78、D83，XAIOS-319）：`evidence` 中至少一個編號必須等於某筆總帳分錄的 `entry_no` 或 `reference_id`（來源單據，或 R2R 分錄的編號），而且該編號至少有一行分錄同時符合：屬於報表的公司；記到科目對應表中屬於該報表行的科目（「本期淨利（未結帳）」對應所有收入與費用科目）；落在造成差異的期間。資產負債表的行，期間是比較期間之後、到本期為止；損益表的行是本期或比較期間；沒有比較期間時只算本期。
- 本結帳案件、結帳執行與它產生的文件不是任何分錄的編號或參照，所以不計入；本次結帳過帳的分錄算。這些編號、其他案件與單據可以附帶引用，但不能取代有關的證據。分錄或科目對應讀不到時不通過。拒絕訊息列出該報表行的科目。簽核的 `variances_explained` 用同一個函式。
- 限制：不判斷說明文字是否合理，也不檢查引用的分錄金額；金額為 0 的分錄行，以及過帳後又被補償沖銷的分錄，仍算有關。這由會計主管與獨立驗證把關。

XAIOS-222 的實作說明（`disclosure_package.prepare`）：

- payload：`statements_version_id`、`schedule_ids`（附表名稱，不可重複）、`narrative_sections`（每段 `{title, text}`），不接受其他欄位。參照寫成 `{{ref:<版本編號>:<鍵>}}`，閘道只用自己讀到的報表參照與附表參照解析；不屬於 payload 版本、或屬於未列入 `schedule_ids` 的附表，都算解析不到。
- 參照前後（忽略空白、不可見字元與 Markdown 強調符號）緊接數字（半形、全形、中文數字）、另一個參照、數字分隔符號加數字（分隔符號後可有空白）、HTML 註解或標籤，或後面緊接量級詞（千、萬、億、兆、百、仟、佰、十、倍、%、k、m、million 等，含括號或引號內）時，算在 `no_typed_figures`。把數值變成負數的寫法也算：緊貼參照的負號（前面是英文字母時除外；「- 」清單符號不算）、「負」，或括號內只有參照（會計負數寫法）。掃描器本身未改，偏向誤擋。
- 每個參照只檢查前後各 64 個字元，所需時間與文字長度成正比；這個範圍內幾乎只有空白或不可見字元、而文字還沒結束時，視為不通過。
- 不變條件的說明只指出段落序號與欄位，不回傳敘述原文。
- 已知限制：參照周圍的其他改寫方式若改變了它的意思，只能由會計主管核准時看全文把關。
- `schedules_from_erp` 另用閘道自己的讀取核對：帳齡合計對 `get_account_balance` 的 1191、2171；固定資產成本期末對 `get_subledger_summary` 的固定資產登記簿合計。
- `cross_document_consistent`：版本 active、屬於本案 active 的結帳執行、期間相同、是該期間最新的 active 版本，且目前總帳位置與版本記錄的相同。
- 衍生事實 `content_hash` 使核准到執行之間內容改變時轉 EXPIRED。案件事實 `disclosure.open_items` 是套件 `open_items` 的筆數。

XAIOS-207 的實作說明（`financial_statements.sign_off`）：

- payload：`statements_version_id`、`disclosure_package_id`，不接受其他欄位。簽核者與角色在執行時取自閘道自己的核准紀錄（與付款授權同一做法）。
- `versions_current`：兩者是本案、本次結帳最新的 active；由閘道自己的讀取重算報表與附表，內容相同；範圍內總帳位置與報表版本產生時記錄的相同（所以不改任何數字的分錄也算，D60）。版本的 `comparison_period` 另以現行租戶政策重查，沿用 `financial_statements.generate` 的 `comparison_matches_policy` 判斷（XAIOS-323）；政策改變後步驟 11 已完成、無法重新產生（D57），由人處理。
- `independent_review_passed`：證據鏈可驗證；步驟 `financial_statements` 最新的 `independent_review` 是名冊中 verifier 寫的 `pass`，而且在鏈上排在產生該報表版本的 `execution` 紀錄之後。以鏈的順序比較，不比時間（ERP 模擬時間與證據時間不可比）。該紀錄的 `reviewed` 還必須列出本報表版本（`document_type` 為 `statements_version`），`document_id` 與 `content_hash` 都和 ERP 目前的版本相同；沒有列出即不通過（XAIOS-323）。`reviewed` 由驗證者填寫，閘道只比對內容，不證明驗證者確實讀過。
- `no_open_exceptions`：tracker 中本案沒有 `open` 的例外。`variances_explained`：由重算的內容判定，差異說明以 `financial_statements.generate` 的同一套規則再查一次。
- 衍生事實 `content_hash` 是 `signed_content_hash`；讀不到時為空值且 `versions_current` 不通過。
- `grni_accrual_agrees`（D76，XAIOS-274）：結帳執行範圍內每家公司，1215（`adjusting_journal.post` 暫估所用的科目）截至該期間的餘額等於該期 `goods_received_not_invoiced` 計算基礎的金額，金額都取到分。餘額、基礎或公司範圍讀不到即不通過；沒有這類收貨的期間也要有金額為 0 的基礎。不通過時由人處理：代理不能改基礎，步驟 8 已完成或已略過後也不能再補暫估。

XAIOS-253 的實作說明（`audit_package.assemble`）：

- payload 只有 `close_run_id`。每次推導與檢查前，閘道先以本次執行的 `run_id`（取自閘道的執行環境，不採代理給的值）呼叫 `spool.ingest(run_id, final=False)`；併入的去重在證據鏈的檔案鎖內完成，沒有另設案件鎖。匯入、讀鏈、讀閘道紀錄或 ERP 失敗時，呼叫以錯誤結束，不產生模擬或寫入。
- 要判定的步驟是流程定義中排在本動作所屬步驟之前的步驟，不寫死。`evidence_completeness_pct` 向下取兩位小數（規格未寫取位方式；向下取較嚴，只有全部完整才是 100）。不完整的步驟與原因寫在不變條件 `index_by_gateway` 的 `detail`（通過時也寫），核准單因此看得到。
- `journals_without_trail`：閘道依自己的動作紀錄的 `erp_refs` 比對單據編號，每個動作都要是 `verified`、五種 R3 紀錄齊全、所在證據鏈驗證通過。範本與手工分錄要 `journal.park` 加上過帳批次的 `journal_batch.post`；調整分錄要 `adjusting_journal.post`；迴轉分錄（`reverses_journal_id` 有值）要原分錄的 `adjusting_journal.post`（可在前期案件）加上過帳批次的 `journal_batch.post`。分錄列上的 `batch_id`、`reverses_journal_id` 本身不是證據：
  - 批次內含：過帳動作 payload 的 `validation_report_id` 必須是證據齊全且 `verified` 的 `journal_batch.validate` 產出的驗證報告，報告屬於過帳動作的 `close_run_id`，該結帳執行的期間等於分錄期間，且報告以分錄現在的內容雜湊列出該分錄。
  - 調整分錄：公司、類型、金額、結帳執行與計算基礎要等於動作紀錄的 `payload` 與 `derived`，分錄期間的下月首日要等於動作記錄的迴轉日（XAIOS-256），借貸明細要是該類型科目與該金額。
  - 迴轉分錄另須是原分錄（由 ERP 讀回，且通過上一點）的鏡像：同公司、同金額、借貸逐行對調、期間為原分錄的下一個月。
  任一項讀不到或不知道，就視為沒有軌跡。暫存的迴轉分錄由下期結帳的批次過帳（XAIOS-256）。
- `signed_off`（XAIOS-323）：ERP 的簽核列本身不是證據。除本案、本次結帳有 active 的 `statements_signoff` 外，還要有本案 `verified` 的 `financial_statements.sign_off` 動作，其 `erp_refs` 就是該簽核列、五種 R3 紀錄齊全、所在證據鏈驗證通過（與分錄軌跡同一套核對）。
- 規則以外多一個衍生事實 `index_hash`：核准到執行之間步驟 1 至 13 的證據、分錄、試算表、對帳或簽核有改變，動作轉 EXPIRED。索引不含步驟 14 的紀錄與沒有 `step_id` 的 `tool_call`。
- 動作模組可提供 `erp_facts`，只在預覽與執行時交給 ERP，不存入動作紀錄、不回給代理。
- 上表第 `audit_package.assemble` 列中「目前結案時沒有任何檢查強制」一句已被 D64 取代：tracker 結案時對每個步驟（含 14、15）執行 `check_step`。

XAIOS-223 的實作說明（`financial_report.publish`、`period.lock`）：

- payload：發布只有 `signoff_id`、`audit_package_id`、`audience`；鎖帳只有 `close_run_id`。授權者與角色在執行時取自閘道自己的核准紀錄（做法同簽核）。
- `signed_version`：簽核 active、屬於本案、其結帳執行 active；由儲存內容重算的 `signed_content_hash` 等於簽核雜湊。`audit_package_complete`：證據包 active、屬於本案與同一簽核、索引雜湊重算相符、完整度等於 100。`not_already_published`：同期間、範圍內任一公司沒有已發布的報告；讀不到簽核時不通過。
- `late_postings_since_signoff`（兩個動作共用 `actions/_r2r.py` 的一份）：逐公司比較該期間與所有更早期間的總帳位置，相同為 0，任一不同至少為 1；簽核不存在、已撤銷、屬於別的案件、公司範圍不一致或位置缺漏時為空值，不變條件不通過。
- `period.lock` 的 `entities_locked` 是將被鎖定的公司清單；`report_published` 要求本結帳執行的 active 簽核有已發布的報告。
- 例外類型宣告：流程定義的步驟可加 `invariant_exceptions`（`action`、`invariant`、`exception_type`，選用 `derived_fact`）。設定檢查要求動作屬於該步驟、不變條件在動作目錄中、例外類型已宣告，`derived_fact` 須是該動作 `derived` 清單中的名稱。`simulate_action` 的請求為 `rejected` 且宣告的不變條件沒通過時，回應帶 `exception_type`，其他情況沒有這個欄位；宣告有 `derived_fact` 時，還要該衍生事實是大於 0 的數字才帶（空值或 0 不帶，XAIOS-330）。閘道不開例外單。目前只宣告發布的 `nothing_posted_since_signoff` → `verification_failed`（`derived_fact: late_postings_since_signoff`）：簽核編號填錯或簽核已撤銷時照樣拒絕、該不變條件照樣不通過，但不帶類型，依 step-protocol 既有規則處理（先更正自己的編號，不是編號問題就開 `invariant_rejected`）。

XAIOS-248 的實作說明：

- `contract.finalize`：payload 為 `quote_id`、`customer_id`、`terms`（`payment_terms`，每行 `product_id`、`qty`、`unit_price`，不接受其他欄位）。`quote_accepted` 查報價存在、屬於該客戶且狀態 accepted；`terms_match_quote` 逐行比對品項、數量、單價與付款條件（不比行序）。衍生事實 `deviates_from_quote` 由閘道計算，報價讀不到時為空值。ERP 寫入不採用 payload 的條款。
- `production_order.create`：payload 為 `order_id`、`lines`（`product_id`、`qty`）、`due_date`。缺料 = 訂購量 − 已為該訂單保留量 − 該訂單已出貨量（狀態 released 或 delivered 的出貨單明細），最小為 0（D51、D68）。`quantity_equals_shortage` 要求明細逐品項等於缺料，所有缺料品項都要列入；`no_duplicate_production` 要求同一訂單同一品項沒有 released 工單。衍生事實 `shortage_qty` 是整張訂單的缺料合計，`estimated_cost_twd` 是明細數量 × `std_cost_twd`；讀不到時為空值。

## 7. 儲存

SQLite `var/<tenant>/gateway/actions.sqlite`，一張表存動作請求（結構見 `config/schemas/action-request.schema.yaml`），另一張表存狀態變更歷史。每次狀態變更在同一個交易中寫入兩張表，之後寫證據。

狀態轉移只有下表，表外一律拒絕（D34）：

| 從 | 可到 |
|---|---|
| （新建） | `simulated`、`rejected` |
| `simulated` | `approved`、`pending_approval`、`expired` |
| `pending_approval` | `approved`、`denied`、`expired` |
| `approved` | `executing`、`expired` |
| `executing` | `executed`、`failed` |
| `executed` | `verified`、`failed` |
| `failed` | `compensated` |

- `rejected`、`denied`、`verified`、`compensated`、`expired` 是終態。
- `submitted` 保留在結構的列舉值中，但狀態機不允許任何進出。
- 取消等待核准的動作（`cancel_action`）轉為 `expired`。
- 轉移時呼叫方要指明它所依據的原狀態；紀錄已被別人改變時拒絕。
- 建立時綁定的欄位（含 `payload`、`payload_hash`、`actor`、`derived`）不能由轉移改變；轉移只能設定 `gate`、`approval`、`execution`、`verification`。
- 哪個轉移可以設定哪個欄位（儲存層強制，違反即拒絕）：
  - `gate` 只能在自 `simulated` 轉為 `approved` 或 `pending_approval` 的轉移上設定（建立時也可設定）。
  - `approval` 只能在轉為 `pending_approval`、`approved`、`denied` 的轉移上設定。
  - `execution` 只能在轉為 `executing`、`executed`、`failed`、`compensated` 的轉移上設定。
  - `verification` 只能在轉為 `verified`、`failed` 的轉移上設定。
- 已設定的值不可再改：
  - `gate` 只能設定一次；已有值時，重帶相同的值視為無變更，不同的值拒絕。
  - `approval`、`verification` 已寫入的欄位（值非空者）不可改，可以新增欄位。
  - `execution` 同上，唯一例外是 `attempts` 只能增加、不能減少。
  - 各物件都不接受結構以外的欄位（`config/schemas/action-request.schema.yaml` 的 `approval` 等物件設 `additionalProperties: false`）。
- 核准紀錄必須能稽核「誰、何時、核准了哪張單」：
  - 進入 `pending_approval`：`approval.item_id`（核准單編號）必填，`decision`、`decided_by`、`decided_at` 必須為空。
  - 進入 `approved`：`decided_by` 必須是非空字串，`decided_at` 必須是含時區的時間。自 `simulated` 進入者，`decision` 只能是 `auto_by_policy`、`item_id` 為空，且 `gate.approval_required` 為 `false`；自 `pending_approval` 進入者，`decision` 只能是 `approved`，且 `item_id` 與進入 `pending_approval` 時相同。
  - 進入 `denied`：`decision` 必須是 `rejected`，`decided_by`、`decided_at` 必須有值。
- 執行與驗證紀錄必須和狀態一致（XAIOS-114）：進入 `executing` 時 `execution.idempotency_key` 必填；`execution.idempotency_key` 一旦有值就必須等於 `action_id`；進入 `verified` 時 `verification.passed` 必須為 `true`；自 `executed` 轉為 `failed` 時必須為 `false`；自 `executing` 轉為 `failed` 時不得帶 `verification`。驗證完成時 `verification.at` 必填（含時區的時間）。
- 儲存層不寫證據：由執行各個轉移的操作（模擬、送出、執行、取消）在轉移後寫入，並負責涵蓋「每次狀態變更都有證據」。

## 8. 驗收

- `gateway.tools.yaml` 的 `state_rules` 每一條都有測試。
- 以下各項各有一個整合測試證明被拒：未模擬就送出；未核准就執行；內容在核准後被改；自己核准自己；不具角色的人核准；冒用他人 `actor`；名冊外的動作；非自己持有的步驟；L1 動作送出；暫停期間送出。
- 同一 `action_id` 併發執行兩次，ERP 只有一筆寫入。
- 執行中斷後重試，結果與一次完成相同。
- 驗證失敗會觸發補償（動作有宣告補償時），並使該動作降為 L2：`autonomy_state.json` 寫入、寫一筆 `exception` 證據、tracker 開一個例外工作項；降級後被人恢復的動作，不因降級之前的失敗再次降級。
- 停在 `executed` 的請求，重新執行時只重跑讀回，ERP 不再有第二次寫入。
- 所選流程的每個動作（O2C 13 個，P2P 17 個，R2R 16 個）各有：正常路徑測試、每條不變條件的違反測試。
- `autonomy_cap`：等級超過上限時拒絕啟動。`separation_of_duties`：同一代理在同一案件執行兩邊動作時被拒（以直接呼叫服務的測試證明，不依賴名冊檢查）。
