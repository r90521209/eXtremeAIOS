# 00 架構總覽

本文件說明這個儲存庫要建什麼、由哪些元件組成、元件之間誰可以對誰做什麼，以及它與《XXX AI Digital Company Master Architecture》九層架構的對應。

## 1. 目標

用 Claude Code 上的多個代理自動執行企業的核心業務流程，全程受控、可稽核。垂直切片 MVP 有三個已完成規劃的候選流程，先做哪一個由需求方決定：

| 候選 | 範圍 | 規格 |
|---|---|---|
| O2C 接單至收款 | 客戶詢問 → 營收報告，14 步 | `02-o2c-process.md` |
| P2P 採購至付款 | 請購 → 銀行對帳，15 步 | `13-p2p-process.md` |
| R2R 記帳至財報 | 原始交易 → 財務報導，15 步；一個案件是一次期間結帳 | `14-r2r-process.md` |

三者共用本文件描述的全部元件。以下的圖與說明以 O2C 的代理為例，其他流程只是換一組流程定義與代理。架構要達成的是：

- **可模組化增刪**：新增流程、代理、核准點、連接器都只改設定檔與新增檔案，不改既有元件。
- **可抽換外部系統**：工單系統（目前 Jira）與 ERP（目前模擬）都躲在標準契約後面。
- **可交接**：所有決策寫成檔案，任何模型或工程師讀完 `HANDOFF.md` 即可接手。

MVP 的定位是**給客戶看的產品示範**，但契約、設定、代理定義與控制機制都按「之後直接賣」來設計。示範與正式環境之間的差距列在 `11-production-gap.md`。

## 2. 一張圖

```mermaid
flowchart TB
  subgraph Human["人"]
    OPS["營運人員／主管"]
  end

  subgraph WT["工單系統（流程狀態唯一真實來源）"]
    JIRA["Jira 或其他<br/>案件・步驟・核准・例外"]
  end

  DISP["派工程式 Dispatcher<br/>偵測變化 → 啟動一次執行"]

  subgraph CC["Claude Code 執行一次（無記憶）"]
    ORCH["主代理 o2c-orchestrator<br/>讀狀態・決定下一步・派工"]
    SUB["角色子代理 ×6<br/>業務・授信・供應・開票・收款・會計"]
    VER["獨立驗證代理<br/>assurance-verifier"]
    HOOK["Hooks（確定性守衛）<br/>身分綁定・權限・追蹤"]
  end

  subgraph SVC["AIOS 服務（MCP 伺服器）"]
    TR["tracker<br/>標準工單介面"]
    GW["gateway<br/>動作閘道：模擬・政策・核准・執行・驗證"]
    ERPR["erp<br/>唯讀查詢"]
    EV["evidence<br/>雜湊鏈證據"]
  end

  subgraph EXT["企業系統"]
    ERP["ERP（MVP：模擬）"]
  end

  CFG["設定檔<br/>流程・動作・政策・核准・自主等級・代理名冊"]

  OPS -- 開案・核准・處理例外 --> JIRA
  JIRA <--> TR
  DISP -- 輪詢 --> TR
  DISP -- 輪詢事件 --> ERPR
  DISP -- "claude -p --agent" --> ORCH
  ORCH -- 派工 --> SUB
  ORCH -- 派工 --> VER
  SUB --> TR
  SUB --> ERPR
  SUB -- 唯一寫入路徑 --> GW
  GW -- 寫入 --> ERP
  ERPR -- 讀取 --> ERP
  GW -- 建立核准單 --> TR
  GW --> EV
  TR --> EV
  HOOK --> EV
  HOOK -. 攔截每一次工具呼叫 .- SUB
  CFG -.-> GW
  CFG -.-> TR
  CFG -.-> ORCH
```

## 3. 六個設計決定（其餘細節都由此推導）

| # | 決定 | 原因 |
|---|---|---|
| 1 | **代理沒有記憶，狀態全在工單系統** | 一筆 O2C 可能跨數週。每次執行都從工單系統重新讀取狀態，執行中斷、換模型、重啟都不影響正確性。 |
| 2 | **代理不能直接寫 ERP，只能透過動作閘道** | 「模擬 ≠ 核准 ≠ 執行」必須由程式強制，不能靠提示詞。閘道是三態分離唯一的落點。 |
| 3 | **規則在設定檔，不在提示詞** | 核准開關、金額門檻、誰能做什麼，都是資料。改規則不需要改代理，也不會因為模型不同而行為漂移。 |
| 4 | **代理只認標準語彙，不認 Jira** | 代理呼叫的是 `tracker` 的標準工具。Jira 的狀態名稱與欄位只存在於一份對應表。 |
| 5 | **兩層獨立強制** | Claude Code 的 hooks 攔一次，服務端再驗一次。任一層單獨失效，另一層仍擋得住。 |
| 6 | **證據由系統寫，不由代理自述** | 每次工具呼叫、每次狀態變更、每次核准都由 hooks 與服務自動記錄並串成雜湊鏈。代理只補充「為什麼」。 |

## 4. 元件與職責邊界

