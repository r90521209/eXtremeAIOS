# 規格：模擬 ERP

模擬 ERP 有兩個身分：一是 ERP 轉接器的一個實作，二是示範用的「外部世界」。設定：`config/tenants/<id>/adapters/erp.mock.yaml`。種子資料：`master-data/seed.yaml`。

## 1. 資料表

SQLite `var/<tenant>/erp.sqlite`。

| 表 | 主要欄位 |
|---|---|
| `customers` | id、名稱、統編、聯絡人、登記地址、付款條件、信用額度、應收未收金額（`ar_open_twd`）、應收逾期金額（`ar_overdue_twd`）、狀態 |
| `products` | id、名稱、單位、標準成本、前置天數 |
| `price_breaks` | 產品、最小數量、單價、幣別（`currency`） |
| `inventory` | 產品、在庫量、保留量（`reserved`） |
| `reservations` | 產品、訂單、數量 |
| `quotations` | id、客戶、明細、付款條件、有效期限、狀態（issued、accepted、rejected、cancelled） |
| `contracts` | id、報價、狀態（sent_for_signature、signed、cancelled）、簽署時間 |
| `sales_orders` | id、客戶、來源單據、明細、付款條件、要求交期（`requested_date`，可為空）、信用狀態（credit_hold、released）、狀態（open、cancelled） |
| `production_orders` | id、訂單、明細、到期日、狀態（released、completed、cancelled） |
| `shipments` | id、訂單、明細、收貨地址、狀態（released、delivered）、時間 |
| `invoices` | id、發票號碼、訂單、出貨單、未稅金額、稅額、到期日、狀態（issued、credited 已折讓） |
| `ar_items` | 發票、原始金額、未收金額 |
| `bank_receipts` | id、付款人、金額、參考號、未沖銷金額、入帳時間 |
| `payment_applications` | 收款、發票、金額 |
| `reconciliations` | 訂單、狀態（closed、reopened；每張訂單最多一筆 closed）、差額 |
| `gl_entries` | 分錄編號、期間、科目、借、貸、參考單據 |
| `revenue_reports` | id、期間、總額、狀態（published、withdrawn；每期最多一筆 published） |
| `outbox` | id、客戶或供應商（恰好一個）、收件人、範本、內容、相關單據、狀態、附件（系統產生的詢價單，僅供應商訊息） |
| `events` | 遞增序號、類型、案件、相關單據、內容、發生時間、是否已處理、`source`（來源類型、輸入者、輸入時間、交易編號、證據參照；見第 4 節） |
| `idempotency` | 冪等鍵、操作、結果 |
| `clock` | 目前的模擬時間 |

所有單據表都有 `case_id` 欄位，由閘道在寫入時帶入，方便依案件查詢。O2C、P2P、R2R 的寫入一律在同一交易內核對所引用的單據屬於呼叫端所指的案件（單據的 `case_id` 等於寫入的 `case_id`），不屬於時以 `reference` 拒絕且不寫入任何資料。例外：銀行入帳（`bank_receipts`）不屬於任何案件，只核對其所付的發票（D68）。

銷售訂單建立時信用狀態為 `credit_hold`、狀態為 `open`，取消後狀態為 `cancelled`。`requested_date` 與信用狀態、狀態一併由讀取工具回傳（D38）。

ERP 沒有遷移機制：後續切片新增資料表時，以 `demo reset` 重建作為遷移。

### P2P 的資料表

先做 P2P 時實作本組；先做 O2C 時可延後。兩組共用 `gl_entries`、`outbox`、`events`、`idempotency`、`clock`。

| 表 | 主要欄位 |
|---|---|
| `requesters` | id、名稱、可用成本中心、權限金額、狀態 |
| `cost_centers` | id、期間、預算、已保留、已支出 |
| `budget_commitments` | id、成本中心、請購單、金額、狀態 |
| `materials` | id、名稱、單位、標準成本、最近採購價 |
| `suppliers` | id、名稱、統編、聯絡人、付款條件、銀行帳號、帳號變更日、合格品項、狀態、採購凍結、付款凍結 |
| `purchase_history` | 品項、供應商、單價、數量、是否準時、品檢結果 |
| `company_sites` | id、名稱、地址 |
| `purchase_requisitions` | id、請購人、成本中心、明細、需求日、估計金額、狀態 |
| `sourcing_events` | id、請購單、候選供應商、單一來源理由 |
| `rfqs` | id、詢價事件、明細（自請購單複製）、截止日、狀態（sent、awarded、cancelled）、得標報價 |
| `supplier_quotes` | id、詢價單、供應商、明細單價、交期、付款條件、有效期限、收到時間、備註（不可信文字） |
| `purchase_orders` | id、請購單、詢價單、報價、供應商、明細、金額、付款條件、交貨地址（登記廠址的地址）、交貨日（得標報價的交期）、狀態（issued、confirmed、cancelled）、未交數量 |
| `purchase_contracts` | id、採購單、狀態、簽署時間 |
| `delivery_notes` | id、採購單、供應商、明細數量、到貨時間 |
| `goods_receipts` | id、採購單、送貨單、數量、狀態 |
| `stock_p2p` | 品項、待驗、可用、凍結 |
| `inspection_reports` | id、收貨單、結果（pass、fail、partial）、合格量、不合格量、建議 |
| `inbound_invoices` | id、供應商、發票號碼、採購單參考、明細、未稅、稅額、含稅、發票日、銀行帳號、統編、備註（不可信文字）、是否已登錄 |
| `supplier_invoices` | id、來源文件、採購單、金額、付款凍結（match_pending、無）、比對結果、狀態 |
| `ap_items` | id、發票、原始金額、未付金額、到期日 |
| `payment_proposals` | id、應付項目、金額、收款帳號、付款日、狀態（proposed、authorized、executed、cancelled）、授權者 |
| `bank_payments` | id、提案、金額、收款帳號、狀態（sent、confirmed、failed） |
| `bank_statement_lines` | id、類型（`opening_balance`、`transaction`，預設 `transaction`；期初餘額明細不是收付款）、方向、金額、對方帳號、參考、日期 |
| `payment_reconciliations` | 採購單、狀態、差額 |

`suppliers` 表沒有任何寫入函式。供應商主檔只能由種子資料與情境設定改變，用來模擬「主檔在本系統之外由人維護」。

### R2R 的資料表

先做 R2R 時實作本組。R2R 另外需要 O2C 與 P2P 資料表中與總帳、子帳有關的部分（`gl_entries`、`ar_items`、`ap_items`、庫存、銀行明細），因為它結的就是那些帳。

| 表 | 主要欄位 |
|---|---|
| `entities` | id、名稱、母子關係、持股比例、幣別 |
| `intercompany_pairs` | 兩家公司、應收科目、應付科目 |
| `periods` | 期間、公司、狀態（open、closing、locked）、結帳執行、鎖定時間 |
| `gl_accounts` | id、名稱、類別、是否統制科目、是否啟用 |
| `account_mapping` | 科目 → 報表行。**沒有寫入函式** |
| `close_runs` | id、期間、公司範圍、狀態、開始時間 |
| `data_certificates` | 結帳執行、各檢查項目的狀態、完整度 |
| `journal_templates` | id、計算基礎類型、借貸科目、適用公司 |
| `calculation_bases` | id、類型、期間、公司、金額、明細 |
| `journals` | id、公司、期間、範本或手工、明細、狀態（parked、posted、reversed）、基礎文件、佐證文件、編製者、過帳批次、自動迴轉日 |
| `validation_reports` | 結帳執行、涵蓋的分錄與各自的內容雜湊、錯誤、警告 |
| `subledger_status` | 子帳、公司、期間、狀態、合計、統制科目餘額 |
| `open_items` | 科目、公司、項目、金額（正負號同「總帳餘額 − 佐證餘額」）、日期、來源文件。**沒有寫入函式**，由種子資料載入 |
| `contract_liability_schedule` | 公司、期間、合約、金額 |
| `reconciliation_certificates` | 結帳執行、公司、科目、總帳餘額、佐證餘額、調節項目、未解釋差額 |
| `intercompany_confirmations` | 期間、兩家公司、對方確認的餘額、備註（不可信文字） |
| `intercompany_certificates` | 結帳執行、兩家公司、兩邊餘額、差額 |
| `subsidiary_packages` | 期間、公司、提交時間、備註（不可信文字） |
| `consolidation_runs` | id、結帳執行、沖銷分錄、合併試算表 |
| `statements_versions` | id、結帳執行、各報表行的值與參照代號、勾稽結果、差異說明、內容雜湊、產生時的總帳位置（範圍同 `statements_signoffs`） |
| `disclosure_packages` | id、報表版本、附表、敘述段落（含參照）、內容雜湊 |
| `statements_signoffs` | 報表版本、揭露資料、內容雜湊、簽核者、簽核時的總帳位置（範圍內每家公司各兩筆：該期間一筆；所有更早的期間合為一筆（不論是否已鎖定）；各記分錄筆數與最大序號） |
| `audit_packages` | 結帳執行、索引、完整度（步驟 1 至 13） |
| `financial_reports` | 期間、範圍、內容雜湊、對象、狀態、授權者 |

