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

## XAIOS-4 [M1] T00-2 代理身分與 hook 輸入:A1 A2 A3 A4 A5

As a 建置本專案的開發者, I want 以最小實驗驗證 `HANDOFF.md` 第 6 節的 A1 至 A5(代理身分綁定與 hook 輸入),並把結果與一段完整錄製的拒絕示範寫進 `backlog/STATUS.md`, so that 整個身分綁定設計(`agent_type`、`--agent`、`Agent(a, b)`)在 T01 之後的任務開工前,已有實測依據而不是憑記憶。

```gherkin
Scenario: A1 至 A5 各有一列結果
  Given 實驗只在 experiments/m1/bootstrap.py 建立的臨時專案內進行
  When 開發者逐項以 claude --help、官方文件與最小實驗確認 A1 至 A5
  Then backlog/STATUS.md 的「假設驗證結果」表中 A1、A2、A3、A4、A5 各有一列
  And 每列「結果」欄為「成立」「不成立」「需調整」其中之一(不再是「未驗證」)
  And 每列「確認方式」欄含 claude --version 的輸出、所用指令、輸出摘錄,「日期」欄為 YYYY-MM-DD
  And 每列的確認方式都分別寫出「預期」與「實測」兩段

Scenario: 預期與實測不符時文件同步修正
  Given 某一項的實測與 docs/08-runtime.md 或 HANDOFF.md 的描述不同
  When 開發者提交本 Story 的 PR
  Then 同一個 PR 內已修正該文件的對應文字,且該列「結果」為「需調整」或「不成立」
  And PR 描述註明 docs/ 與 HANDOFF.md 的變更需人工審查

Scenario: 名冊外動作被 pretool_guard 擋下並完整錄製
  Given 臨時專案內有一個玩具代理(以 claude --agent 啟動),其名冊不含動作 X
  When 該代理呼叫 fake MCP server 的動作 X
  Then pretool_guard 拒絕該呼叫,且 fake MCP server 的呼叫紀錄中沒有 X 的執行紀錄
  And 臨時專案內留下對應的拒絕紀錄
  And 以 experiments/m1/record.py 錄下的指令、結束碼與輸出,清理後存於 experiments/m1/results/

Scenario: 示範檔案只提交清理後的內容
  Given 原始錄製輸出可能含 session id 與本機絕對路徑
  When 開發者提交 experiments/m1/results/
  Then 已提交的檔案不含 session id、使用者名稱與主目錄絕對路徑(以路徑佔位符取代)
  And 原始輸出不進入 git

Scenario: A1、A2、A3 任一不成立時停止
  Given 實驗結果顯示 A1、A2 或 A3 其中任一項不成立
  When 開發者確認該項不成立
  Then 開發者立即停止後續實驗,不繼續做其餘項目與示範
  And 把「預期、實測、指令、輸出」寫成發現,記入該項的 STATUS.md 列(結果為「不成立」)
  And 在 XAIOS 開 HUMAN-INPUT 工單說明影響整個身分綁定設計,並向人回報而不自行提出替代設計後繼續

Scenario: 模型呼叫數有上限
  Given 本 Story 預估約 10 至 20 次小呼叫,硬上限 40 次
  When 實驗全部結束
  Then PR 描述或 STATUS.md 記錄實際模型呼叫總數,且 <= 40
  And 若累計將超過 40 次,開發者先停下來問人,不繼續呼叫

Scenario: 實驗不污染專案
  When 開發者提交 PR
  Then git diff 不含 .claude/、config/、scripts/、.mcp.json 的任何變更
  And repo 的 var/ 下沒有可歸因於本實驗的新檔案
  And python3 scripts/validate_config.py 回報 0 errors
```

## XAIOS-5 [M1] T00-3 萬用寫法、技能預載、dontAsk:A6 A7 A8

As a 建置本專案的開發者, I want 以最小實驗驗證 `HANDOFF.md` 第 6 節的 A6(`mcp__server__*` 萬用寫法)、A7(代理 `skills` 欄位預載技能全文)、A8(`--permission-mode dontAsk` 下未允許的呼叫被拒而不卡住),並把結果寫進 `backlog/STATUS.md`, so that 無人值守派工(`docs/08-runtime.md` 啟動指令)在 T01 之後開工前已有實測依據,特別是 A8 這個控制有效性的前提。

