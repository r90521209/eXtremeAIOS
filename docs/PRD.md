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