`account_mapping`、`entities` 的持股資料、`periods` 的重開，都沒有寫入函式。

`account_mapping` 的資料放在租戶的 `seed.yaml`，由示範重置載入。報表行與科目如下：現金 1101；應收 1191、1180；存貨 1210、1215；其他流動資產 1268、1410；固定資產淨額 1600、1609；應付 2171、2179、2180；稅款與應計 2201、2204、2130；股本 3100；保留盈餘 3350；營收 4101；成本 5101；營業費用 6100、6200、6300。勾稽需要權益變動表與現金流量表，所以四張報表都產生。

**XAIOS-203（R-A 第一刀）實作的部分**：`entities`、`intercompany_pairs`、`gl_accounts`（欄位：id、名稱、類別 asset／liability／equity／revenue／expense、`control_for`＝所控制的子帳 receivables／payables／inventory／fixed_assets 或空、是否啟用）、`periods`（期間 × 公司，主鍵為兩者；`close_run_id`、`locked_at`）、`close_runs`（id、案件、期間、公司範圍、狀態 active／cancelled／completed、開始時間）、`data_certificates`（結帳執行、逐項狀態、完整度、缺漏項目、時間）、`journal_templates`、`calculation_bases`（每個基礎類型、期間、公司唯一）、`fixed_assets`（固定資產登記簿）。其餘表由需要它們的後續票建立。`gl_entries` 與 `bank_statement_lines` 新增 `entity_id`（預設 `E-TW01`，母公司）：O2C、P2P 的既有寫入不指定公司，行為不變，其分錄屬於母公司。

**XAIOS-204（RA-2）實作的部分**：

- `journals`（id、案件、結帳執行、公司、期間、範本、明細、金額、狀態 parked／posted／reversed、基礎文件、佐證文件、過帳批次）。同一範本、公司、期間只能有一張 parked 或 posted（資料庫唯一索引）。**沒有「編製者」欄位**：編製者的身分由閘道的動作紀錄佐證；自動迴轉日待調整分錄的票再加。
- `validation_reports`（結帳執行、涵蓋的分錄與各自的內容雜湊、錯誤、警告、狀態 active／discarded）。內容雜湊涵蓋分錄記帳的內容，不含狀態與過帳批次。
- `subledger_status`（子帳、公司、期間、狀態 open／closed、合計、統制科目與餘額）；子帳 × 公司 × 期間唯一。

**XAIOS-205（RA-3 科目對帳與暫估）實作的部分**：

- `open_items`（id、科目、公司、金額、日期、來源文件）、`contract_liability_schedule`（公司、期間、合約、金額）。兩張都是期間資料（`seed-period` 載入），沒有寫入函式。
- 計算基礎 `calculation_bases` 的明細可帶 `delivery_note_id`（XAIOS-275），用來把已收貨未到票的明細連到 P2P 送貨單；閘道在 `adjusting_journal.post` 據此拒絕已入帳的收貨（見 `gateway.md`）。示範種子資料沒有這個欄位。
- `reconciliation_certificates`（結帳執行、公司、科目、總帳餘額、佐證餘額、調節項目、項目合計、未解釋差額、最舊項目天數、狀態 active／revoked）。
- `bank_statement_lines` 的類型欄位名稱是 `line_type`，`get_bank_statement_lines` 回傳它。期初餘額明細不算收付款：付款對帳只取 `transaction`，結帳檢查清單的「銀行對帳單至期末」也只看 `transaction`。
- `journals` 新增 `adjustment_type`、`auto_reversal_date`、`reverses_journal_id`（迴轉分錄指向原分錄）。同一調整類型、基礎文件、公司、期間只能有一張 parked 或 posted（資料庫唯一索引），reversed 的不計。內容雜湊只在這三欄有值時涵蓋它們，既有分錄的雜湊不變。
- 迴轉分錄的期間是下期，但 `close_run_id` 是建立它的結帳執行；批次（`journal_batch.validate`、`journal_batch.post`）取本結帳執行在本期的暫存分錄，加上本期、公司在範圍內的所有暫存迴轉分錄，不論由哪個結帳執行建立（XAIOS-256）；其他結帳執行遺留的範本分錄不納入。迴轉分錄沒有範本，所以該批次的驗證與過帳都要會計主管核准（政策未改）。批次過帳的補償把迴轉分錄改回 parked（它無法由 `journal.park` 重建），之後重新過帳時總帳分錄編號加序號（`-2` 起），不與先前重複；補償的沖銷分錄編號是 `REV-` 加上它沖銷的那次過帳的編號。閘道讀回時逐筆比對期間、科目、借貸金額與編號：除了最後一次過帳，只接受先前的過帳與編號對應的沖銷分錄，其他多餘分錄一律不通過。

**XAIOS-228（RA-4a-2 財務報表）實作的部分**：

- `account_mapping`（科目、報表行、現金流量分類 cash／operating／investing／financing），資料在 `seed.yaml`，沒有寫入函式。科目的報表行必須和科目類別相符，報表行未知或類別不符的科目視同沒有對應。
- `statements_versions`（案件、結帳執行、期間、公司、比較期間、各行的值、參照代號、勾稽、重大差異、差異說明、內容雜湊、狀態 active／discarded）與子表 `statements_gl_positions`（版本、公司、期間或更早、分錄筆數、最大 rowid；沒有分錄時為 0）。
- 資產負債表取累計到當期的餘額；沒有結帳分錄，收入與費用的累計淨額列在權益的 `unclosed_net_income`。現金流量表採間接法（本規格沒有指定方法）：本期淨利加各非現金資產、負債、權益科目的本期變動；1609 列營業活動（折舊加回）、1600 列投資、3100 與 3350 列籌資。
- 勾稽：`balance_sheet`（資產合計對負債加權益合計）、`net_income`（損益表淨利對資產與負債類科目淨額的本期變動扣除權益類科目變動）、`cash_flow`（非現金各行合計對現金科目期末減期初）。
- 參照代號是 `<版本編號>:<鍵>`，鍵為 `<報表>.<行>`（比較值與差異加 `.comparison`、`.change`）或 `tie_outs.<名稱>.left`／`right`；可用 `get_financial_statements` 解析。
- 一份計算（`calculate_statements`）、一份內容雜湊（`statements_content_hash`）、一份總帳位置（`gl_position`，可在寫入交易內呼叫），都在 `read_tools.py`。寫入與補償：`generate_financial_statements`、`discard_statements_version`。

**XAIOS-222（RA-4b 揭露資料）實作的部分**：

- `disclosure_packages`（案件、結帳執行、報表版本、期間、公司、附表、敘述段落、解析到的參照與值、未結事項、內容雜湊、狀態 active／discarded、時間）。寫入與補償：`create_disclosure_package`、`discard_disclosure_package`（重複作廢不改任何東西）。寫入函式在交易內自己算附表；報表版本不是最新的 active、總帳位置與版本記錄的不同、或內容雜湊與閘道算的不同時拒絕。
- 讀取 `get_disclosure_schedule(schedule, statements_version_id)`：公司與期間取自報表版本，回傳附表當下的各行（`line`、`value`）與參照。參照代號是 `<版本編號>:schedules.<附表>.<行>`。`get_gl_position` 只給閘道用。
- 一份附表計算（`disclosure_schedule`）、一份內容組成（`calculate_disclosure`，可在寫入交易內呼叫）、一份內容雜湊（`disclosure_content_hash`），都在 `read_tools.py`。雜湊涵蓋報表版本編號與其內容雜湊、附表、敘述、引用到的值與未結事項，不含套件編號與時間。
- 附表的行：帳齡兩張為 `not_due`、`overdue_1_30`、`overdue_31_60`、`overdue_61_90`、`overdue_over_90`、`total`（天數 = 期末日 − 到期日；只計發票日在期末以前、仍有未收未付金額的項目）。`fixed_asset_movement` 為 `cost_`／`accumulated_depreciation_` 加 `beginning`、`movement`、`ending`，以及 `net_ending`。`related_party_balances_and_transactions` 的科目取自 `intercompany_pairs`，行為 `receivable_`／`payable_` 加 `ending`、`period_debit`、`period_credit`。`revenue_by_product` 只有 `total`（4101 本期貸減借），`entries` 列出分錄編號。
- `get_document` 的 `disclosure_package` 把敘述的標題與內文包成不可信文字。

**XAIOS-207（RA-5 簽核）實作的部分**：

