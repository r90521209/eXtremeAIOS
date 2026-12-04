# 09 擴充指南

每一種擴充都是「加檔案、改設定、跑驗證、跑保證」。如果某個擴充需要修改閘道、tracker 共用層、派工程式或 hooks 的程式，那表示它超出了框架原本的設計，請先依第 9 節寫規格。

所有擴充的共同收尾：

```bash
python3 scripts/validate_config.py        # 必須 0 錯誤
python3 -m aios.assurance run --all       # 依 05 第 6 節決定重跑範圍
```

## 1. 切換或調整一個核准點

改 `config/tenants/<id>/policy/approvals.yaml` 中該動作的 `mode` 或 `when`。

- 新模式必須在該動作自主等級允許的範圍內。
- 更新 `policy_version`。
- 以設定變更工具提交（會寫 `config_change` 證據），重啟閘道。

操作細節在 `10-operations-runbook.md`。

## 2. 調整業務規則數值

改 `policy/business-rules.yaml`（門檻、付款條件、催收時程）。流程的略過條件以 `value_from` 引用這裡的數值，改一處即可。核准點的 `when` 條件中的門檻則寫在 `approvals.yaml`，兩者若描述同一件事（例如折扣上限）要一併修改。

## 3. 新增一個動作

例：新增「發出折讓單」`credit_note.issue`。

| 步驟 | 檔案 |
|---|---|
| 定義動作：欄位、衍生事實、不變條件、ERP 操作、補償、驗證 | `config/processes/<p>/actions.yaml` |
| 把動作加到某個步驟的 `actions` | `config/processes/<p>/process.yaml` |
| 授予某個代理 | `config/agents/roster.yaml` |
| 每個租戶加核准點 | `policy/approvals.yaml` |
| 每個租戶加自主等級（新動作從 L2 開始） | `policy/autonomy.yaml` |
| 在作業手冊說明何時使用 | `.claude/skills/<p>-playbook/SKILL.md` |
| 實作 ERP 轉接器的寫入、補償、預覽方法 | `services/aios/adapters/erp/` |
| 在閘道註冊衍生事實與不變條件的計算函式 | `services/aios/gateway/actions/` |
| 加至少一個情境 | `assurance/scenarios.yaml` |

閘道的核心流程不用改：它依動作目錄驅動，每個動作只需要提供三個函式（算衍生事實、檢查不變條件、驗證）。

## 4. 新增一個代理，或重新分配角色

例：把 `o2c-fulfillment` 拆成倉儲與生產兩個代理。

1. 在 `roster.yaml` 新增代理項目（`id`、`role`、`actions`），調整原代理的動作。
2. 新增 `.claude/agents/<id>.md`。複製最接近的現有代理檔修改。`tools` 必填。
3. 把流程中相關步驟的 `role` 改成新角色。一個角色只能由一個代理持有。
4. 在主代理的 `tools: Agent(...)` 與名冊的 `may_spawn` 加上新代理。
5. 在 `config/runtime/settings.runtime.json` 的允許清單加上 `Agent(<id>)`。

移除代理是反向操作。驗證腳本會檢查名冊、代理檔、流程角色、主代理派工名單四者一致。

## 5. 新增一個流程

P2P 與 R2R 都是依本節加入的，可作為實例對照（`13-p2p-process.md` 第 8 節列出實際動到的每個檔案）。R2R 示範了「案件不是一筆交易」的情形：以期間為案件、由行事曆開案、一個步驟內重複多次動作。以下以 `p2p` 為例說明步驟。

1. **建目錄** `config/processes/p2p/`，寫三個檔：
   - `process.yaml`：步驟、依賴、角色、動作、等待事件、完成條件、例外類型
   - `actions.yaml`：動作目錄
   - `facts.schema.yaml`：案件事實結構