| 元件 | 位置 | 職責 | 不做的事 |
|---|---|---|---|
| 流程定義 | `config/processes/<流程>/` | 步驟的依賴圖、每步角色、可用動作、等待事件、完成條件 | 不含任何租戶數值 |
| 動作目錄 | `config/processes/<流程>/actions.yaml` | 每個會改變外部狀態的動作：必要欄位、不變條件、補償、驗證 | — |
| 租戶政策 | `config/tenants/<id>/policy/` | 核准開關、自主等級、業務規則數值 | 不含流程結構 |
| 代理名冊 | `config/agents/roster.yaml` | 每個代理的身分、角色、可請求的動作 | — |
| 主代理 | `.claude/agents/<流程>-orchestrator.md` | 讀案件狀態、開下一步工單、派工、結案 | 不做任何步驟的實際工作 |
| 角色子代理 | `.claude/agents/<流程>-*.md` | 一次執行一個步驟 | 不決定核准、不處理別的角色的步驟 |
| 獨立驗證代理 | `.claude/agents/assurance-verifier.md` | 從原始單據重算並判定通過與否 | 不修正、不建議繞過 |
| Hooks | `.claude/hooks/` | 身分綁定、名冊檢查、執行期封鎖、追蹤 | 不含業務邏輯 |
| tracker 服務 | `services/aios/servers/tracker`（待實作） | 標準工單介面、狀態轉移規則、樂觀鎖 | — |
| gateway 服務 | `services/aios/servers/gateway`（待實作） | 控制鏈全程 | 不做業務判斷 |
| erp 服務 | `services/aios/servers/erp`（待實作） | 唯讀查詢 | 無任何寫入工具 |
| evidence 服務 | `services/aios/servers/evidence`（待實作） | 雜湊鏈、完整性檢查 | 無修改或刪除 |
| 派工程式 | `services/aios/dispatcher`（待實作） | 偵測變化、每案一鎖、啟動執行、紀錄成本 | 不含流程邏輯 |
| 保證執行器 | `services/aios/assurance`（待實作） | 跑情境、判定結果、產出認證報告 | — |
| 營運總覽頁 | `services/aios/console`（待實作） | 以「案件 × 步驟」矩陣顯示所有進行中案件的進度、待處理事項、系統健康狀態 | 唯讀；不提供核准或任何寫入 |

## 5. 與 Master Architecture 九層的對應

| 層 | Master Architecture | 本 MVP 的實作 | 文件 |
|---|---|---|---|
| L8 | Executive Intelligence | 不在 MVP。營收報告步驟產出的案件摘要是未來的資料來源。 | — |
| L7 | Autonomy | `policy/autonomy.yaml`：每個動作一個等級，等級是核准開關的上限；只會自動降級。 | 05 |
| L6 | Assurance | 情境測試、獨立驗證代理、機器可判讀的認證門檻。 | 05 |
| L5 | Control Tower | 動作閘道 + hooks + 核准工單 + 證據。 | 04 |
| L4 | Operating Factory | 流程定義、動作目錄、擴充指南：把一個業務流程變成設定檔的方法。 | 02、09 |
| L3 | Agent Organization | 名冊、角色、主從關係、派工規則。 | 03 |
| L2 | Digital Model | 案件事實結構、業務規則、動作的不變條件。 | 02 |
| L1 | Integration | 兩個埠（工單、ERP）與轉接器。 | 07 |
| L0 | Infrastructure | 每租戶一個獨立執行環境；本機或單一主機。 | 06 |
| 左軌 | Security & Zero Trust | 最小權限工具清單、身分綁定、執行期封鎖、機密不入庫。 | 06 |
| 右軌 | AI Governance | 人工核准、證據鏈、設定變更留痕、版本固定。 | 04、05、10 |

## 6. 目錄結構

```
x3-aios/
├── README.md              入口
├── HANDOFF.md             交接指引（接手的模型先讀這份）
├── CLAUDE.md              Claude Code 每次啟動都會載入的規則
├── .mcp.json              四個 MCP 伺服器
├── .claude/
│   ├── settings.json      hooks 與基本權限
│   ├── agents/            每個流程一個主代理與一組角色代理；共用的驗證代理
│   ├── skills/            步驟協定（共用）、各流程的作業手冊
│   └── hooks/             守衛與追蹤（可直接執行）
├── config/
│   ├── platform.yaml      平台層設定
│   ├── agents/roster.yaml 代理名冊
│   ├── processes/o2c/     O2C：流程、動作、事實結構
│   ├── processes/p2p/     P2P：流程、動作、事實結構
│   ├── processes/r2r/     R2R：流程、動作、事實結構
│   ├── tenants/<id>/      租戶：政策、轉接器、種子資料
│   ├── runtime/           派工設定、執行期權限、結果結構
│   └── schemas/           設定檔的結構定義
├── contracts/             四個 MCP 伺服器的工具契約
├── assurance/             測試情境、認證門檻、紅隊指令
├── scripts/               validate_config.py
├── services/              服務程式（依 backlog 實作）
├── docs/                  本系列文件、元件規格、決策紀錄
└── backlog/               啟動任務清單與進度
```