- `statements_signoffs`（案件、結帳執行、報表版本、揭露資料、期間、公司、內容雜湊、簽核者、角色、時間、狀態 active／revoked；每個結帳執行最多一筆 active，資料庫唯一索引）與子表 `statements_signoff_gl_positions`（簽核、公司、期間或更早、分錄筆數、最大 rowid）。寫入與補償：`record_statements_signoff`（動作目錄的名稱；下面寫入操作表寫作 `sign_off_statements`）、`revoke_statements_signoff`（紀錄保留，重複撤銷不改任何東西）。
- 寫入函式在同一個交易中重查：兩者是最新的 active（揭露資料取該報表版本最新的 active 套件）、由帳重算的報表與附表與儲存內容相同、總帳位置與報表版本產生時相同、簽核內容雜湊與閘道算的相同，然後記錄簽核與總帳位置。簽核者由閘道取自自己的核准紀錄；不是 `human:` 開頭就拒絕（預覽不記簽核者）。
- 內容雜湊只有一份（`read_tools.signed_content_hash`，可在寫入交易內呼叫）：由儲存的內容重算報表雜湊與揭露雜湊（任一與記錄的雜湊不符即失敗），再把兩者雜湊在一起；揭露內容含報表版本編號，所以換版本雜湊就不同；不含揭露套件與簽核的編號、總帳位置與時間。閘道用 `get_signed_content_hash`、`get_latest_disclosure_package`（都只給閘道用）。
- `get_document` 的 `statements_signoff` 附 `gl_position`。
- 已有發布的報告引用該簽核就拒絕撤銷（XAIOS-223 實作，見下）。

**XAIOS-253（RA-5a-2 稽核證據包）實作的部分**：

- `audit_packages`（案件、結帳執行、期間、公司、簽核編號、`evidence_index`（JSON）、`index_hash`、狀態 active／discarded、組包時間；每個結帳執行最多一筆 active，資料庫唯一索引）。
- `create_audit_package`：索引由閘道組成，只在預覽與執行時交給寫入函式，不在 payload。同一交易核對：索引的 SHA-256 等於 `index_hash`；索引屬於本案與本結帳執行；索引的簽核是本案本結帳執行的 active 簽核；索引的分錄（含內容雜湊）恰等於帳上該期間、範圍內公司狀態 posted 的分錄；沒有另一筆 active 證據包。回傳的異動列只有摘要（完整度、不完整的步驟、分錄、對帳、核准的筆數），不含索引，因為預覽會給代理與核准人看。
- 補償 `discard_audit_package`：紀錄保留，狀態改 discarded，重複呼叫不改任何東西。有已發布報告引用的證據包拒絕作廢，不改任何資料（XAIOS-330）。`revoke_statements_signoff` 在同一交易把引用該簽核的 active 證據包改為 discarded（規格未寫，依 XAIOS-221 Q6）。
- `get_document` 的 `audit_package` 回傳狀態、索引與索引雜湊。閘道另用只給自己用的 `get_posted_journals`（期間、公司清單；不分案件、不限筆數）。

**XAIOS-223（RA-5b 發布與鎖帳）實作的部分**：

- `financial_reports`（案件、結帳執行、期間、公司範圍、簽核、報表版本、揭露資料、證據包、內容雜湊、對象、狀態 published、授權者與角色、發布時間），子表 `financial_report_entities` 以（期間、公司）為主鍵，由資料庫保證同一期間的同一家公司最多出現在一份已發布的報告。發布只寫這兩張表，不寄信、不呼叫外部系統。
- `publish_financial_report`：同一交易重查簽核是本案本結帳執行的 active 簽核、由儲存內容重算的雜湊等於簽核雜湊、總帳位置（該期間與所有更早期間）與簽核時相同、證據包 active 且引用同一簽核、索引雜湊相符、索引中的 `evidence_completeness_pct` 是 100（缺少或不是數字就拒絕）；對象必須在租戶的 `report_audiences` 中，清單由 ERP 介面自租戶設定讀入、不來自 payload，讀不到就拒絕（XAIOS-330）；授權者由閘道取自自己的核准紀錄，不是 `human:` 開頭就拒絕（預覽不記）。
- `lock_period`：同一交易重查本結帳執行的 active 簽核有已發布的報告、總帳位置未變、各公司期間仍由本執行結帳中；通過後各公司期間改為 `locked`（保留 `close_run_id`、記 `locked_at`），結帳執行改為 `completed`。
- `revoke_statements_signoff`：有引用該簽核的已發布報告就拒絕；簽核與證據包都維持 active。
- 兩個寫入都沒有補償。`get_document`、`search_documents` 支援 `financial_report`。

**鎖帳後拒絕寫入（XAIOS-337，D82）**：ERP 是最後一道。每個寫總帳的寫入在同一個交易中、第一筆變更之前查期間狀態（共用的一份在 `adapters/erp/mock/period_rule.py`，閘道的不變條件 `period_open` 讀同一份）：

- `locked`：以 `IntegrityRejected("state", …)` 拒絕，訊息寫明期間與公司。
- `open`、`closing`：允許（結帳中的過帳由簽核時的總帳位置比對處理，情境 R15）。
- 期間表沒有該期間：允許；但同一家公司有更晚的期間已鎖定時視為已鎖定，拒絕，訊息寫明是哪一個期間。
- 期間字串不是 `YYYY-MM`、或母公司（`entities` 中 `role` 為 parent）不是恰好一家 E-TW01（分錄記入的公司）：拒絕。
- O2C、P2P 單據不帶公司，分錄記在母公司（`gl_entries.entity_id` 預設值 E-TW01），所以查母公司的期間。

適用的寫入：`post_revenue_journal`（期間參數）、`post_supplier_invoice`（供應商發票日期的月份）、`post_goods_receipt`、`apply_payment`（ERP 模擬時鐘當月），以及外部輸入 `bank_confirmation`（確認時間的月份；拒絕時回 `INVALID_STATUS`，不寫證據與任何資料）。R2R 的過帳要求期間由本結帳執行結帳中，反向分錄在寫入時查是否鎖定（與上列共用同一查詢）。`publish_revenue_report` 不擋：只讀總帳、另存報告，不新增分錄（D82）。不經此檢查：示範資料載入 `seed-period`（把期初餘額寫進已鎖定的 2026-09，是載入工具、不是業務寫入）；`late-posting` 沿用自己的檢查。

**銀行確認被擋時怎麼接手**：款項實際上已付出，但付款維持 sent、應付未清、沒有入帳。輸入確認的指令當場失敗並印出原因；該案的付款執行步驟停在等待外部，超過 `config/runtime/console.yaml` 的 `waiting_external`（3 天）後，營運總覽列為停留過久。由人在開啟中的期間重新輸入同一筆確認，記帳月份就是重新輸入時的月份（沒有重新開啟期間的流程）。在那之前帳上少這筆付款，與真實銀行帳戶的餘額會有差異；模擬的銀行對帳單明細是隨確認一起寫入的，所以系統內的銀行對帳看不到這個差異。流程定義中付款執行的 5 天逾時（`on_timeout: exception`）目前沒有程式會自動開例外。

沒有公司欄位的表（`ar_items`、`ap_items`、`stock_p2p`、`invoices`、`supplier_invoices`）屬於母公司 E-TW01。統制科目是 `control_for` 指向該子帳且啟用的科目，餘額取截至該期間的累計，資產為借減貸、負債為貸減借。驗證規則的定義（含 `round_amount_above_materiality`＝金額大於 `materiality_twd` 且為 1,000 的倍數、`posted_outside_business_days`＝ERP 模擬時鐘的日期落在週六或週日）見 `services/aios/gateway/actions/journal_batch_validate.py` 的模組說明。

子帳的來源（子帳關帳使用）：應收＝`ar_items.open_twd` 合計；應付＝`ap_items.open_twd` 合計；存貨＝`stock_p2p` 各存放狀態數量 × 品項標準成本；固定資產＝`fixed_assets.cost_twd` 合計。O2C 的 `customers.ar_open_twd` 是信用管理用的主檔數字，不是子帳。

### 期間資料

R2R 需要一個月的帳才有東西可結。R-A 不做大量交易的產生器，改用種子資料 `period_dataset` 的固定最小資料（單一公司 E-TW01，情境 R02）。`python -m aios.tools.demo reset` 只載入主檔（公司、科目、期間、範本），**不**載入這份資料，因為 O2C、P2P 示範從空的總帳開始（既有測試讀整張 `gl_entries`）。`python -m aios.tools.demo seed-period --period 2026-10` 在重置之後載入它，一次交易、重複執行不重複載入：