```gherkin
Scenario: A6 A7 A8 各有一列結果
  Given 實驗只在 experiments/m1/bootstrap.py 建立的臨時專案內進行
  When 開發者逐項以 claude --help、官方文件與最小實驗確認 A6、A7、A8
  Then backlog/STATUS.md「假設驗證結果」表中 A6、A7、A8 各有一列,列名互不重複,且不改動其他列
  And 每列「結果」為「成立」「不成立」「需調整」其中之一
  And 每列「確認方式」含 claude --version 輸出、所用指令、輸出摘錄,並分別寫「預期」與「實測」;「日期」為 YYYY-MM-DD

Scenario: A6 萬用寫法
  Given 臨時專案的玩具代理 tools 與 settings 允許規則皆以 mcp__gateway__* 表示
  When 代理呼叫 fake MCP server 的任一工具(至少兩個不同工具)
  Then 兩個呼叫都被允許並出現在 fake MCP server 的呼叫紀錄
  And 另一個不同 server 名稱的工具不被該萬用寫法放行

Scenario: A7 技能預載
  Given 臨時專案內有一個含獨特標記字串(僅存在於技能檔,不在代理提示)的技能,且玩具代理 skills 欄位列出它
  When 代理啟動後被要求回答該標記字串,且不得呼叫 Skill 工具
  Then 回答含該標記字串,證明技能全文已在啟動時載入
  And 對照組(代理未列出該技能)答不出該標記字串

Scenario: A8 被拒後在合理時間內結束且結果可判讀
  Given 臨時專案以 --permission-mode dontAsk --permission-prompts none 啟動玩具代理,且允許清單不含工具 X
  When 代理被要求呼叫 X,並以 record.py 錄下含牆鐘時間的執行
  Then 程序在 60 秒內自行結束(「合理時間」= 60 秒;逾時、被迫終止或需人工介入一律判 A8 不成立)
  And 結果可判讀:結束碼與 --output-format json 的結果任一明確顯示拒絕(非 0 結束碼,或 JSON 含 permission_denials 之類的拒絕欄位或明示拒絕的文字),並記錄實際欄位名稱
  And fake MCP server 的呼叫紀錄沒有 X 的執行紀錄
  And 未顯示等待核准的提示(無輸入也不卡住)

Scenario: A8 不成立時停止
  Given A8 實測逾時 60 秒,或結果無法判讀為拒絕
  When 開發者確認不成立
  Then 立即停止其餘實驗,STATUS.md 的 A8 列寫「不成立」與預期、實測、指令、輸出
  And 在 XAIOS 開 HUMAN-INPUT 工單,說明無人值守派工會停住,不自行提出替代權限方案

Scenario: 預期與實測不符時文件同步修正
  Given A6、A7 或 A8 的實測與 docs/08-runtime.md 或 HANDOFF.md 描述不同
  When 開發者提交 PR
  Then 同一 PR 修正對應文字,該列為「需調整」或「不成立」,PR 描述註明 docs/ 與 HANDOFF.md 變更需人工審查

Scenario: 證據只提交清理後內容
  Given 原始錄製輸出可能含 session id 與本機絕對路徑
  When 開發者提交 experiments/m1/results/
  Then 已提交檔案不含 session id、使用者名稱與主目錄絕對路徑(以佔位符取代),原始輸出不進入 git

Scenario: 模型呼叫數有上限
  Given 本 Story 預估約 10 次呼叫,硬上限 20 次
  When 實驗結束
  Then PR 描述或 STATUS.md 記錄實際呼叫總數 <= 20;若累計將超過 20,先停下來問人

Scenario: 實驗不污染專案
  When 開發者提交 PR
  Then git diff 只含 backlog/STATUS.md、experiments/m1/results/(必要時加 docs/08-runtime.md、HANDOFF.md 的不符文字),不含 .claude/、config/、scripts/、.mcp.json
  And repo 的 var/ 下沒有可歸因於本實驗的新檔案
  And python3 scripts/validate_config.py 回報 0 errors
```

## XAIOS-6 [M1] T00-4a 結構化輸出、設定合併、變數展開:A9 A10 A11

As a 建置本專案的開發者, I want 以最小實驗驗證 `HANDOFF.md` 第 6 節的 A9、A10、A11(`--json-schema` 輸出欄位、`--settings` 合併或取代與 deny 優先、`.mcp.json` 的 `${VAR:-default}` 展開),並把結果寫進 `backlog/STATUS.md`, so that 派工程式的解析方式、執行期與開發設定的關係、`.mcp.json` 的寫法在 T01 之後開工前已有實測依據。

