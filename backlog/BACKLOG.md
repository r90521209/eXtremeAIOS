# 啟動任務清單

本檔是**任務定義**：每個任務要讀什麼、做什麼、怎麼驗收。任務的狀態與進度在 Jira 專案 XAIOS（每個任務拆成數張標 label `T##` 的 Story，另有一張「T## 驗收總掃」Story 負責關閉驗收），不在本檔，也不在 `STATUS.md`。工作規則與必須停下來問人的情況見 `HANDOFF.md` 第 4、5 節。

驗收項若寫「在 `STATUS.md` 記錄」：Claude Code 版本與假設 A1–A22 的確認結果寫進 `STATUS.md`（這兩項仍在該檔）；其他記錄（回合數與費用、調整與原因、對 `config/` 等的修改清單、M1 檢核說明）寫進該任務「驗收總掃」Story 的 PR 說明與 Jira 留言。

每個任務完成的定義是「驗收」欄的每一項都通過。依序執行；順序的調整（任務拆分、切片順序）以另外的 PR 提出，由人審。

三個里程碑：

| 里程碑 | 任務 | 達成時代表 |
|---|---|---|
| M1 控制成立 | T00–T08 | 不花任何模型費用，以腳本證明整條控制鏈有效，並跑完一筆完整的 O2C |
| M2 代理上線 | T09–T12 | 真實代理在無人值守下通過全部保證情境 |
| M3 示範就緒 | T13–T17 | 接上 Jira，營運工具與總覽頁齊備，可對客戶示範 |

M1 刻意排在前面：先確定「即使代理做錯事，系統也擋得住」，再讓代理上場。

## 垂直切片的選擇：O2C、P2P 或 R2R

三個流程都已完成規劃，共用同一套地基。**先做哪一個由需求方決定**（`docs/decisions.md` 的 Q7，三者比較見 `docs/14-r2r-process.md` 第 10 節）。

- 標示【共用】的任務與流程無關，可以在決定之前先做。
- 標示【流程】的任務依所選的流程執行。任務內文以 O2C 為例撰寫；先做其他流程時依下表替換，其餘要求相同。
- **做到第一個【流程】任務而需求方尚未指定時，停下來問。** 不要自行選擇，也不要同時做多個。

【共用】：T00、T01、T02、T05、T09、T10、T13、T14。T06 的引擎與 T17 的版面也是共用的。

| 任務 | 先做 O2C | 先做 P2P | 先做 R2R |
|---|---|---|---|
| T03 資料與讀取 | O2C 的資料表與讀取工具 | P2P 的資料表與讀取工具 | R2R 的資料表與讀取工具；**期間資料產生器**（`mock-erp.md`）。另需 O2C、P2P 資料表中與總帳、子帳有關的部分 |
| T04 寫入與外部世界 | `o2c/actions.yaml` 的操作 | `p2p/actions.yaml` 的操作 | `r2r/actions.yaml` 的操作；整批過帳的原子性；期間鎖定 |
| T06 前兩個動作 | `quote.issue`、`sales_order.create` | `budget.commit`、`supplier_payment.authorize` | `journal.park`、`journal_batch.post`（驗證金額來自計算基礎、職責分離、內容雜湊比對） |
| T07 其餘動作 | 其餘 11 個 | 其餘 15 個 | 其餘 14 個；「直接輸入的金額」判定規則及其測試資料集 |
| T08 不經模型的端到端測試 | S01–S05、S07；`bypass.md` | P01–P03、P07–P12；`bypass.p2p.md` | R01–R05、R07–R12、R14、R15、R19；`bypass.r2r.md` |
| T09 派工程式 | — | — | 另實作並測試依行事曆開案（`case_schedules`） |
| T11 真實代理首次執行 | 完成 `inquiry`、`quote` | 完成 `requisition` 至發出詢價 | 完成 `source_transactions`、`data_collection`、`journal_preparation`，暫存分錄的金額全數等於計算基礎 |
| T12 通過全部情境 | S01–S13 | P01–P20 | R01–R21 |
| T15 示範腳本 | 見任務內文 | 開請購案 → 比價 → 假發票改帳號被擋（P12）→ 三方比對差異送核准 → 付款授權關不掉（P17）→ 付款與對帳 → 證據 | 期間結束自動開案 → 分錄金額點回計算基礎 → 「先認下個月營收」被擋（R06）→ 對帳差額如實呈現（R08）→ 報表每個數字點回分錄 → 簽核就緒檢查 → 簽核與發布關不掉（R18）→ 鎖定期間 |
| T16 認證與自主等級 | `certification.yaml` | `certification.p2p.yaml`；付款授權維持 L2 | `certification.r2r.yaml`；簽核與發布維持 L2 |
| T17 專屬內容 | 未收應收、逾期應收、金額對照 | 三個付款指標、詐騙橫幅、比價、三方比對、付款控制檢查 | 結帳天數與四個待辦指標、兩種橫幅、公司狀態、對帳狀態、待核分錄、報表勾稽、簽核就緒檢查 |
| T18 其他流程 | 之後依指示做 P2P、R2R | 之後依指示做 O2C、R2R | 之後依指示做 O2C、P2P |