- 2026-09 期末的開帳餘額（一張分錄，保留盈餘承接以前的損益）與 2026-10 的交易分錄：一筆銷貨（營收 105,000、稅 5,250、應收 110,250）與當期收款，一筆採購（收貨 123,000、進項稅 6,150、應付 129,150）與當期付款；
- 銀行對帳單：2026-09-30 的期初餘額明細一筆 2,000,000（類型 `opening_balance`），加上本期明細兩筆，最後一筆日期為 2026-10-31（期末），所以資料蒐集的銀行對帳單項目取得；期初加本期淨額 = 1,981,100 = 1101；
- 未結項目兩筆：科目 2179、公司 E-TW01、來源文件 CB-2610-GRNI、金額 −41,000（佐證已有、總帳尚未入帳；絕對值 41,000）、日期 2026-10-28；另一筆科目 1215、公司 E-TW01、編號 CB-2610-GRNI-1215、來源文件 CB-2610-GRNI、金額 −41,000、日期 2026-10-28（D76）；
- 合約負債明細表：表存在、沒有資料列，2130 的佐證餘額為 0；
- 存貨（`stock_p2p`）、固定資產登記簿、四個計算基礎：折舊 18,750（設備成本 1,125,000、60 個月）、預付攤銷 6,250（保險費 75,000、12 個月）、薪資應計 32,480、已收貨未到票 41,000。已收貨未到票**只**是計算基礎，不在總帳、也不在存貨子帳（由結帳的調整分錄借 1215、貸 2179 認列；1215 不是統制科目，存貨子帳不變）。

資料自洽：E-TW01 試算表平衡、銀行餘額不為負、四個子帳等於各自的統制科目（應收 0＝1191、應付 0＝2171、存貨 632,000＝1210、固定資產 1,125,000＝1600）。E-TW02 只有主檔與期間（2026-09 已鎖、2026-10 開啟），沒有交易。

**第二期間（XAIOS-256）**：E-TW01 另有期間 2026-11（開啟），資料在 `seed.yaml` 的 `later_period_datasets`，2026-10 鎖帳後以 `seed-period --period 2026-11` 載入。內容：一筆銷貨（營收 80,000、稅 4,000、應收 84,000）與當期收款、一筆租金費用（20,000、進項稅 1,000、應付 21,000）與當期付款；銀行對帳單的 2026-10-31 期初餘額明細 1,981,100 加本期兩筆，最後一筆日期為 2026-11-30；未結項目兩筆：CB-2611-GRNI（2179）與 CB-2611-GRNI-1215（1215，D76），都是 −20,500、2026-11-28、來源文件 CB-2611-GRNI；四個計算基礎：折舊 18,750、攤銷 6,250、薪資應計 32,480、已收貨未到票 20,500（50 kg × 410）。不重複載入存貨與固定資產登記簿，交易不涉及進貨，1210 仍為 632,000。前期的未結項目不會沖銷，對帳時只選本期日期的項目。

大量交易的產生器、關係人銷貨、已交貨未開票、「預期答案」輸出與以 `world` 刻意破壞資料的作法，留給之後需要它們的票（R03、R04 等情境）。

## 2. 讀取

實作 `contracts/erp.tools.yaml` 的每個工具。使用唯讀的資料庫連線。來自外部的文字（客戶名稱、聯絡人、收到的訊息內容）回傳時包裝為不可信內容。

唯讀連線（XAIOS-357）：各服務讀取 ERP、閘道與工單的資料庫檔時，都經 `aios.common.sqlite_ro.connect_readonly()`，以 `mode=ro` 開啟且不能掛載其他資料庫。別的程序正好回復一筆交易時（閘道每次模擬都以回復結束），SQLite 可能誤判資料庫需要修復，而唯讀連線不能修復，於是回 `SQLITE_READONLY_ROLLBACK`（「attempt to write a readonly database」）。資料沒有問題，鎖定等待時間對它也無效，所以只對這個錯誤重試，最多 5 秒；其他錯誤一律不重試，寫入仍立即被拒絕。寫入程序若真的在提交途中被強制結束，日誌檔會留到下一次可寫連線開啟時才修復，在那之前讀取於 5 秒後以同樣的錯誤失敗。

O2C 主線用到的讀取工具全數為 `subset: declared`，由 erp MCP 伺服器公開（D49）：`get_customer`、`find_customers`、`get_product`、`find_products`、`get_price`、`get_document`、`search_documents`、`get_events`，以及 `get_stock`、`get_ar_items`、`get_bank_receipts`、`get_gl_entries`、`get_credit_status`、`get_atp`。P2P、R2R 的其餘讀取工具仍為 `undeclared`（P2P 已公開的見 D49 之後各票；R2R 已公開 XAIOS-203 的四個：`get_entities`、`get_period`、`get_trial_balance`、`get_close_checklist`，與 XAIOS-204 的五個：`get_journal_templates`、`get_calculation_basis`、`get_journal`、`search_journals`、`get_subledger_summary`，以及 XAIOS-205 的 `get_account_balance`）。

XAIOS-205 的讀取（唯讀）：

- `get_account_balance(account_id, period, entity_id)`：`balance` 是截至該期間的累計餘額，方向依科目類別（同 `get_subledger_summary`）；`open_items` 是該科目該公司、日期不晚於期末的未結項目。科目或公司不存在回 `NOT_FOUND`。
- `get_reconciliation_support(source, period, entity_id)`：只給閘道用（契約 `undeclared`），回傳一個佐證來源的 `balance_twd`。合約負債明細表查詢成功、沒有資料列時為 0（D59）。以下回錯誤，不視為 0：未知來源、資料表讀不到、銀行沒有日期為期初前一天的期初餘額明細（含完全沒有對帳單）、該期間沒有已收貨未到票報表（沒有這類收貨的期間，報表金額為 0）、非母公司的應收、應付、存貨子帳（單據不帶公司，都屬於母公司）。合約負債明細表的每一列是該期間的增減，加總到期末。銀行佐證 = 期初餘額 + 本期起日至期末的明細。

XAIOS-204 的五個讀取工具（唯讀）：

- `get_journal_templates(period, entity_id?)`：該期間到期的分錄範本（範本皆為每月）。
- `get_calculation_basis(basis_type, period, entity_id)`：計算基礎的文件編號、金額與明細；沒有回 `NOT_FOUND`。
- `get_journal(journal_id)`、`search_journals(period, entity_id?, status?, template_id?, account_id?, limit?)`：分錄含明細與 `content_hash`。
- `get_subledger_summary(subledger, period, entity_id)`：子帳合計、統制科目與餘額、該期間未過帳單據數、狀態（open、closed）、關帳的結帳執行編號（未關帳為空）。

另有只給閘道用、不在契約裡的 `get_gl_account(account_id)`（科目是否啟用、控制哪個子帳）。`get_document` 可讀 `validation_report` 與 `subledger_close`。

R2R 四個讀取工具（唯讀）：

- `get_entities(close_run_id?)`：公司（id、名稱、角色 parent／subsidiary、幣別、母公司、持股比例）、關係人科目對、`is_group`。不給 `close_run_id` 時，`is_group` 為 ERP 內的公司多於一家時為 true（行為不變）。給了 `close_run_id`（案件事實 `cutoff.close_run_id`）時，只看該結帳執行的公司範圍：回傳的公司只含範圍內的公司，`is_group` 為範圍內公司多於一家時為 true。讀取時一併核對該結帳執行屬於呼叫端所指的案件（`close_runs` 的案件欄位）；結帳執行不存在或不屬於該案件，回 `NOT_FOUND`，略過因此被拒（D51）。給了 `close_run_id` 時另回 `grni_basis_twd`（D87，XAIOS-360）：該結帳執行期間、範圍內各公司 `goods_received_not_invoiced` 計算基礎的合計，取到分；任一公司缺基礎列為 `null`（沒有列不等於 0）。不給時沒有這個欄位。
- `get_period(period, entity_id?)`：每家公司該期間的狀態（open、closing、locked）、結帳執行 id、鎖定時間；沒有符合的期間回 `NOT_FOUND`。
- `get_trial_balance(period, entity_id?, consolidated?)`：單一公司截至該期間（含）的累計試算表，每個科目一行（借方、貸方、餘額），加上借貸合計與 `balanced`。合併試算表待合併步驟實作，之前要求 `consolidated` 或不給 `entity_id` 一律回 `SCHEMA_VIOLATION`。
- `get_close_checklist(close_run_id)`：結帳執行範圍內各公司，ERP 對五個檢查項目（銀行對帳單至期末、子帳彙總、計算基礎、匯率、子公司報表包）持有與否（`obtained`）與原因。這只是證據；「不適用」由閘道依固定規則判定（見 `docs/specs/gateway.md`），不在此讀取。ERP 沒有匯率表與子公司報表包表：範圍內全為 TWD 或沒有子公司時視為不需要而取得，否則回未取得。

兩個計算型工具（唯讀，不新增業務規則；「今天」取模擬時鐘的日期，見第 5 節）：