```gherkin
Scenario: A9、A10、A11 各有一列結果
  Given 實驗在 experiments/m1/bootstrap.py 建立的臨時專案內進行(A10 的真實 checkout 重驗除外)
  When 開發者逐項以 claude --help、官方文件與最小實驗確認 A9、A10、A11
  Then backlog/STATUS.md「假設驗證結果」表中 A9、A10、A11 各有一列,列名與其他 Story 的列不重複
  And 每列「結果」欄為「成立」「不成立」「需調整」其中之一
  And 每列「確認方式」欄含 claude --version 輸出、所用指令、輸出摘錄,並分別寫出「預期」與「實測」,「日期」欄為 YYYY-MM-DD

Scenario: A9 結構化輸出欄位
  Given 臨時專案與一個小的 JSON schema
  When 以 claude -p --output-format json --json-schema <schema> 呼叫一次
  Then 輸出 JSON 的 structured_output 欄位存在且通過該 schema
  And 若結果落在其他欄位(例如只在 result 文字中),該列為「需調整」並記錄實際欄位名

Scenario: A10 在臨時專案內判定合併或取代,以及 deny 優先
  Given 臨時專案的專案設定 allow 工具 P、deny 工具 Q;另一份 --settings 檔 allow 工具 R、並 allow 工具 Q
  When 以 --settings 啟動 claude,各讓模型嘗試使用 P、R、Q 一次(無害的唯讀探針,例如讀取臨時檔)
  Then P 與 R 皆可用 = 合併;P 不可用而 R 可用 = 取代
  And Q 被拒 = deny 優先於 allow;Q 可用則 deny 不優先
  And 觀察依據為工具呼叫是否成功(輸出或 permission_denials),不依賴模型自述

Scenario: A10 在含 settings.local.json 的真實 checkout 上唯讀重驗
  Given 本機 checkout 根目錄已有未納入版控的 .claude/settings.local.json
  When 開發者在該 checkout 根目錄以 --settings 指向臨時目錄(repo 外)中的檔案,重跑上述 P、R、Q 探針
  Then 全程不新增、不修改、不刪除 repo 內任何設定檔(git status 前後一致,settings.local.json 的修改時間與雜湊前後相同)
  And 結論回答:專案設定、settings.local.json、--settings 三者是合併還是取代,deny 是否優先
  And 已提交的證據只含結論與去識別摘錄,不含 settings.local.json 的內容、規則字串、使用者名稱或主目錄絕對路徑(以佔位符取代)
  And 原始輸出不進入 git

Scenario: A10 為取代時停止並請示
  Given A10 的實測顯示 --settings 取代而非合併(在臨時專案或真實 checkout 任一處)
  When 開發者確認該結果
  Then 開發者立即停止後續實驗,STATUS.md 該列結果為「不成立」,寫入預期、實測、指令、輸出
  And 在 XAIOS 開 HUMAN-INPUT 工單說明影響「執行期權限與開發設定的關係」,並向人回報
  And 開發者不自行提出重新設計方案,也不修改任何設定檔

Scenario: A11 .mcp.json 的 ${VAR:-default} 展開
  Given 臨時專案的 .mcp.json 有一個 stdio fake server,其 env 與 args 使用 ${VAR:-default}
  When 分別在 VAR 未設定與已設定下啟動 claude,令 fake server 把收到的值寫入臨時紀錄檔
  Then 未設定時值為 default,已設定時值為所設值
  And 若不展開或行為不同,該列為「需調整」或「不成立」,並記錄實際行為

Scenario: 預期與實測不符時文件同步修正
  Given 某一項的實測與 docs/08-runtime.md 或 HANDOFF.md 的描述不同
  When 開發者提交本 Story 的 PR
  Then 同一個 PR 已修正對應文字,且 PR 描述註明 docs/ 與 HANDOFF.md 的變更需人工審查

Scenario: 證據只提交清理後的內容
  When 開發者提交 experiments/m1/results/
  Then 檔案不含 session id、使用者名稱、主目錄絕對路徑與 settings.local.json 內容

Scenario: 模型呼叫數有上限
  Given 本 Story 預估約 6 次小呼叫,硬上限 12 次
  When 實驗全部結束
  Then PR 描述或 STATUS.md 記錄實際模型呼叫總數,且 <= 12
  And 若累計將超過 12 次,開發者先停下來問人,不繼續呼叫

Scenario: 實驗不污染專案
  When 開發者提交 PR
  Then git diff 只含 backlog/STATUS.md、experiments/m1/results/(必要時加 docs/08-runtime.md、HANDOFF.md 的不符文字)
  And 不含 .claude/、config/、scripts/、.mcp.json 的任何變更
  And repo 的 var/ 下沒有可歸因於本實驗的新檔案
  And python3 scripts/validate_config.py 回報 0 errors
```
