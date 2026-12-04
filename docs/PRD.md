# 產品需求文件 (PRD)

本文件列出 X3 AI Operating System 中通過 G1 閘門核准的故事。XAIOS-1 是 M0 冒煙測試故事，不屬於任何產品任務 T##。

## XAIOS-1 [M0 冒煙] README 加一行開發入口說明 (implemented)

As a 新加入的開發者, I want 在 README.md 看到一行開發入口說明, so that 我知道開發透過 SDLC 框架進行、以 /sdlc-start 啟動 session、並能在 Jira 專案 XAIOS 查任務進度。

```gherkin
Scenario: README 含開發入口說明
  Given README.md 已套用本工單的修改
  When 檢查 README.md 內容
  Then 其中新增一行同時提到「SDLC 框架」、「/sdlc-start」與「XAIOS」
  And grep -c "/sdlc-start" README.md 的結果 >= 1
  And grep -c "XAIOS" README.md 的結果 >= 1

Scenario: 只修改 README.md
  Given 工單分支從 origin/main 切出
  When 執行 git diff origin/main...HEAD --name-only
  Then 輸出僅有 README.md 一個檔案
  And README.md 的 diff 僅為新增一行(不刪除、不改動既有行)

Scenario: 設定驗證不受影響
  Given README.md 已套用本工單的修改
  When 執行 python3 scripts/validate_config.py
  Then 回報 0 errors
```

## XAIOS-3 [M1] T00-1 實驗骨架 (implemented)

As a 執行 T00 假設驗證的開發者(XAIOS-4..9 共用), I want 一組放在 experiments/m1/、只用 Python 標準函式庫的實驗骨架(假 MCP 伺服器、兩個玩具代理、隔離專案啟動腳本、指令輸出記錄工具), so that 每個實驗都能在臨時目錄以一個指令重現,不動 repo 的 var/、config/、.claude/,也不花任何模型呼叫。

```gherkin
Scenario: 假伺服器完成 MCP 握手並列出工具
  Given 以 subprocess 啟動 `python3 experiments/m1/fake_mcp_server.py --log <tmp>/calls.jsonl`
  When 依序送出 initialize、notifications/initialized、tools/list
  Then initialize 回應含 protocolVersion 與 capabilities.tools
  And tools/list 回應至少含名稱以 "gateway" 開頭與以 "tracker" 開頭的工具各一個,且每個都有 inputSchema

Scenario: 假伺服器回傳固定內容並記錄呼叫
  Given 假伺服器已完成握手
  When 送出 tools/call,name 為 "gateway_echo",arguments 為 {"text":"hi"},連續兩次
  Then 兩次回應的 result.content 完全相同且 isError 為 false
  And calls.jsonl 新增兩行有效 JSON,tool 為 "gateway_echo",arguments 為 {"text":"hi"}

Scenario: 未知工具或方法不使伺服器崩潰
  Given 假伺服器已完成握手
  When 送出未知工具的 tools/call 與未知 method
  Then 兩者皆回傳 JSON-RPC error
  And 隨後的 tools/list 仍回應正常

Scenario: 一個指令建出隔離專案
  Given 目前的 repo 狀態與作業系統(Linux 與 Windows 皆適用)
  When 執行 `python3 experiments/m1/bootstrap.py --keep`
  Then 退出碼為 0
  And stdout 最後一行為 JSON,其 project 為 repo 之外的既存目錄
  And 該目錄含 `.claude/hooks/`、`.claude/settings.json`、`.mcp.json` 與兩個玩具代理檔
  And env.AIOS_MODE 為 "runtime"
  And 以該 `.mcp.json` 內的指令啟動伺服器,可完成上述握手

Scenario: 預設不留痕跡
  Given 執行 `python3 experiments/m1/bootstrap.py`(不帶 --keep)
  When 指令結束
  Then 退出碼為 0 且輸出中記載的臨時專案目錄已不存在

Scenario: 不寫 repo 的 var/ 也不改受保護路徑
  Given 執行前以 `git status --porcelain` 記錄 repo 狀態,並記錄 `var/` 是否存在及其檔案清單與修改時間
  When 執行 bootstrap、假伺服器握手與 record 各一次,再執行自測
  Then `git status --porcelain` 除新增的 experiments/m1/ 與 tests/test_experiments_m1.py 外無差異
  And `config/`、`.claude/`、`.mcp.json`、`scripts/` 無任何變更
  And `var/` 的存在狀態、檔案清單與修改時間與執行前相同

Scenario: 指令輸出記錄工具
  Given 一個臨時輸出目錄
  When 執行 `record.py --out <dir> --name t1 -- python3 -c "print('ok'); import sys; sys.exit(3)"`
  Then record.py 退出碼為 3
  And `<dir>/t1.json` 含 command、exit_code 為 3、stdout 含 "ok",且 `<dir>/t1.txt` 存在

Scenario: 只用標準函式庫且不呼叫模型
  Given `experiments/m1/` 下所有 .py 檔
  When 以 `ast` 掃描其 import
  Then 所有模組皆屬 `sys.stdlib_module_names`
  And 沒有任何 `claude` 指令呼叫或網路連線

Scenario: 既有驗證不退步
  Given 本 Story 的所有變更已完成
  When 執行 `python3 scripts/validate_config.py`
  Then 退出碼為 0,輸出為 0 errors
```