- `get_credit_status(customer_id)`：`limit_twd`、`open_twd`、`overdue_twd` 取自客戶主檔（`credit_limit_twd`、`ar_open_twd`、`ar_overdue_twd`，與 `get_customer` 相同）。`overdue_days_max` ＝ 該客戶未結清應收（`ar_items.open_twd > 0`）所對應發票中，（今天 − `due_date`）天數的最大值；沒有未結清應收、或都尚未到期時為 0。客戶不存在回 `NOT_FOUND`。
- `get_atp(product_id, qty)`：`available_now` ＝ `max(0, min(qty, on_hand − reserved))`；`shortage` ＝ `qty − available_now`；`earliest_date` ＝ 今天（`shortage` 為 0 時），否則今天 ＋ 產品 `lead_time_days`。產品或庫存紀錄不存在回 `NOT_FOUND`。

## 3. 寫入

`actions.yaml` 中每個 `erp_op` 與 `compensation` 各一個函式，只由閘道呼叫（R2R 由各 R-A Story 隨其動作補齊；O2C、P2P 的補償由各自的補償 Story 補上，在那之前，宣告了補償但函式未實作的動作，讀回失敗時停在 `failed` 並開例外）。每個函式：

- 接受冪等鍵；鍵已存在則回傳先前的結果，不重複寫入。
- 在單一資料庫交易中完成。
- 自己也檢查基本的資料完整性（外鍵、非負庫存、借貸平衡）。這模擬真實 ERP 也會拒絕不合法的交易。
- 回傳建立或變更的單據編號。

連帶效果：

| 操作 | 連帶 |
|---|---|
| `issue_invoice` | 建立應收項目（D2 不寫分錄；營收分錄由 `post_revenue_journal` 寫入） |
| `apply_payment` | 減少應收未收金額與收款未沖銷金額；分錄：借銀行存款，貸應收帳款（金額為沖銷金額，期間為沖銷日所在月份，參照為銀行收款編號，不是發票編號） |
| `post_revenue_journal` | 分錄：借應收帳款（含稅總額），貸銷貨收入（未稅金額），貸銷項稅額（稅額；稅額為 0 時沒有這一行）。三個金額都從發票讀取（D81） |
| `release_shipment` | 減少在庫與保留 |
| `outbox_send` | 寫入寄件匣；不實際寄出 |

**O2C 保留與出貨的數量上限（D71）。** `reserve_stock` 在同一交易內逐品項檢查：訂單既有保留量加本次保留量加該訂單已出貨量（出貨單狀態 released 或 delivered 的明細合計）不得超過訂購量；`release_shipment` 逐品項檢查：已出貨量加本次出貨量不得超過訂購量。超過以 `inventory` 拒絕，不寫入。出貨會刪除保留列、訂單仍是 open，沒有這個檢查，已全數出貨的訂單可以再保留、再出貨。

P2P 的連帶效果：

| 操作 | 連帶 |
|---|---|
| `create_budget_commitment` | 增加成本中心的已保留金額 |
| `post_goods_receipt` | 增加待驗庫存；分錄：借原物料，貸暫估應付 |
| `record_inspection_result` | 待驗庫存轉為可用或凍結 |
| `post_supplier_invoice` | 建立應付項目；分錄：借暫估應付與進項稅額，貸應付帳款；保留金額轉為已支出 |
| `send_bank_payment` | 建立銀行付款（狀態 sent）；不產生分錄 |
| （事件）`bank.payment_confirmed` | 新增銀行對帳單明細；分錄：借應付帳款，貸銀行存款；應付未付金額歸零 |

每個寫入另有對應的 `preview` 分支：執行相同的計算，回傳將發生的變更，然後回滾交易。

**合約與生產工單（XAIOS-248）。** `create_contract` 只收報價編號與客戶編號（客戶只用來與報價比對；條款即報價內容，`contracts` 不另存），寫入時重查報價存在、屬於該客戶、已接受、沒有未取消的合約（資料庫唯一索引），建立狀態為 sent_for_signature 的合約。`create_production_order` 在同一交易內重查訂單 open 且已放行，重算每個品項的缺料（訂購量減已為該訂單保留量、再減該訂單已出貨量（released 或 delivered），最小為 0，D51、D68），明細必須逐品項等於缺料，且同一訂單同一品項沒有 released 工單；工單明細寫入交易內算出的缺料，`due_date` 必須是 YYYY-MM-DD 日期；不改庫存。`contract`、`production_order` 可用 `get_document`、`search_documents` 讀取。`outbox_send` 的相關單據可以是合約（客戶取自其報價）。生產完工見第 4 節 XAIOS-268；合約簽回與以合約建單見第 4 節 XAIOS-267。

**合約與生產工單的補償（XAIOS-266）。** `cancel_contract`、`cancel_production_order` 只以原寫入回傳的 `document_id` 查回單據，只改 `status`，不動庫存與 `signed_at`。合約 sent_for_signature、工單 released 改為 cancelled；已是 cancelled 成功且不變；合約 signed、工單 completed 以 `state` 拒絕；單據不存在以 `reference` 拒絕。拒絕時動作停在 `failed` 並開例外，由人處理。

**O2C 營收與對帳的補償（XAIOS-232）。** 四個補償都以原寫入回傳的 `document_id` 為對象，保留歷史、不刪資料列。`cancel_quotation` 把 issued 的報價改為 cancelled。`reverse_revenue_journal` 以 `REV-<原分錄編號>`、同期間、同參照寫入借貸相反的分錄（只限發票的營收分錄）；期間不收分錄時拒絕（D82），動作停在 `failed`。`withdraw_revenue_report` 把 published 改為 withdrawn，`reopen_reconciliation` 把 closed 改為 reopened。已補償過的再呼叫成功且不變。後三個另核對單據屬於本案件。

- 「發票已認列」＝以該發票為參照的分錄還有任一科目淨額不為 0（沖銷後淨額為 0，可再認列）。認列寫入、`not_already_recognized`、`close.initiate` 與應收子帳的未過帳單據數都用這個定義。
- 期間營收＝4101 的貸方減借方（營收報告的寫入與 `ties_to_gl` 都用淨額）。

**O2C 單據狀態的補償（XAIOS-243）。** 五個補償都以原寫入回傳的 `document_id`（訂單或發票）為對象，核對單據屬於本案件。狀態不符就以 `state` 拒絕、不寫入，動作停在 `failed`，由人處理：補償可能在中斷續跑後才發生，不能撤掉後面已合法完成的工作。

| 補償（原寫入） | 可以補償的狀態 | 復原 |
|---|---|---|
| `cancel_sales_order`（`create_sales_order`） | 訂單 open、credit_hold，沒有保留、未取消的生產工單、出貨單 | 訂單改為 cancelled |
| `set_order_credit_status_hold`（`set_order_credit_status`） | 訂單 open、released，沒有保留、未取消的生產工單、出貨單 | 信用狀態改回 credit_hold |
| `release_reservation`（`reserve_stock`） | 訂單 open、有保留，沒有出貨單與已完工的生產工單（完工的成品也保留在同一列，D66） | 刪除該訂單的全部保留，庫存的保留量扣回同量 |
| `issue_credit_note`（`issue_invoice`） | 發票 issued、未收任何款項、營收未認列 | 發票改為 credited，未收金額改為 0（開票沒有分錄，所以不寫分錄） |
| `reverse_payment_application`（`apply_payment`） | 發票恰好一筆收款沖銷，訂單沒有已結的對帳 | 刪除該筆沖銷，金額加回未收金額與收款未沖銷金額，並以 `REV-<原分錄編號>`、同期間、同參照寫入借貸相反的收款分錄；期間不收分錄時拒絕（D82） |

- 前兩個與折讓：已經在復原後的狀態時成功且不變。另外兩個會刪除資料列，沒有東西可復原時拒絕。同一冪等鍵重送一律回傳第一次的結果。
- 已折讓的發票不能認列營收、不能收款，同一出貨單也不能再開發票。它不算未過帳單據（`close.initiate`、應收子帳），否則該月子帳永遠無法關閉。
- 限制：原寫入只回傳發票或訂單編號，所以同一發票有多筆沖銷時拒絕補償；庫存保留以整張訂單釋放。

**P2P 請購到應付的補償（XAIOS-233）。** 十一個補償都只收原寫入回傳的 `document_id`（另核對屬於本案件），其餘從 ERP 讀取。只在下列狀態復原；其他狀態以 `state` 拒絕且不寫入，動作停在 `failed` 由人處理（中斷的執行可能很晚才讀回與補償，之後合法完成的工作不可被撤掉）。