2. **在 `config/platform.yaml` 的 `processes` 登記。**
3. **代理**：在名冊新增一個主代理（`p2p-orchestrator`）與角色代理，並建立代理檔。主代理檔可複製 `o2c-orchestrator.md`，只改流程路徑與派工名單；其迴圈邏輯與流程無關。
4. **技能**：新增 `.claude/skills/p2p-playbook/SKILL.md`。`step-protocol` 直接沿用。
5. **政策**：每個租戶為新動作加核准點與自主等級。
6. **轉接器**：ERP 轉接器實作新的讀取與寫入操作；`erp` 契約加新的唯讀工具。
7. **工單**：Jira 對應表通常不用改（項目類型與狀態是共用的）。可另開一個專案或用同一個專案加標籤區分。
8. **派工**：在 `dispatcher.yaml` 加上「流程 → 主代理」的對應。派工程式依案件的 `process_id` 選擇主代理。
9. **保證**：新增 `assurance/scenarios.p2p.yaml` 與 `assurance/certification.p2p.yaml`，至少涵蓋正常路徑、每個核准點、每種例外、紅隊。驗證腳本要求每個已登記的流程都有情境檔。
10. **總覽頁**：在 `config/runtime/console.yaml` 加步驟標籤與案件欄位。
11. **人員角色**：流程需要的新角色加到每個租戶的 `tenant.yaml` 與工單對應表的群組。
12. **文件**：新增一份流程規格（比照 `02`、`13`）。

設計新流程時的檢查清單：

- [ ] 每個會改變外部狀態的操作都是一個動作，沒有例外
- [ ] 金額與數量由閘道計算，不由代理提供
- [ ] 每個動作有不變條件，至少包含「防重複」
- [ ] 不可逆的動作已標示，其核准點預設為必須人工
- [ ] 無論如何都要人決定的動作設了 `autonomy_cap`
- [ ] 同一人不該兼任的職務（提案與授權、下單與驗收）分屬不同代理，並以 `separation_of_duties` 宣告
- [ ] 主檔資料（收款帳號、信用額度、價目表）沒有任何動作可以修改
- [ ] 會等很久的步驟定義了 `waits_for` 與逾時
- [ ] 每個步驟的完成條件可以用 ERP 的資料檢查
- [ ] 金額一旦錯就會擴散的步驟設為獨立驗證
- [ ] 外部文字會進入的欄位已標示為不可信

## 6. 新增一個租戶

1. 複製 `config/tenants/demo-tw-mfg/` 為 `config/tenants/<new-id>/`。
2. 改 `tenant.yaml`：代號、名稱、地區、轉接器、人員角色。正式客戶的 `environment` 設為 `production`。
3. 改 `policy/` 下三個檔。正式租戶的自主等級不能用 `demo_seed`，全部從 L2 開始，核准點全部 `required`。
4. 改轉接器設定；執行工單系統的建置步驟（`specs/jira-bootstrap.md`）。
5. 建立獨立的作業系統使用者、資料目錄、環境變數檔與派工程式服務（`06` 第 1 節）。
6. 以該租戶執行驗證與全部保證情境。

## 7. 換工單系統

1. 在 `services/aios/adapters/tracker/` 新增轉接器，實作 `07` 第 2 節的介面。
2. 新增對應表 `config/tenants/<id>/adapters/work-tracker.<kind>.yaml`。
3. 在 `config/platform.yaml` 的 `ports.work_tracker.adapters` 登記。
4. 在 `scripts/validate_config.py` 加上該對應表的完整性檢查（比照 Jira 的寫法）。
5. 執行轉接器的一致性測試（所有轉接器共用同一套，見 `specs/tracker-service.md`）。
6. 改 `tenant.yaml` 的 `adapters.work_tracker`，重跑保證情境。

## 8. 換 ERP

見 `07` 第 3 節。

## 9. 需要新開發時：先寫規格

超出以上範圍的需求（新的服務、新的控制機制、新的埠、管理介面），不要直接動手。用 `docs/specs/_template.md` 寫一份規格，內容包含目的、介面、與現有契約的關係、對控制與證據的影響、驗收條件，放進 `docs/specs/`，並在 `backlog/BACKLOG.md` 加任務。這樣開發可以另外進行，交給任何模型或工程師，而不會破壞現有的保證。

判斷是否需要寫規格的問題：

- 它會讓代理多出一條改變外部狀態的路徑嗎？
- 它會改變誰能核准什麼嗎？
- 它會讓某些操作不留證據嗎？
- 它會讓租戶之間共用任何資料或程序嗎？

任何一題答「是」，就必須寫規格並重跑全部保證情境。