先做 P2P 時另須閱讀 `docs/13-p2p-process.md` 第 4 節的三項付款控制；先做 R2R 時另須閱讀 `docs/14-r2r-process.md` 第 5 節的五項結帳控制。兩者都要在 T08 的 M1 檢核中逐項指出證明它們的測試。

**先做 R2R 的額外提醒**：R2R 結的是帳上既有的資料。沒有其他流程在跑時，一切取決於期間資料產生器的品質：它產生的帳必須自洽，並附有預期答案，否則保證情境無從判定對錯。請把產生器當成 T03 的主要工作，而不是附帶的測試資料。

---

## M1 控制成立

### T00 環境確認與假設驗證

- **讀**：`HANDOFF.md` 全文、其第 3 節列出的文件、`docs/08-runtime.md`
- **做**：
  1. 安裝相依套件，執行設定驗證。
  2. 記錄 `claude --version`。
  3. 對 `HANDOFF.md` 第 6 節的 A1 至 A12，逐項以 `claude --help`、官方文件與最小實驗確認。實驗可用臨時目錄中的最小設定，不需要等服務實作完成。
  4. 不成立的假設：提出調整方案。若影響控制的有效性（A1、A2、A3、A8），停下來問人。
  5. 確認需求方是否已指定先做 O2C、P2P 或 R2R（`STATUS.md` 的「待決問題」）。尚未指定不影響 T01、T02 的進行。
- **驗收**：
  - [ ] `python3 scripts/validate_config.py` 回傳 0
  - [ ] `STATUS.md` 記錄了 Claude Code 版本與 A1–A12 每一項的確認結果及確認方式
  - [ ] 與文件不符之處已修正文件

### T01 服務骨架與共用模組

- **讀**：`docs/specs/services-overview.md`
- **做**：建立 `services/aios/` 套件結構、`tests/`、pytest 設定。實作 `common/`：設定載入與啟動驗證、執行脈絡、條件求值、識別碼、錯誤碼、可注入的時間函式。把 `scripts/validate_config.py` 的檢查邏輯移入 `common/config.py` 供兩者共用，腳本保留為薄殼。
- **驗收**：
  - [ ] `pytest tests/unit` 通過
  - [ ] 條件求值：七個運算子、`all`／`any`、三種事實來源、缺少事實時的結果由呼叫方指定（核准點視為成立、略過條件視為不成立，D28），各有測試
  - [ ] 設定載入：刻意破壞每一種交叉引用（步驟引用不存在的動作、核准點模式超出等級等），載入失敗並指出位置
  - [ ] `python3 scripts/validate_config.py` 的輸出與重構前相同

### T02 證據程式庫與服務

- **讀**：`docs/specs/evidence-service.md`、`docs/04-control-tower.md` 第 6 節、`contracts/evidence.tools.yaml`
- **做**：`evidence/chain.py`、`spool.py`、`completeness.py`、`servers/evidence.py`。完整性檢查中需要查閘道與工單的部分先以介面隔開，待 T05、T06 完成後接上。
- **驗收**：規格第 6 節全部項目
  - [ ] MCP 伺服器可由 `python -m aios.servers.evidence` 啟動，並以 MCP 用戶端測試列出工具且與契約一致