| 補償 | 只在此狀態 | 復原 |
|---|---|---|
| `cancel_purchase_requisition` | 請購 open、沒有預算保留（含已釋放的）、沒有尋源事件 | 改 cancelled |
| `release_budget_commitment` | 保留 committed、請購沒有尋源事件 | 改 released，扣回成本中心已保留金額 |
| `cancel_sourcing_event` | 沒有詢價單 | 刪除該列 |
| `cancel_rfq` | 詢價單 sent、沒有報價 | 改 cancelled |
| `revoke_award` | 詢價單 awarded、沒有未取消的採購單 | 回到 sent，清掉 `awarded_quote_id` |
| `cancel_purchase_order` | 採購單 issued、沒有送貨單 | 改 cancelled |
| `reverse_goods_receipt` | 收貨 posted、沒有品檢報告 | 刪除收貨；扣回待驗庫存；`open_qty` 重算為訂購量減其他收貨量（最小 0；超收時不可直接加回）；鏡像分錄 |
| `reverse_inspection_result` | 已判定、該採購單沒有 matched 或 posted 的發票 | 庫存回到待驗；清掉判定；收貨回到 posted |
| `cancel_supplier_invoice` | 發票 registered | 刪除該列；`inbound_invoices.registered` 回 0 |
| `reblock_invoice_match` | 發票 matched、沒有應付項目 | 回到 registered、`payment_block` 回 match_pending、清掉 `match_result` |
| `reverse_supplier_invoice` | 應付未付金額等於原額、沒有任何付款提案（含已取消） | 刪除應付項目；發票回 matched；保留回 committed；`committed_twd` 加回、`spent_twd` 扣回；鏡像分錄 |

- 鏡像分錄：只新增借貸相反的分錄（`REV-<原分錄編號>`、同期間、同參照），原分錄不改不刪；同一參照先前已沖銷過的不重複沖銷。期間不收分錄時拒絕（D82）。
- 已補償過：資料列仍在的，再呼叫成功且不變；資料列已刪除的，同一冪等鍵回傳先前結果，其他鍵以 `reference` 拒絕。

**付款的補償（XAIOS-246）。** 規則同上（只收 `document_id`、核對本案件、其他狀態拒絕且不寫入）。

| 補償 | 只在此狀態 | 復原 |
|---|---|---|
| `cancel_payment_proposal` | 付款提案 proposed | 改 cancelled（同一應付可再提案） |
| `revoke_payment_authorization` | 提案 authorized 且沒有任何銀行付款 | 回到 proposed，清掉 `authorized_by`、`authorized_role`、`authorized_at` |
| `reopen_payment_reconciliation` | 對帳紀錄存在 | 刪除該筆 closed 紀錄；應付、銀行明細、總帳不動 |

- 已送出付款（executed）的提案一律拒絕：復原會隱藏一筆付款，並可能重複付款。
- `revoke_payment_authorization` 先查銀行付款，再判斷「已是 proposed」：只有沒有銀行付款且三個授權欄位皆空，才視為已撤銷而成功；否則拒絕。

## 4. 外部世界模擬

`world.py` 依 `erp.mock.yaml` 的 `world_simulation.auto_events`，在特定寫入發生後排定未來的事件：

| 觸發 | 排定的事件 | 效果 |
|---|---|---|
| 報價的訊息已寄出 | `customer.accepted_quote` | 報價狀態改為已接受 |
| 合約已送簽 | `contract.signed` | 合約狀態改為已簽署 |
| 生產工單已建立 | `production.completed` | 工單完工，增加在庫，並在同一交易為該訂單保留同量（D66） |
| 出貨已放行 | `delivery.confirmed` | 出貨單狀態改為已交貨 |
| 發票已開立 | `bank.receipt` | 新增一筆銀行收款，並在同一交易新增一筆銀行對帳單收入明細（`credit`、`transaction`，參考為匯款參考，日期為收款日）；重複輸入同一筆匯款，兩者都不重複 |

R2R 的連帶效果：

| 操作 | 連帶 |
|---|---|
| `start_close_run` | 範圍內各公司的期間狀態改為 closing |
| `record_data_certificate` | 寫入資料證明：逐項狀態（obtained、missing、not_applicable）、完整度、缺漏項目；執行必須是 active。逐項狀態與完整度是閘道的衍生事實，由閘道傳入（XAIOS-203） |
| `park_journal` | 由範本與計算基礎產生借貸兩行的暫存分錄；閘道傳入的金額必須等於基礎（XAIOS-204） |
| `record_validation_report` | 記錄本期批次全部暫存分錄（含上期產生的迴轉分錄，定義見第 1 節）的內容雜湊與警告（XAIOS-204、XAIOS-256） |
| `close_subledger` | 子帳該公司該期間改為 closed，記錄閘道讀到的合計與統制科目餘額（XAIOS-204） |
| `post_journal_batch` | 批次內所有分錄在單一交易中過帳；任何一張失敗則全部回滾。寫入時重查：報告涵蓋且僅涵蓋本期批次的暫存分錄（定義見第 1 節）、內容未變、借貸平衡、科目啟用、期間結帳中（XAIOS-204） |
| `delete_parked_journal`、`discard_validation_report`、`reopen_subledger`、`reverse_journal_batch` | 上面四個的補償：刪除暫存分錄、報告改為 discarded、子帳改回 open、寫入反向分錄並把分錄改為 reversed（XAIOS-204；迴轉分錄改回 parked，XAIOS-256） |
| `record_reconciliation_certificate` | 寫入對帳憑證；餘額是閘道的衍生事實。寫入時重查：執行 active 且屬於案件、期間結帳中、科目啟用、項目屬於該科目該公司且不重複、差額加得起來（XAIOS-205） |
| `post_adjusting_journal` | 過帳；應計類型另建立一張下期首日的迴轉分錄（狀態 parked，下期自動納入批次）。兩者在同一交易。借貸科目由閘道傳入；寫入時拒絕統制科目、停用科目、金額不等於計算基礎、重複（XAIOS-205；下期納入批次 XAIOS-256） |
| `revoke_reconciliation_certificate`、`reverse_adjusting_journal` | 上面兩個的補償：憑證改為 revoked（已撤銷的不再變更）；寫反向分錄、分錄改為 reversed、刪除暫存的迴轉分錄。期間已鎖定或迴轉分錄已過帳時拒絕，由人處理（XAIOS-205） |
| `run_consolidation` | 依關係人科目對與持股資料產生沖銷分錄與合併試算表 |
| `generate_financial_statements` | 依科目對應產生四張報表（資產負債表、損益表、權益變動表、現金流量表）、勾稽結果，並為每個數字產生參照代號；比較期間有給才計算與比較期間的差異；要不要給由租戶政策決定、由閘道核對（D57），示範政策為不比較（沒有重大差異）；在同一個交易中記錄總帳位置（範圍與比對同 `sign_off_statements`），供揭露資料核對數字一致（D61） |
| `sign_off_statements` | 寫入簽核紀錄，並在同一個交易中記錄範圍內每家公司在該期間，以及所有更早期間（不論是否已鎖定）的總帳位置（`gl_entries` 的筆數與最大序號，範圍見上表）。「簽核之後有過帳」= 重算的位置與記錄的不同（D60）。已鎖定的更早期間也在範圍內（D60；決定當時鎖帳後拒絕寫入尚未實作，XAIOS-337 實作後此前提已改變，規則保留不動）。不改 O2C、P2P 共用的表 |
| `publish_financial_report` | 報告狀態改為已發布；不可逆 |
| `lock_period` | 範圍內各公司的期間狀態改為 locked；之後任何寫入該期間的操作皆被拒 |

R2R 的外部世界：

| 觸發 | 排定的事件 | 效果 |
|---|---|---|
| 結帳執行開始 | `bank.statement_loaded` | 補齊期末的銀行明細 |
| 結帳執行開始 | `subsidiary.package_submitted` | 子公司提交報表包 |
| 總帳批次過帳完成 | `intercompany.confirmation_received` | 對方公司確認關係人餘額 |

R-A（單一公司 E-TW01）尚未排定這三個事件：期末的銀行明細已在 `seed-period` 的資料裡，沒有子公司，所以資料蒐集步驟不必進入 `waiting`，直接認證（流程定義的 `waits_for` 只限制 `wake_on` 能填哪些事件，不要求等待）。多公司與資料缺漏的情境（R04）再實作。

P2P 的外部世界：

| 觸發 | 排定的事件 | 效果 |
|---|---|---|
| 詢價訊息已寄出 | `supplier.quote_received`（每張詢價單一次，受邀供應商全部回覆後） | 每家回覆各新增一筆供應商報價；單價預設為最近採購價加減隨機幅度，可由情境指定 |
| 採購單訊息已寄出 | `supplier.po_confirmed` | 採購單狀態改為已確認 |
| 採購合約已送簽 | `supplier.contract_signed` | 合約狀態改為已簽署 |
| 採購單已確認 | `supplier.goods_delivered` | 新增送貨單 |
| 收貨已過帳 | `quality.inspection_completed` | 新增檢驗報告 |
| 採購單已確認 | `supplier.invoice_received` | 新增待登錄發票；時間可早於或晚於到貨 |
| 銀行付款已送出 | `bank.payment_confirmed` 或 `bank.payment_failed` | 見上表 |

