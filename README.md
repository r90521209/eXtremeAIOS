# X3 AI 營運作業系統：垂直切片 MVP

用 Claude Code 上的多個代理自動執行企業的核心業務流程，全程受控、可稽核。這是《XXX AI Digital Company Master Architecture》的第一個可執行切片，採「水平地基＋垂直切片」的方式推進。

已完成規劃的候選流程有三個，共用同一套地基與控制機制，先做哪一個尚待決定：

| 流程 | 範圍 | 規格 |
|---|---|---|
| O2C 接單至收款 | 客戶詢問 → 營收報告，14 步 | [`docs/02-o2c-process.md`](docs/02-o2c-process.md) |
| P2P 採購至付款 | 請購 → 銀行對帳，15 步 | [`docs/13-p2p-process.md`](docs/13-p2p-process.md) |
| R2R 記帳至財報 | 原始交易 → 財務報導，15 步 | [`docs/14-r2r-process.md`](docs/14-r2r-process.md) |

> 示範租戶「曜昇精密」及其客戶、產品、金額皆為虛構。

## 現況

設計、設定、代理定義與守衛已完成；服務程式依 `backlog/BACKLOG.md` 實作中。詳見 `HANDOFF.md` 第 2 節；任務進度在 Jira 專案 XAIOS。

開發透過 SDLC 框架進行；開發工作階段以 `/sdlc-start` 啟動，任務進度見 Jira 專案 XAIOS。

## 從哪裡開始

| 你是 | 先讀 |
|---|---|
| 接手開發的模型或工程師 | [`HANDOFF.md`](HANDOFF.md) |
| 想了解架構的人 | [`docs/00-overview.md`](docs/00-overview.md) |
| 營運人員 | [`docs/10-operations-runbook.md`](docs/10-operations-runbook.md) |
| 要對客戶說明的人 | [`docs/11-production-gap.md`](docs/11-production-gap.md) 第 4 節 |
| 要新增流程、代理、核准點或換系統的人 | [`docs/09-extension-guide.md`](docs/09-extension-guide.md) |

## 文件

| 編號 | 主題 |
|---|---|
| [00](docs/00-overview.md) | 架構總覽、元件邊界、與九層架構的對應 |
| [01](docs/01-glossary.md) | 名詞表 |
| [02](docs/02-o2c-process.md) | O2C 流程規格：14 步、動作、狀態機、例外 |
| [03](docs/03-agents.md) | 代理編制與職責 |
| [04](docs/04-control-tower.md) | 控制塔：動作閘道、核准點、兩層強制、證據 |
| [05](docs/05-assurance-autonomy.md) | 保證情境與自主等級 |
| [06](docs/06-foundation.md) | 水平地基：租戶、身分、安全、證據、可觀測性 |
| [07](docs/07-integration.md) | 整合：埠、轉接器、契約；換工單系統與 ERP |
| [08](docs/08-runtime.md) | 執行方式：Claude Code、派工程式、無人值守 |
| [09](docs/09-extension-guide.md) | 擴充指南 |
| [10](docs/10-operations-runbook.md) | 營運手冊 |
| [11](docs/11-production-gap.md) | 從示範到正式銷售還差什麼 |
| [13](docs/13-p2p-process.md) | P2P 流程規格、付款控制、與 O2C 的比較 |
| [14](docs/14-r2r-process.md) | R2R 流程規格、結帳控制、三個流程的比較 |
| [決策紀錄](docs/decisions.md) | 每個設計決定的原因與替代方案 |
| [元件規格](docs/specs/) | 各服務的實作規格、營運總覽頁的規格與畫面示意、新需求的規格範本 |

## 三條鐵則

1. **模擬 ≠ 核准 ≠ 執行。** 三者是不同的狀態，由程式強制。
2. **代理不能提高自己的權限。** 不能核准、不能改政策、不能升級自主等級、不能改證據。
3. **流程狀態只在工單系統。** 代理沒有記憶，任何元件重啟後都能從工單系統與 ERP 恢復。

## 快速檢查

**Windows 前置條件。** hook、MCP 伺服器與指令一律以 `python3` 啟動，Windows 上需先完成：

1. 在「設定 → 應用程式 → 進階應用程式設定 → 應用程式執行別名」關閉 `python.exe` 與 `python3.exe` 兩個 App Execution Alias（否則會啟動 Microsoft Store 的替身，只印出「Python was not found」）。
2. 在 PATH 上的 Python 安裝目錄放一個真正的 `python3.exe`（例如 `python.exe` 的複本）。
3. 安裝 Git Bash：Claude Code 的 hook 指令透過它執行。

`scripts/identity_check.py` 每次啟動都會檢查 `python3` 是不是 3.11 以上的真正直譯器；守衛 hook 無法啟動時會一律拒絕工具呼叫。

**啟動規則（Linux 與 Windows）。** 啟動 Claude Code 與派工程式之前，先啟用虛擬環境，或把它的執行檔目錄（Linux 為 `.venv/bin`，Windows 為 `.venv\Scripts`）放到 PATH 最前面。原因：`.mcp.json` 與 hook 都以 `python3` 啟動，用哪一個直譯器由啟動程序的 PATH 決定；依賴套件裝在虛擬環境裡，PATH 沒指到它，MCP 伺服器就起不來。

依序執行：建立虛擬環境、啟用、安裝依賴、啟動 Claude Code。

Linux：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
claude
```

Windows（PowerShell）：

```powershell
python3 -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
claude
```

Windows（Git Bash）：

```bash
python3 -m venv .venv
source .venv/Scripts/activate
pip install -r requirements.txt
claude
```

**確認 `python3` 來自虛擬環境。** 啟用之後、啟動 Claude Code 之前執行，輸出的路徑必須位於虛擬環境目錄內：

```bash
python3 -c "import sys; print(sys.executable)"
```

Windows 的虛擬環境不一定有 `python3.exe`；沒有時，`python3` 會無聲解析到系統直譯器，不會有任何錯誤訊息。補救：把 `.venv\Scripts` 裡的 `python.exe` 複製為 `python3.exe`，再執行一次上面的確認指令。

檢查設定（虛擬環境啟用中）：

```bash
python3 scripts/validate_config.py
```

應顯示 0 個錯誤。在 Jira 專案建置完成前，會有一個關於欄位代號未填的警告。