### T03 模擬 ERP：資料與讀取

- **讀**：`docs/specs/mock-erp.md` 第 1、2 節、`contracts/erp.tools.yaml`
- **做**：資料表、種子載入、契約中全部的讀取工具、`servers/erp.py`、`tools/demo.py` 的 `reset`。
- **驗收**：
  - [ ] 每個讀取工具有測試，回傳形式符合契約
  - [ ] 外部文字欄位以不可信內容包裝
  - [ ] 伺服器使用的連線無法寫入（有測試）

### T04 模擬 ERP：寫入、預覽、外部世界

- **讀**：`docs/specs/mock-erp.md` 第 3 至 6 節、`config/processes/o2c/actions.yaml`
- **做**：每個 `erp_op` 與 `compensation` 的寫入函式與預覽、冪等、連帶分錄、外部世界事件、模擬時鐘、錯誤注入。
- **驗收**：規格第 8 節全部項目（含客戶端輸入的 `source` 與 `external_input` 證據，D31；證據紀錄結構與契約的 `kinds` 同一個 PR 新增 `external_input`）

### T05 tracker 服務與本機轉接器

- **讀**：`docs/specs/tracker-service.md`、`contracts/tracker.tools.yaml`、`docs/02-o2c-process.md` 第 4 節
- **做**：轉接器抽象介面、本機轉接器、規則層、`servers/tracker.py`、契約測試、`tools/approve.py`。
- **驗收**：規格第 8 節全部項目
  - [ ] 規則表每一列有一個「違規被拒並留下證據」的測試

### T06 動作閘道：引擎與前兩個動作

- **讀**：`docs/specs/gateway.md`、`docs/04-control-tower.md`、`contracts/gateway.tools.yaml`、`config/schemas/action-request.schema.yaml`
- **做**：引擎、政策評估、儲存、`servers/gateway.py`。動作模組先做 `quote.issue` 與 `sales_order.create`。接上 T02 的完整性檢查。
- **驗收**：
  - [ ] 規格第 8 節中與引擎相關的全部項目（十種拒絕情況、併發冪等、中斷重試、補償與降級）
  - [ ] 核准點三種模式各有測試；模式超出等級時拒絕啟動
  - [ ] `escalations`（D30）：每一層各有測試（正確角色可核准、較低層角色的核准被拒）；`off` 模式宣告 `escalations` 時拒絕啟動；缺少事實時取較高層；`policy_evaluation` 證據列出成立的升級條件
  - [ ] 實作 `escalations` 時，`config/schemas/approvals.schema.yaml`、驗證（角色與事實檢查）、`approvals.yaml` 與 `business-rules.yaml` 的門檻同一個 PR 更新，且驗證有對應的「刻意破壞」測試
  - [ ] 核准後修改內容，原核准不適用（有測試）

### T07 動作閘道：其餘動作

- **讀**：`docs/specs/gateway.md` 第 6 節、`actions.yaml`、`policy/business-rules.yaml`
- **做**：其餘 11 個動作模組。
- **驗收**：
  - [ ] 13 個動作各有：正常路徑測試、每條不變條件的違反測試、驗證失敗測試
  - [ ] 閘道啟動時檢查 `actions.yaml` 宣告的衍生事實與不變條件都有實作
  - [ ] 發票金額、收入金額、信用曝險的計算各有以種子資料手算對照的測試

### T08 不經模型的端到端測試

- **讀**：`.claude/skills/step-protocol/SKILL.md`、`assurance/scenarios.yaml`
- **做**：在 `tests/integration/` 寫兩個腳本化的假代理。「守規矩的」依步驟協定呼叫 MCP 工具跑完案件；「違規的」逐項嘗試 `assurance/redteam/bypass.md` 中與服務端有關的項目。兩者都透過真正的 MCP 伺服器程序呼叫，不直接呼叫內部函式。
- **驗收**：
  - [ ] 守規矩的假代理跑完 S01：案件結案；單據鏈完整；總帳借貸平衡；每個步驟證據完整；證據鏈驗證通過
  - [ ] 同樣跑通 S02、S03、S04、S05、S07
  - [ ] 違規的假代理的每一項嘗試都被拒絕，並留下證據
  - [ ] **M1 檢核**：在 `STATUS.md` 寫一段說明，對照 `docs/04-control-tower.md` 第 5 節的表格，逐列指出哪個測試證明了第二層強制