情境可覆寫：報價的家數、價格、交期與備註；到貨數量；檢驗結果；發票的單價、數量、帳號、備註、是否重複寄送；銀行結果；供應商不回應。

### 客戶端輸入的來源紀錄（D31）

只有**初始詢價**由代理解析自然語言。之後客戶端的每一次輸入（接受報價、還價、採購單、補件、簽收）都經過同一個結構化輸入函式 `record_customer_input(type, fields, source)`，不論由示範操作者、保證執行器或排定的模擬事件呼叫。該函式在同一個交易中：寫入 `events` 表一列（`source` 必填）、並寫一筆 `external_input` 證據。

`source` 欄位：`type`（`initial_inquiry`、`demo_operator`、`assurance_runner`、`simulation`；預留 `email`、`portal`、`api`、`edi`，新增類型不改下游）、`entered_by`、`entered_at`（模擬時間與實際時間各一）、`transaction_id`（同一輸入重送時冪等）、`evidence_ref`（附件或原文的雜湊）。缺少任一必填欄位則拒絕。客戶提供的文字與附件一律視為不可信輸入（第 3 節回傳時包裝）。

初始詢價也經同一個函式記錄：輸入類型 `inquiry`，事件類型 `customer.inquiry_received`，`source.type = initial_inquiry`，必填欄位 `fields.customer_id`、`fields.text`（`text` 是不可信輸入，只放在資料欄位）。案件編號格式為 `CASE-<4 位流水號>`，由 ERP 在同一個交易中取 `events` 表既有案件的最大序號加 1 產生；證據寫在新案件自己的鏈。客戶不存在時拒絕且不寫入。同一 `transaction_id` 重送時回傳同一個案件編號，不新增事件與證據。（上一段第一句「只有初始詢價由代理解析自然語言」不變：代理仍負責解析，這裡只記錄原文。）

上表的客戶端事件（`customer.accepted_quote` 等）在示範模式由操作者以 `demo customer-input` 觸發，在保證情境由執行器呼叫同一個函式；自動排定只用於非客戶端事件（`production.completed`、`delivery.confirmed`、`bank.receipt` 等），或在 `source.type = simulation` 下明確標示。

**切片 A 不做自動排定（D38）。** `world.py` 尚未實作，在它實作之前 `erp.mock.yaml` 的 `world_simulation.auto_events` 不生效，上表的自動排定一律不發生，包含客戶端事件。客戶端輸入一律由示範操作者或保證執行器經 `record_customer_input` 呼叫。`world.py` 實作時另開工單；屆時由模擬事件排定的客戶端輸入要以 `source.type = simulation` 經同一個函式記錄。

事件在模擬時間到達排定時間時才寫入 `events` 表。情境可以覆寫行為（例如短付、客戶拒絕報價、重複事件）。

**供應商報價（XAIOS-181）。** 報價是同一個函式的輸入類型 `supplier_quote`（`fields.case_id`、`supplier_id`、`unit_price`，可選 `delivery_date`，預設 ERP 日期加 14 天；可選 `note`，供應商自己寫的附註，讀取時以不可信文字回傳（XAIOS-197）；有效期 30 天；付款條件取自主檔），示範時以 `python -m aios.tools.p2p_demo supplier-quote` 一次代一家回覆。每家回覆到達時立即寫入報價與 `external_input` 證據；`events` 的 `supplier.quote_received` 只在受邀供應商全部回覆後寫入一次，因為分派器對一個事件只喚醒一次，步驟若仍須等待會被記成「事件未處理」的例外。這是本節「同一交易寫入 `events` 一列」的唯一例外。未受邀、重複回覆或沒有待回覆詢價單時拒絕。已知限制：供應商遲遲不回覆的催詢與逾期評選未做；單一單價只能回覆單一明細的詢價單。

**供應商確認採購單（XAIOS-182）。** 確認是輸入類型 `po_confirmation`（`fields.case_id`、`po_id`），示範時以 `python -m aios.tools.p2p_demo po-confirmation` 代供應商確認：同一交易把狀態為 issued 的採購單改為 confirmed、寫入事件 `supplier.po_confirmed` 與 `external_input` 證據；不是 issued 的採購單或他案的採購單拒絕。上表「採購單訊息已寄出」的自動排定未做，確認一律由人工指令觸發。

**採購合約與供應商簽回（XAIOS-249）。** `create_purchase_contract` 只收採購單編號（條款即採購單內容，`purchase_contracts` 不另存），寫入時重查採購單屬於本案件、狀態 confirmed、沒有未取消的合約（資料庫唯一索引），建立狀態為 sent_for_signature 的合約；狀態另有 signed、cancelled。簽回是輸入類型 `contract_signature`（`fields.case_id`、`contract_id`），示範時以 `python -m aios.tools.p2p_demo contract-signature` 代供應商簽回：同一交易把本案件狀態為 sent_for_signature 的合約改為 signed、記 `signed_at`、寫入事件 `supplier.contract_signed` 與 `external_input` 證據；其他狀態或他案的合約拒絕。上表「採購合約已送簽」的自動排定未做，簽回一律由人工指令觸發；寄給供應商的合約訊息、拒簽與逾期未簽未做。

**採購合約的補償（XAIOS-269）。** `cancel_purchase_contract` 只以原寫入回傳的 `document_id` 查回合約，只把狀態 sent_for_signature 的合約改為 cancelled，不動 `signed_at`、採購單、預算保留與總帳。合約 signed 或已是 cancelled 以 `state` 拒絕；不存在以 `reference` 拒絕。

**銷售合約簽回與以合約建單（XAIOS-267）。** 簽回是輸入類型 `customer_contract_signature`（`fields.case_id`、`contract_id`；`contract_signature` 是 P2P 供應商簽回，不共用），示範時以 `python -m aios.tools.demo customer-input sign-contract --case <案號> --contract <合約編號> --operator <操作者>` 代客戶簽回：先寫 `external_input` 證據，再於同一交易把本案件狀態為 sent_for_signature 的合約改為 signed、記 `signed_at`、寫入事件 `contract.signed`；其他狀態或他案的合約拒絕，同一 `transaction_id` 重送不新增。`sales_order.create` 的 `source_document_id` 可以是已接受的報價或已簽署的合約：來源是合約時，客戶、明細與付款條件比對合約所指的報價（該報價仍須是已接受），訂單保存傳入的合約編號。一張報價與它的所有合約視為同一來源，閘道的 `no_duplicate_order` 與 `create_sales_order` 的寫入交易都以此拒絕第二張 open 訂單。合約步驟存在時不強制只能以合約建單；上表「合約已送簽」的自動排定、客戶拒簽與逾期處理未做。

**生產完工（XAIOS-268）。** 完工是輸入類型 `production_completion`（`fields.case_id`、`production_order_id`），示範時以 `python -m aios.tools.demo customer-input complete-production --case <案號> --production-order <工單編號> --operator <操作者>` 代工廠回報；上表「生產工單已建立」的自動排定未做。先檢查、再寫 `external_input` 證據：工單不存在或不屬於本案件以 `NOT_FOUND` 拒絕；工單不是 released、訂單不是 open 或信用未放行，以 `INVALID_STATUS` 拒絕；任一品項「該訂單既有保留量＋已出貨量（released 或 delivered）＋工單數量」超過訂購量，以 `INVALID_STATUS` 拒絕整張工單（D71，不只保留一部分）。通過後於同一交易：工單改為 completed，每個品項的在庫與保留各增加工單數量（數量取自工單，呼叫者不能輸入），併入該訂單該品項既有的保留列，沒有才新增，寫入事件 `production.completed`；同一 `transaction_id` 重送不新增。保留的補償 `release_reservation` 未實作；日後實作時不可整列刪除保留，因為同一列可能已併入完工數量。部分完工、報廢與生產成本分錄未做。

**送貨與檢驗（XAIOS-183）。** 送貨是輸入類型 `goods_delivery`（`fields.case_id`、`po_id`），示範時以 `python -m aios.tools.p2p_demo goods-delivery` 代供應商一次全數交貨：同一交易為狀態 confirmed、尚無送貨單的採購單新增送貨單（明細數量等於採購單）並寫入事件 `supplier.goods_delivered` 與 `external_input` 證據。檢驗是輸入類型 `inspection_result`（`fields.case_id`、`receipt_id`），以 `inspection-result` 指令輸入「檢驗合格」：為狀態 posted、尚無報告的收貨單新增檢驗報告（結果 pass、全數合格、不合格 0）並寫入事件 `quality.inspection_completed`。上表「收貨已過帳」與「採購單已確認」的自動排定未做，一律由人工指令觸發；短交、超交與檢驗不合格的情境未做。`stock_p2p` 的 `id` 就是品項 id，收貨時才建立列（種子沒有期初庫存）；`get_material` 另回傳 `stock`（待驗、可用、凍結，從未收貨為 0）。`post_goods_receipt` 的數量取自送貨單、金額取自採購單單價；分錄借 1210 原物料、貸 2179 暫估應付，期間取 ERP 時鐘的年月。`record_inspection_result` 的數量取自檢驗報告，並把收貨單改為 accepted 或 rejected。

