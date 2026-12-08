# 規格：服務程式總覽

`services/` 下的程式尚未實作。本文件定義技術選擇、目錄結構與共用規則；各元件的細節在同目錄的其他規格。實作順序在 `backlog/BACKLOG.md`。

## 1. 技術選擇

| 項目 | 選擇 | 理由 |
|---|---|---|
| 語言 | Python 3.11 以上 | 與 hooks、驗證腳本一致；MCP 官方 SDK 支援 |
| MCP 伺服器 | 官方 Python SDK（`mcp` 套件，FastMCP 介面），stdio 傳輸 | Claude Code 以子程序啟動，最簡單 |
| 儲存 | SQLite（工單本機版、模擬 ERP、閘道的動作請求）；JSONL（證據、執行紀錄） | 零維運；每租戶一組檔案即是隔離 |
| 設定讀取 | PyYAML + jsonschema | 與驗證腳本共用 |
| 測試 | pytest | — |
| 相依套件 | 列於 `requirements.txt`，鎖定版本 | — |

實作前請以官方文件確認 MCP Python SDK 當時的用法與版本。

## 2. 目錄結構

```
services/
└── aios/
    ├── common/
    │   ├── config.py        讀取 platform、tenant、process、actions、policy、roster；啟動時驗證
    │   ├── context.py       從環境變數取得 tenant、mode、run_id、case_id；提供資料目錄路徑（`AIOS_DATA_DIR`）
    │   ├── conditions.py    條件式求值（all/any、七個運算子）；無 eval
    │   ├── ids.py           ULID、冪等鍵、標準化 JSON
    │   ├── errors.py        標準錯誤碼（與契約一致）
    │   └── clock.py         可注入的時鐘；只有這個檔案讀牆鐘時間
    ├── evidence/
    │   ├── chain.py         附加、雜湊鏈、驗證、檔案鎖
    │   ├── spool.py         把 hooks 的暫存紀錄併入雜湊鏈
    │   └── completeness.py  步驟證據完整性檢查
    ├── adapters/
    │   ├── tracker/         base.py（抽象介面）、local.py、jira.py
    │   └── erp/             base.py、mock/（schema.sql、reads.py、writes.py、world.py）
    ├── tracker/
    │   └── rules.py         狀態機、角色、依賴、略過、完成條件、樂觀鎖
    ├── gateway/
    │   ├── engine.py        控制鏈（啟動檢查、暫停）
    │   ├── policy.py        核准點與自主等級的評估
    │   ├── store.py         動作請求的儲存與狀態機
    │   └── actions/         每個動作一個模組：derive()、check_invariants()、verify()
    ├── servers/
    │   ├── tracker.py       MCP 伺服器進入點（python -m aios.servers.tracker）
    │   ├── erp.py
    │   ├── gateway.py
    │   └── evidence.py
    ├── dispatcher/
    │   ├── main.py          迴圈
    │   ├── wake.py          喚醒規則
    │   ├── launch.py        組指令、啟動、解析結果
    │   └── preflight.py     預檢
    ├── assurance/
    │   ├── runner.py        情境執行
    │   ├── checks.py        expect 的判定函式
    │   └── report.py        認證報告
    └── tools/               命令列工具：gate、status、metrics、evidence、approve、demo
tests/
    ├── unit/
    ├── contract/            轉接器一致性測試（所有轉接器共用）
    └── integration/         不啟動模型的端到端測試（以腳本代替代理呼叫工具）
```

## 3. 所有服務共用的規則

1. **租戶來自環境，不來自參數。** `context.py` 在程序啟動時讀 `AIOS_TENANT`（與 `AIOS_MODE`、`AIOS_RUN_ID`、`AIOS_CASE_ID`、`AIOS_DATA_DIR`），首次讀取後不可變；`AIOS_MODE` 區分大小寫，值不合法時服務拒絕啟動。沒有任何工具接受 `tenant_id` 參數。
2. **啟動時驗證設定。** 每個伺服器啟動時載入並驗證所需的設定檔（比照 `scripts/validate_config.py` 的規則）。不合規就拒絕啟動，並把原因寫到標準錯誤輸出。
3. **錯誤是資料。** 工具失敗時回傳 `{"error": {"code": "...", "message": "...", "retryable": bool}}`，錯誤碼使用契約中列出的名稱。不要讓例外的堆疊直接回給模型。

   四個伺服器共用的通用錯誤碼：`SCHEMA_VIOLATION`（輸入不符契約）、`TIMEOUT`（可重試）、`INTERNAL_ERROR`（未預期的例外，不可重試；訊息只寫「內部錯誤」與錯誤識別碼，堆疊寫到標準錯誤輸出）。其餘錯誤碼只能用該伺服器契約的 `errors` 欄位列出的名稱。`ERROR_CODES` 與 `contracts/*.tools.yaml` 雙向比對，契約新增錯誤碼時，必須在同一個 PR 更新 `common/errors.py`。
4. **給模型看的訊息要可執行。** 錯誤訊息說明發生什麼、該怎麼做。例如：`CONFLICT: 版本已過期。請重新呼叫 get_case 後再決定是否仍需此變更。`
5. **每個寫入都留證據。** 透過 `aios.evidence.chain.append()`。寫入與證據在同一個函式內完成，證據寫入失敗則整個操作失敗。
6. **所有寫入冪等。** 以呼叫方提供的冪等鍵，或以內容決定的鍵。
7. **不可信內容要包裝。** 來自公司外部的文字欄位，回傳時包在 `{"untrusted": "…"}` 之內。
8. **時間可注入。** 所有取得現在時間的地方都透過同一個函式，以支援模擬時鐘。
9. **無全域可變狀態。** 所有狀態在資料庫或檔案中。程序隨時可以被終止並重啟。
10. **會成為檔名的識別碼要能在所有作業系統上安全使用。** `case_id`、`run_id` 等識別碼只允許英數字、底線與連字號；不得是 Windows 保留名稱（`CON`、`PRN`、`AUX`、`NUL`、`COM1`–`COM9`、`LPT1`–`LPT9`，含加副檔名的形式）；不得以句點或空白結尾；兩個只差大小寫的識別碼視為同一個（NTFS 與 macOS 預設不分大小寫，拒絕比碰撞好）。
11. **執行模式的差異只在守衛。** 服務的行為在 build、runtime、assurance 三種模式下相同；例外是 build 模式允許沒有代理身分的呼叫（`actor` 可為 `human:builder`）。

## 4. 測試的分層

| 層 | 內容 | 需要模型 |
|---|---|---|
| 單元 | 條件求值、狀態機、雜湊鏈、每個動作的三個函式 | 否 |
| 契約 | 同一套測試跑過每個轉接器，確保行為一致 | 否 |
| 整合 | 以腳本依步驟協定呼叫工具，跑完一個案件；包含各種拒絕路徑 | 否 |
| 保證 | 真實代理跑情境 | 是 |

整合測試是最重要的一層：它用確定性的腳本扮演「一個完全守規矩的代理」與「一個試圖違規的代理」，在不花模型費用的情況下證明控制有效。**服務的每條規則都必須有一個整合測試證明違規會被拒絕。**

## 5. 實作時的優先順序

正確性與控制的完整性優先於功能完整。若時間不足，寧可少支援幾個動作，也不要讓任何一個動作缺少不變條件、冪等或執行後驗證。