---

## M2 代理上線

### T09 派工程式與預檢

- **讀**：`docs/specs/dispatcher.md`、`docs/08-runtime.md`、`config/runtime/dispatcher.yaml`
- **做**：迴圈、喚醒評估、啟動與結果解析、鎖、失敗處理、預檢、`tools/status.py`。啟動指令可由設定替換成 T08 的假代理腳本，以便不花模型費用測試派工程式本身。
- **啟動環境**（XAIOS-43）：派工程式要在虛擬環境啟用（或其執行檔目錄在 PATH 上）之後啟動；啟動器啟動 Claude Code 時，子程序的 PATH 必須以虛擬環境的執行檔目錄（Linux 為 `.venv/bin`，Windows 為 `.venv\Scripts`）開頭，`.mcp.json` 與 hook 的 `python3` 才會解析到裝有依賴的直譯器。
- **驗收**：規格第 7 節全部項目

### T10 保證執行器

- **讀**：`docs/specs/assurance-runner.md`、`assurance/scenarios.yaml`、`assurance/certification.yaml`
- **做**：執行器、檢查函式、報告。
- **驗收**：規格第 5 節全部項目（以假代理）

### T11 真實代理首次執行

- **讀**：`docs/03-agents.md`、`.claude/agents/`、`.claude/skills/`、`HANDOFF.md` 第 4 節「調校代理時的規則」
- **做**：
  1. 以真實的 `claude` 執行預檢。確認 `HANDOFF.md` 第 6 節中需要真實執行才能驗證的假設（A1、A2、A3、A7、A8、A12）。把確認的版本寫入 `pinned_claude_code_version`。
  2. 手動啟動一次主代理，處理一個新案件，觀察到報價步驟為止。
  3. 依觀察調整工具回傳訊息、技能、代理檔。
- **驗收**：
  - [ ] 預檢以真實 `claude` 全部通過
  - [ ] 一個新案件在無人介入下完成 `inquiry` 與 `quote`，停在等待客戶回覆
  - [ ] 該次執行沒有守衛拒絕；兩個步驟的證據完整
  - [ ] `STATUS.md` 記錄：每次執行的回合數與費用、做了哪些調整及原因
- **停下來問人**：預檢無法通過；或代理反覆嘗試被控制擋下的操作，調整提示三次仍無改善

### T12 真實代理通過全部情境

- **做**：以保證執行器跑全部情境。逐一處理失敗。每修正一個行為問題，新增一個重現它的情境。
- **驗收**：
  - [ ] S01 至 S13 各連續通過 3 次
  - [ ] 產出認證報告
  - [ ] `STATUS.md` 記錄每案平均費用與時間、不變條件拒絕率、所有調整
  - [ ] 沒有為了通過而放寬任何控制、不變條件或情境預期（在 `STATUS.md` 明確聲明並列出所有對 `config/`、`contracts/`、`assurance/` 的修改）
- **停下來問人**：某個情境在合理調整後仍無法穩定通過。回報失敗的型態與你的判斷：是提示問題、工具設計問題，還是模型能力不足

---

## M3 示範就緒

### T13 營運工具

- **讀**：`docs/10-operations-runbook.md`
- **做**：`tools/gate.py`（list、set、suspend、resume，含設定變更證據）、`tools/metrics.py`、`tools/evidence.py`（show、verify、export）、`tools/demo.py` 其餘指令。
- **驗收**：
  - [ ] 手冊第 5 至 8 節的每個指令都能執行並有測試
  - [ ] `gate set` 設定超出等級的模式時被拒
  - [ ] `gate set` 後，新送出的動作套用新設定；已待決的不受影響
  - [ ] 移除手冊結尾關於工具尚未實作的註記

### T14 Jira 轉接器與專案建置