**供應商發票（XAIOS-184）。** 發票是輸入類型 `supplier_invoice`（`fields.case_id`、`po_id`、`tax_rate_pct`，可選 `bank_account`、`note`），示範時以 `python -m aios.tools.p2p_demo supplier-invoice` 代供應商開票：僅限已有 accepted 收貨單的案件採購單；同一交易新增 `inbound_invoices` 一列（明細為已驗收收貨量乘採購單單價，稅額為未稅乘 `tax_rate_pct`，發票日為 ERP 時鐘的日期，統編與預設匯款帳號取自供應商主檔）並寫入事件 `supplier.invoice_received` 與 `external_input` 證據。`--bank-account` 與 `--note` 是寄件者自己寫的內容：帳號可以與主檔不同，`note` 以不可信文字回傳，且沒有任何寫入函式能依它改變 `suppliers`。`register_supplier_invoice` 把金額從該文件複製到 `supplier_invoices`（付款凍結 `match_pending`，狀態 registered）；`release_invoice_match` 解除凍結並存比對結果（狀態 matched）；`post_supplier_invoice` 建立 `ap_items`（原始與未付金額＝發票含稅總額，到期日由閘道依發票日與採購單付款條件計算）、狀態改為 posted，分錄借 2179 暫估應付（未稅）與 1268 進項稅額、貸 2171 應付帳款（含稅），請購單的預算保留改為 released，成本中心的已保留減去該保留金額、已支出加上未稅金額。期間為發票日的年月，已鎖定時拒絕（XAIOS-337，見第 1 節「鎖帳後拒絕寫入」）。`get_ap_items` 與擴充的 `get_supplier`（另回傳統編、銀行帳號、帳號變更日、付款凍結）只供閘道讀取（`get_ap_items` 自 XAIOS-185 起公開給代理；`get_supplier` 仍只供閘道）。

**付款與銀行對帳（XAIOS-185）。** `create_payment_proposal` 只收應付項目、閘道算出的金額與付款日（＝到期日）；收款帳號與帳號變更日由寫入函式自己讀供應商主檔。同一應付項目只能有一張未取消的提案（資料庫唯一索引）。`authorize_payment_proposal` 實際寫入時必須帶核准的人（`human:`），由閘道取自自己的動作紀錄；預覽不記。`send_bank_payment` 要求提案已授權、主檔帳號未變、應付未付金額等於提案金額，一張提案只能有一筆付款，不產生分錄。銀行確認是輸入類型 `bank_confirmation`（`fields.case_id`、`payment_id`、`amount_twd`），示範時以 `python -m aios.tools.p2p_demo payment-confirmation` 代銀行確認：只接受狀態 sent 的付款、金額須完全相符；同一交易把付款改為 confirmed、新增一筆扣款對帳單明細、應付未付金額歸零、分錄借 2171 應付帳款、貸 1101 銀行存款，並寫入事件 `bank.payment_confirmed` 與 `external_input` 證據。同一筆付款只能確認一次。`close_payment_reconciliation` 一張採購單一筆。`payment_proposal`、`bank_payment`、`payment_reconciliation` 可用 `get_document`、`search_documents` 讀取（提案與付款含收款帳號）；`get_document` 的 `payment_proposal` 另附 `content_hash`，涵蓋編號、案件、應付項目、供應商、金額、收款帳號、帳號變更日、付款日，不含狀態與授權欄位（D86）；`get_bank_statement_lines` 公開但不回傳帳號。付款失敗、部分付款與補償操作未做。匯款通知（範本 `remittance_advice`）只寄給已確認付款的供應商，每個變數對照 ERP。

## 5. 模擬時鐘

- `clock: simulated` 時，時間只在被推進時前進。
- `python -m aios.tools.demo advance --days 5` 或保證執行器呼叫推進函式。
- 推進時，到期的排定事件依序寫入 `events` 表。
- 所有服務透過共用的時間函式取得現在時間，所以到期日、催收時點、租約都跟著模擬時鐘走。
- 起始模擬時間來自租戶的 `adapters/erp.mock.yaml` 欄位 `clock_start`（ISO 8601，UTC）；`demo reset` 以它初始化時鐘，缺少時 `reset` 失敗（結束碼 1）。示範租戶的值為 `2026-11-16T09:00:00Z`。
- 種子資料中與日期有關的值寫成相對於起始日（`clock_start` 的日期），在任何年份都保持原意（XAIOS-210）：成本中心的 `period` 寫 `start-year`，載入時成為起始日的年份；供應商銀行帳號的 `changed_at` 寫 `start-9d`，載入時成為起始日前 9 天，用來測 30 天冷靜期（`bank_account_cooling_off_days`）。其他日期照寫（其他供應商的變更日都早於冷靜期）。預算檢查與冷靜期規則本身不變。
- 示範若在 `reset` 之後才把模擬時鐘移到別的日期（真實代理的示範移到真實日期），要再執行 `python -m aios.tools.p2p_demo align-dates`：把這些相對值改以目前模擬日期計算，金額與其他資料不動。

## 6. 錯誤注入

`fault_injection` 設定供保證情境使用：寫入失敗率、事件重複率、回應延遲。可指定只對某個操作生效以及失敗幾次後恢復。

## 7. 示範工具

```bash
python -m aios.tools.demo reset                 # 清空並載入種子資料
python -m aios.tools.demo new-case --customer C-1001 --text "…"
python -m aios.tools.demo advance --hours 2     # 推進模擬時鐘
python -m aios.tools.demo customer-input accept-quote --case <案件編號> --operator <姓名> [--quotation <報價編號>]   # 客戶端輸入，欄位依類型
python -m aios.tools.demo show <案件編號>        # 案件的所有 ERP 單據
```

案件有多張 `issued` 報價而未給 `--quotation` 時，結束碼 1 並列出報價編號，不寫入；只有一張時可省略。

**實作說明（XAIOS-208）**：R2R 的人工指令在 `aios.tools.r2r_demo`。其中 `late-posting --period 2026-10 --entity E-TW01 [--operator 姓名]` 代表外部世界直接進入總帳的分錄（情境 R15）：寫一筆平衡分錄（借 6300、貸 2201，1,000，無案件編號）；期間已鎖或不存在時拒絕（結束碼 1），不寫入。操作者記在 `_platform` 鏈的一筆 `external_input` 證據。這是示範工具，不是業務寫入（寫入在 `seed.py` 的 `late_posting`）：沒有 MCP 工具、閘道動作或名冊授權可以呼叫它，代理唯一的寫入路徑仍是閘道。

`demo reset` 只重建 ERP 資料庫，不清除該租戶的證據目錄（`evidence/*.jsonl`）：證據鏈是稽核資料，不可改寫（原則 3、8），reset 也不例外（D43）。後果：

- reset 之後記錄的新詢價，案號接續舊證據鏈的案號。案號取 `events` 與證據鏈檔兩者的最大序號加一（D38），所以不會回到 `CASE-0001`。
- 已在任何一條證據鏈上的 `transaction_id`：內容相同時回傳舊的案件，內容不同時回 `CONFLICT`。

已知限制：需要完全重現示範時，請把 `AIOS_DATA_DIR` 指向全新的空目錄，不要期待 reset 清掉證據。

## 8. 驗收

- 讀取工具全數實作，回傳形式符合契約。
- 每個寫入：正常、冪等重放、預覽不留痕跡、資料完整性拒絕，各有測試。
- 一個腳本不經模型，直接呼叫寫入函式與推進時鐘，能跑完所選流程第一個情境（O2C 的 S01 或 P2P 的 P01）的完整單據鏈，且總帳借貸平衡。
- P2P：不存在任何能修改 `suppliers` 的函式（以測試掃描模組確認）。
- R2R：不存在任何能修改 `account_mapping`、持股資料或把期間由 locked 改回的函式；期間鎖定後，所有寫入該期間的操作被拒；整批過帳在中途失敗時無任何分錄殘留。
- R2R：期間資料產生器的輸出自洽（試算表平、子帳等於統制科目、關係人相符），且附有預期答案。
- 唯讀連線無法寫入。
- 每個客戶端事件都有完整的 `source` 與一筆對應的 `external_input` 證據；缺少必填欄位被拒；同一 `transaction_id` 重送不產生第二筆事件。