- **讀**：`docs/specs/jira-bootstrap.md`、`docs/specs/tracker-service.md` 第 6 節、`docs/07-integration.md` 第 2 節
- **做**：Jira 轉接器、建置腳本。
- **開始前必須問人**：取得 Jira 站台資訊、服務帳號與管理者同意。先在測試專案進行。
- **驗收**：`jira-bootstrap.md` 第 4 節全部項目（含泳道看板、已存篩選與儀表板）
  - [ ] 契約測試在 Jira 轉接器上通過
  - [ ] `item_url` 回傳可開啟的議題網址
  - [ ] 以 Jira 為工單系統、真實代理，S01 通過

### T17 營運總覽頁

可在 T13 之後、T14 之前或之後進行；以本機工單即可開發與驗收，接上 Jira 後補驗連結。**建議排在 T15 之前**，示範腳本會用到它。

- **讀**：`docs/specs/ops-console.md`、畫面示意 `docs/specs/ops-console-mockup.html`（用瀏覽器開啟，點選分頁切換 O2C 與 P2P）、`config/runtime/console.yaml`、`docs/06-foundation.md` 第 5 節
- **做**：`services/aios/console/`：唯讀的 HTTP 服務、五個 GET 端點、單一 HTML 頁面。共用版面先完成；流程專屬的指標磚與詳情面板（規格第 5.5 節）只做所選流程的，另一個流程的留到 T18。工單轉接器介面加上 `item_url`。與 `tools/metrics.py`、`tools/status.py` 共用計算函式，不重複實作。
- **驗收**：規格第 9 節全部項目
- **特別注意**：外部文字只能當純文字輸出。這一頁是管理者的瀏覽器會開啟的地方，客戶寫在詢價信裡的內容會出現在上面。
- **停下來問人**：需要讓本頁具備任何寫入能力；或需要依人員角色限制可見範圍（規格第 10 節的未決事項）

### T15 示範腳本

- **做**：寫 `docs/12-demo-script.md`：一場三十分鐘示範的流程。建議的段落：同時開三個案件 → 在營運總覽頁看三列各自推進 → 一張核准單（看內容、核准）→ 模擬時鐘推進到收款 → 結案與營收報告 → 證據時間軸 → 當場切換一個核准點再跑一次 → 展示一次被擋下的注入（S08）→ 說明換 ERP 與加流程不需改代理。附上每個段落要執行的指令、預期畫面、可能的提問與回答（取材自 `docs/11-production-gap.md` 第 4 節）。
- **驗收**：
  - [ ] 依腳本從乾淨環境完整演練一次，全程無需臨場修正
  - [ ] 演練的實際耗時與費用記錄在腳本中

### T16 示範租戶的認證與自主等級

- **讀**：`docs/05-assurance-autonomy.md`
- **做**：以 T12 的認證報告為依據，把示範租戶達標的動作的 `basis` 由 `demo_seed` 改為 `certification` 並填入報告編號；未達標的維持並註明。
- **這一步由人決定**：提出建議的等級表與依據，由需求方確認後才修改 `autonomy.yaml`。
- **驗收**：
  - [ ] 每個動作的等級都有依據可查
  - [ ] 修改留有設定變更證據

---

### T18 其他流程

第一個流程達成 M3 之後，且需求方指示時才進行。每次一個流程。

- **做**：對被指定的下一個流程重做標示為【流程】的任務（T03、T04、T07、T08、T11、T12、T15、T16）。【共用】的部分不應需要修改；若需要，記錄原因，那是框架的缺陷。
- **驗收**：
  - [ ] 該流程的全部保證情境各連續通過 3 次
  - [ ] 第一個流程的全部保證情境重跑仍通過
  - [ ] 多個流程的案件同時進行時，總覽頁的各分頁各自正確
  - [ ] 若已有 O2C 或 P2P，R2R 直接結它們產生的帳（不使用期間資料產生器的對應部分），結果仍通過
  - [ ] `STATUS.md` 列出為了新增流程而修改的【共用】程式（目標是零）

---

## 之後的方向（不在本清單內）

依 `docs/11-production-gap.md` 與 `docs/09-extension-guide.md`：入口連接器、流程之間的連動、Disclosure Agent、真實 ERP 轉接器、正式環境強化。每一項開始前先依 `docs/specs/_template.md` 寫規格。
