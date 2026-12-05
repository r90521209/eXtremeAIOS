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

## XAIOS-4 [M1] T00-2 代理身分與 hook 輸入:A1 A2 A3 A4 A5 (implemented)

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

## XAIOS-7 [M1] T00-4b CLAUDE.md 載入規則與 spawn 深度:A12 A15 A17 A18

As a 建置本專案的開發者, I want 以最小實驗驗證 `HANDOFF.md` 第 6 節的 A12、A15、A17、A18(子代理是否載入 CLAUDE.md、能否機械式排除 `.claude/CLAUDE.md`、`CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH=1` 的語意、建置模式是否同時載入根目錄與 `.claude/` 兩份 CLAUDE.md),並把結果寫進 `backlog/STATUS.md`, so that 執行期與建置模式的規則載入設計在 T01 之後開工前已有實測依據。

```gherkin
Scenario: A12、A15、A17、A18 各有一列結果
  Given 實驗只在 experiments/m1/bootstrap.py 建立的臨時專案內進行
  And 臨時專案內的根 CLAUDE.md 與 .claude/CLAUDE.md 是複本,各帶唯一標記字串(例如 MARK-ROOT-xxxx、MARK-V3-xxxx)
  When 開發者逐項以 claude --help、官方文件與最小實驗確認四項
  Then backlog/STATUS.md「假設驗證結果」表中 A12、A15、A17、A18 各有一列(列名不與其他 Story 重複)
  And 每列「結果」欄為「成立」「不成立」「需調整」其中之一
  And 每列「確認方式」欄含 claude --version 輸出、所用指令、輸出摘錄,並分別寫出「預期」與「實測」,「日期」欄為 YYYY-MM-DD

Scenario: A18 建置模式兩份 CLAUDE.md 都載入
  Given 臨時專案不設 AIOS_MODE(等同 build),兩份複本各有唯一標記
  When 以 claude -p 請主工作階段回答它所見指示中出現的兩個標記字串
  Then 兩個標記都在回答中 = 成立;只有其一 = 不成立,並記錄實際載入的是哪一份

Scenario: A12 子代理載入 CLAUDE.md
  Given 臨時專案有一個玩具子代理(沿用 experiments/m1/agents/ 的寫法),其定義與提示本身不含任何標記
  When 主工作階段派該子代理,請它回答它所見指示中的標記字串
  Then 子代理回答含根 CLAUDE.md 的標記 = 成立;不含 = 不成立
  And 同時記錄子代理是否也看到 .claude/CLAUDE.md 的標記(僅記錄,不影響結果)

Scenario: A15 以執行期設定機械式排除 .claude/CLAUDE.md
  Given 開發者先以 claude --help 與官方文件查出實際設定名稱(HANDOFF 推測為 claudeMdExcludes,未查證),並把查得的名稱寫入該列
  And 臨時專案以臨時設定檔(--settings 或專案設定,位於臨時目錄內)排除 .claude/CLAUDE.md,不使用 config/runtime/settings.runtime.json
  When 以 claude -p 請主工作階段(及一個子代理)回答所見標記
  Then 只有根標記出現、V3 標記不出現 = 成立
  And V3 標記仍出現,或排除設定無效、或會連根 CLAUDE.md 一併排除 = 不成立,並記錄實際行為

Scenario: A15 不成立時只寫備案、不動框架檔案
  Given A15 的實測為不成立
  When 開發者記錄結果
  Then STATUS.md 該列結果為「不成立」,寫入預期、實測、指令、輸出
  And 同列(或其下緊接段落)以「方案,待需求方決定」寫出備案:把 v3 的 .claude/CLAUDE.md 搬到 .claude/sdlc/,由根 CLAUDE.md 規定同步後的重啟檢查,且不改 sync_main.py
  And 開發者不搬動或編輯 .claude/CLAUDE.md 與 CLAUDE.md,PR 不含任何框架檔案變更
  And 在 XAIOS 開 HUMAN-INPUT 工單請需求方決定,並向人回報

Scenario: A17 spawn 深度語意與 v3 委派方式相容
  Given 臨時專案的環境變數 CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH=1(變數名稱照此,逐字)
  And 兩個玩具子代理:子代理 A 的工具含 Agent,可再派子代理 B;B 只回傳一個固定標記
  When 主工作階段派 A(第一層),A 嘗試再派 B(第二層)
  Then 以工具呼叫結果(成功或被拒的錯誤訊息,而非模型自述)記錄:第一層派工是否被允許、第二層是否被允許或拒絕
  And 若第一層被允許且第二層被拒 = 與 v3「lead 開 worker 子代理、worker 不再派工」相容(成立)
  And 若第一層也被拒,或第二層仍可派工,該列為「需調整」或「不成立」,並記錄「=1」實際代表的層數
  And 只記錄已安裝版本實際的行為,不以記憶或文件字面假設其語意

Scenario: 預期與實測不符時文件同步修正
  Given 某一項的實測與 docs/08-runtime.md 或 HANDOFF.md 的描述不同
  When 開發者提交本 Story 的 PR
  Then 同一個 PR 已修正對應文字(僅限證實不符之處),且 PR 描述註明 docs/ 與 HANDOFF.md 的變更需人工審查
  And A15 備案不以修改框架檔案的方式落實

Scenario: 證據只提交清理後的內容
  When 開發者提交 experiments/m1/results/
  Then 檔案不含 session id、使用者名稱、主目錄絕對路徑(以佔位符取代);原始輸出不進入 git

Scenario: 模型呼叫數有上限
  Given 本 Story 預估約 8 次小呼叫,硬上限 16 次
  When 實驗全部結束
  Then PR 描述或 STATUS.md 記錄實際模型呼叫總數,且 <= 16
  And 若累計將超過 16 次,開發者先停下來問人,不繼續呼叫

Scenario: 實驗不污染專案
  When 開發者提交 PR
  Then git diff 只含 backlog/STATUS.md、experiments/m1/results/(必要時加 docs/08-runtime.md、HANDOFF.md 的不符文字)
  And 不含 .claude/、config/、scripts/、.mcp.json 的任何變更,真實的 CLAUDE.md 與 .claude/CLAUDE.md 未被修改或搬動
  And repo 的 var/ 下沒有可歸因於本實驗的新檔案
  And python3 scripts/validate_config.py 回報 0 errors
```

## XAIOS-8 [M1] T00-5L A16:指令與 MCP 啟動(只在 m1 / Linux)

As a 建置階段的開發者, I want 在 m1(Linux)上實測 `python3`、兩個 hook 指令、四個 MCP stdio 伺服器的啟動指令能被 Claude Code 啟動,且確認 `--max-turns` 旗標存在, so that T00-5b(XAIOS-10)能依據一份「指令、輸出、是否成立」的結果表與修改清單,一次修正 `.mcp.json` 與 hooks,而不是憑記憶猜。

```gherkin
Scenario: A16-Linux 結果表涵蓋所有指令
  Given backlog/STATUS.md 的「假設驗證結果」
  When 檢查 A16-Linux 的列與小節
  Then 有一份表格,欄位為 指令、輸出摘錄、成立/不成立/需調整
  And 表格涵蓋 python3、.claude/settings.json 的每個 hook 指令(pretool_guard.py、posttool_trace.py)、.mcp.json 的 tracker/erp/gateway/evidence 四個啟動指令、--max-turns 旗標
  And A16 總表的 Linux 列(列名 "A16-Linux",與 XAIOS-9 的 "A16-Windows" 不同)有結果、確認方式(指令與輸出)與日期

Scenario: 記錄 Claude Code 版本
  Given 實驗在 m1 執行
  When 檢查 A16-Linux 小節
  Then 有 `claude --version` 的輸出

Scenario: 四個 MCP 伺服器的啟動指令被 Claude Code 實際啟動
  Given 暫存目錄中的測試 .mcp.json,四個伺服器的 command、args、env 形狀與 repo 的 .mcp.json 相同,服務模組以 experiments/m1/fake_mcp_server.py 代替
  When 在暫存目錄啟動 claude,只列出 MCP 伺服器與其工具(不請模型做其他事)
  Then 結果表記錄四個伺服器各自是否連線成功與列出的工具
  And 另以 `python3 -m aios.servers.<名稱>` 並設 PYTHONPATH=services 實測 repo 真實模組,結果記錄實際輸出(services/aios 尚未存在時應記為 ModuleNotFoundError,判定為「需調整/待 T01 後複驗」並說明,不得判為成立)

Scenario: hook 指令可執行
  Given 暫存目錄與 CLAUDE_PROJECT_DIR 指向 repo 的唯讀引用
  When 以 settings.json 中的原樣指令字串(含 "${CLAUDE_PROJECT_DIR}")執行每個 hook,並餵入最小的合法 JSON
  Then 表格記錄退出碼與輸出摘錄,判定成立/不成立/需調整

Scenario: --max-turns 旗標存在性依文件與實測確認
  When 執行 `claude --help` 並比對官方文件
  Then 表格記錄 --max-turns 是否列於 --help 的輸出(含原文行)與文件出處
  And 同時檢查 dispatcher.yaml 與 docs/08-runtime.md 用到的其他旗標(--permission-prompts、--max-budget-usd、--permission-mode dontAsk、--settings)是否列於 --help,結果列入表格(僅檢查旗標存在,不要求執行)

Scenario: 需要修改的地方只列不改
  When 檢查 A16-Linux 小節
  Then 有「需修改清單」,每項為 檔案 + 修改內容 + 原因;無則寫「無」
  And PR 的變更檔案只有 backlog/STATUS.md(可加 experiments/m1/results/ 下已去識別的摘錄)
  And .claude/、config/、scripts/、.mcp.json 無任何變更
  And docs/ 與 HANDOFF.md 的不一致只列入清單,不在本 PR 修改(皆需人審)

Scenario: 成本與副作用上限
  When 實驗完成
  Then 模型呼叫總數 <= 10,並記錄實際次數;超過 10 次即停止並詢問人
  And 實驗只在暫存目錄進行,repo 的 var/ 下無任何新檔
  And `python3 scripts/validate_config.py` 回報 0 errors
```

## XAIOS-9 [M1] T00-5W A16:指令與 MCP 啟動(只在 m2 / Windows)

As a 在 Windows 開發機(m2)上開發與執行 X3 AI OS 的開發者/維運者, I want 以可重現的最小實驗確認 python3、兩個 hook 指令、四個 MCP stdio 伺服器的啟動指令在 Windows 上能被 Claude Code 啟動,確認 dispatcher 用到的 CLI 旗標(含 --max-turns)存在,並取得 repo 中所有寫死 python3 之處的完整清單, so that T00-5b(XAIOS-10)能依據實證結果修正啟動指令,而不是依記憶或猜測修改控制相關設定。

```gherkin
Scenario: 1 結果表涵蓋 A16-Windows 的每個驗證項
  Given 在 m2(Windows)上完成本票所有實驗
  When 檢視 backlog/STATUS.md 的「假設驗證結果」
  Then 有一列名稱為「A16-Windows」(與「A16-Linux」分開;A16-Linux 列與其內容不被修改)
  And 該列的結果為「成立 / 不成立 / 需調整」之一,並填有確認方式與日期
  And 確認方式中(或其連結的 experiments/m1/results/ 摘錄中)有一張結果表,每列含:指令、輸出(可節錄、去識別化)、是否成立
  And 結果表至少涵蓋情境 2 至 6 中每一個驗證項

Scenario: 2 記錄 Claude Code 版本
  Given m2 上安裝的 claude CLI
  When 執行 claude --version
  Then 版本字串原樣記入 A16-Windows 的確認方式
  And 本票所有實驗結論均標明是在該版本下取得

Scenario: 3 python3 修補前後的差異
  Given 需求方已在系統 Python 資料夾放置 python3.exe 並關閉 Microsoft Store 的 App 執行別名
  When 執行 where python3、PowerShell 的 Get-Command python3 -All、python3 --version,並檢查 %LOCALAPPDATA%\Microsoft\WindowsApps 下是否仍有 python3.exe / python.exe 別名檔,以及別名是否為關閉
  Then 結果表記錄「修補後」:python3 解析到的完整路徑(依搜尋順序全部列出)、版本輸出、Store 別名狀態
  And 「修補前」狀態不以還原修補來重現;結果表明確標註其來源為「需求方陳述(未重現)」,並附上仍可觀察到的旁證(例如 WindowsApps 下的別名檔是否存在)
  And 不得把未重現的修補前狀態寫成已實驗確認

Scenario: 4 四個 MCP stdio 伺服器由 Claude Code 實際啟動
  Given 一個 repo 以外的臨時目錄,其中的 .mcp.json 定義 tracker、erp、gateway、evidence 四個伺服器,command("python3")、args 形狀、env 鍵(PYTHONPATH、AIOS_TENANT、AIOS_MODE、AIOS_RUN_ID,含 ${VAR:-default} 寫法)與 repo 的 .mcp.json 相同,只把模組換成 experiments/m1/fake_mcp_server.py
  When 由 Claude Code 在該臨時目錄載入此設定(以 claude mcp list 或一次最小的 claude -p 執行確認伺服器狀態)
  Then 結果表逐一記錄四個伺服器是否成功啟動並連線、失敗時的錯誤訊息
  And 記錄 MCP stdio 啟動器(不經過 shell)是否找得到 python3,以及 ${VAR:-default} 是否被展開
  And 另以 PYTHONPATH=services 執行一次真實的 python3 -m aios.servers.<name>(四個名稱各一次或代表一次並說明),記錄其輸出
  And 若因 services/aios 尚不存在而出現 ModuleNotFoundError,該項記為「需調整/待 T01 後複驗」,絕不記為「成立」

Scenario: 5 hook 指令在 Windows 上的實際行為
  Given .claude/settings.json 中兩個 hook 的完整指令字串(含 python3 與 "${CLAUDE_PROJECT_DIR}")
  When (a) 以原字串在 Git Bash 中手動執行,stdin 餵入最小合法的 PreToolUse / PostToolUse JSON,並設定 CLAUDE_PROJECT_DIR 指向 repo 根目錄
  And (b) 在臨時目錄專案中以相同指令形狀(python3 "${CLAUDE_PROJECT_DIR}/.claude/hooks/<probe>.py")設定 hook,由 Claude Code 實際觸發一次,probe 只記錄收到的 argv、CLAUDE_PROJECT_DIR、執行它的 shell/父行程資訊後 exit 0
  Then 結果表記錄 (a) 兩個 hook 各自的 exit code、stdout、stderr
  And 記錄 (b) Claude Code 在 Windows 上執行 hook 所用的 shell(Git Bash 或 cmd/PowerShell)、"${CLAUDE_PROJECT_DIR}" 是否被展開、python3 是否被找到
  And 結論只關於「能否被啟動」,不評斷 hook 攔截邏輯是否正確

Scenario: 6 CLI 旗標存在性
  Given m2 上的 claude CLI 與官方文件
  When 查 claude --help 並對照官方 CLI 文件
  Then 結果表記錄 --max-turns 是否存在,以及出處(help 原文節錄或文件 URL)
  And 同樣記錄 config/runtime/dispatcher.yaml 與 docs/08-runtime.md 用到的 --permission-prompts、--max-budget-usd、--permission-mode dontAsk、--settings 是否存在
  And 此情境只查存在性,不驗證旗標行為;help 與文件不一致時兩者都記錄

Scenario: 7 需修改清單(只列不改)
  Given 情境 3 至 6 的結果與對 repo 的 python3 全文搜尋
  When 撰寫 A16-Windows 的需修改清單
  Then 清單逐項列出「檔案(與行或鍵)+ 建議修改 + 理由」,並標明是否影響 Claude Code 在 Windows 上的啟動;無需修改時寫「無」
  And 清單至少逐一判定:.claude/settings.json 兩個 hook、.mcp.json 四個 command、project-profile.yaml 的 commands.test/lint/coverage(及註解中的 pytest 範例)、.github/workflows/ci.yml 的兩個 run 步驟(目前 ubuntu-latest,註解預告 T01 加 Windows job)、.claude/settings.local.example.json 的 python3 allow 規則、scripts/*.py 與 .claude/hooks/*.py 的 #!/usr/bin/env python3 shebang、文件(HANDOFF.md、README.md、docs/09-extension-guide.md、docs/10-operations-runbook.md、CLAUDE.md、.claude/CLAUDE.md)、tests/sdlc_integration 中的 python3 字樣
  And 與 docs/08-runtime.md 或 HANDOFF.md 不符之處(例如 HANDOFF.md A16 列提到「pyenv shim」而本機實際情況是 Store 別名)列入清單,但本票不修改這些文件

Scenario: 8 變更範圍與成本上限
  Given 本票的 PR
  When 檢視 PR 的變更檔案與實驗紀錄
  Then PR 只修改 backlog/STATUS.md,另可選擇新增去識別化的摘錄於 experiments/m1/results/
  And 未修改 .claude/、config/、scripts/、.mcp.json、HANDOFF.md、docs/
  And 所有實驗只在臨時目錄進行,repo 的 var/ 下沒有新增任何檔案
  And 真實模型呼叫總次數 ≤ 10,實際次數記入確認方式;若預估將超過 10 次,先停下並在 Jira 詢問人
  And python3 scripts/validate_config.py 回報 0 錯誤
```

## XAIOS-10 [M1] T00-5b 跨平台啟動方式修正

As a 在 Windows(m2)與 Linux(m1)開發與執行本儲存庫的人或代理, I want 兩個作業系統都沿用 `python3` 啟動 hook、MCP 與指令,並讓 PreToolUse 守衛在直譯器或腳本無法啟動時一律拒絕,同時在每個開發 session 啟動時檢查 `python3` 是不是真的直譯器, so that 守衛不會因為環境問題悄悄失效(fail open),也不必靠各機器的本機補丁。

```gherkin
Scenario: python3 不存在時,守衛 hook 指令以結束碼 2 拒絕
  Given 從 .claude/settings.json 讀出的 PreToolUse 指令字串(原樣讀出,不在測試裡另寫一份)
  And 一個臨時專案目錄,CLAUDE_PROJECT_DIR 指向儲存庫根目錄,PATH 只含一個空的臨時目錄
  When 以絕對路徑的 POSIX shell(Linux 用 sh 與 bash;Windows 用 Git Bash,找不到就略過)執行 `<shell> -c "<指令>"`,stdin 餵入一個 Read README.md 的 PreToolUse 輸入
  Then 結束碼為 2
  And stderr 不是空的

Scenario: python3 可以啟動但守衛腳本在進入 main 之前就失敗時,同樣以結束碼 2 拒絕
  Given 同上的指令字串,PATH 中有可用的 python3
  And 一個臨時專案目錄的副本,其中 .claude/hooks/aios_hooklib.py 被換成會在 import 時拋出例外的檔案
  When 在 AIOS_MODE 未設定(建置模式)下以 shell 執行該指令
  Then 結束碼為 2

Scenario Outline: python3 正常時,守衛的放行與拒絕決定不變
  Given 同上的指令字串,PATH 中有可用的 python3,AIOS_MODE 為 <mode>
  When 分別餵入應放行的呼叫(Read README.md)與應拒絕的呼叫(Write var/x.json)
  Then 前者結束碼為 0 且 stderr 為空
  And 後者結束碼為 2 且 stderr 含 "DENIED by control G4",沒有多出 shell 加上的任何文字
  Examples: <mode> = 未設定、build、runtime(runtime 的測試用 AIOS_RUN_ID、AIOS_TENANT 與臨時目錄,不寫儲存庫的 var/)

Scenario: PostToolUse 追蹤 hook 的指令不變
  Given .claude/settings.json 的 PostToolUse 指令
  Then 它與現行的 `python3 "${CLAUDE_PROJECT_DIR}/.claude/hooks/posttool_trace.py"` 完全相同
  # 理由:PostToolUse 在工具執行之後才跑,結束碼 2 也擋不住任何呼叫;python3 不存在時 PreToolUse 已經擋下所有工具呼叫

Scenario: 啟動檢查在 python3 是真的直譯器時通過
  Given PATH 中的 python3 是 Python 3.11 以上的真實直譯器
  When 以 `python scripts/identity_check.py` 執行(solo 與 multi 模式各一次;jira 與 gh 以既有的 SDLC_JIRA_CMD、SDLC_GH_CMD 替身取代)
  Then 輸出的 JSON 不含與 python3 有關的 error

Scenario Outline: 啟動檢查在 python3 是假的或不存在時失敗,並給出清楚的訊息
  Given 臨時 PATH 中的 python3 為 <case>
  When 以目前的直譯器(sys.executable)執行 scripts/identity_check.py
  Then 結束碼為 1,輸出的 JSON ok=false
  And errors 中有一項提到 python3,並指向 README.md 的 Windows 前置條件(關閉 App Execution Alias、提供真正的 python3.exe、安裝 Git Bash)
  Examples: <case> = 不存在;一個會印出 "Python was not found" 並以非 0 結束的替身(模擬 Microsoft Store App Execution Alias);版本低於 3.11 的替身
  # solo 模式(沒有 config/agents.yaml)也要執行這項檢查,其餘身分檢查在 solo 模式仍略過

Scenario: 設定與 CI 的直譯器名稱維持 python3
  Then .mcp.json、project-profile.yaml 的 commands、.github/workflows/ci.yml 在本 Story 的 diff 中沒有變更

Scenario: 文件更新
  Then README.md 與 HANDOFF.md 的安裝段落(HANDOFF.md 第 3 節 `pip install` 之前)寫明 Windows 前置條件:關閉 python 與 python3 的 App Execution Alias、在 PATH 上的 Python 目錄提供真正的 python3.exe(例如 python.exe 的複本)、需要 Git Bash(hook 透過它執行)
  And HANDOFF.md 的 A16 列把 Windows 風險從 pyenv shim 改為實測到的 Microsoft Store App Execution Alias
  And docs/08-runtime.md 第 1 節「以 claude --help 為準」的規則旁註明已知例外:`--max-turns` 不在 2.1.337 的 `claude --help` 中,但官方文件有記載且實測會被接受
  And docs/08-runtime.md 第 3 節預檢表新增一列「`--max-turns` 仍被接受」,方法為實際以該旗標啟動一次並確認沒有 unknown option 錯誤,不是搜尋 --help 的文字
  And 同一表中 MCP 連線那一列註明不要用 `claude mcp list`(專案 .mcp.json 的伺服器會停在 Pending approval,不會連線)

Scenario: 驗證與 CI
  When 執行 `python3 scripts/validate_config.py`
  Then 0 個錯誤
  And PR 最新 commit 的 CI(quality job)為綠燈,新測試都在 tests/sdlc_integration/ 下,所以會被 CI 執行
  And 測試只使用臨時目錄,不寫儲存庫的 var/,不使用固定埠
  And requirements.txt 沒有變更,也沒有新增儲存庫外的依賴(只用標準函式庫與系統已有的 sh、bash、Git Bash)
```

## XAIOS-11 [M1] T00-6a hook 規則 G5:開發模式拒絕呼叫產品 MCP

As a 框架維護者, I want `.claude/hooks/pretool_guard.py` 新增規則 G5,在 `AIOS_MODE` 不是 `runtime` 或 `assurance` 時(含未設定、空字串、其他任意值),一律拒絕對 `mcp__tracker__*`、`mcp__erp__*`、`mcp__gateway__*`、`mcp__evidence__*` 的呼叫, so that 開發(SDLC)代理不能碰產品服務,且每次拒絕都在 stderr 明確顯示原因(建置模式不寫 spool,依 XAIOS-15 的決定)。

```gherkin
Scenario Outline: 建置模式拒絕四類產品 MCP 呼叫
  Given AIOS_MODE 為 "build"
  When hook 收到 tool_name 為 "<tool>" 的呼叫
  Then 結束碼為 2
  And stderr 含 "G5" 與「開發代理不能呼叫產品服務」的說明
  Examples: mcp__tracker__get_case | mcp__erp__query | mcp__gateway__simulate_action | mcp__evidence__append_review

Scenario Outline: AIOS_MODE 未設定、空字串或未知值也拒絕
  Given AIOS_MODE 為 <未設定 | "" | "dev" | "Runtime">
  When hook 收到 tool_name 為 "mcp__gateway__submit_action" 的呼叫
  Then 結束碼為 2 且 stderr 含 "G5"

Scenario: 建置模式下拒絕時 stderr 顯示完整原因(依 XAIOS-15 決定,選項 2)
  Given AIOS_MODE 為 "build",CLAUDE_PROJECT_DIR 指向臨時目錄
  When hook 拒絕一個 mcp__tracker__get_case 呼叫
  Then 結束碼為 2
  And stderr 含 "G5"、被拒的工具名稱與「開發代理不能呼叫產品服務」的說明
  # 建置模式「不寫 spool」由 XAIOS-12 實作與測試;本情境不斷言 var/ 或 spool 的有無,以免兩張票合併順序影響測試結果

Scenario: 建置模式下非產品工具不受影響
  Given AIOS_MODE 為 "build"
  When hook 收到 Bash、Read、Write(一般路徑)、或 mcp__claude-artifacts__x 的呼叫
  Then 結束碼為 0 且沒有 guard_denial 紀錄
  # 伺服器名稱必須與四個產品伺服器完全相等,不做子字串比對

Scenario: runtime 與 assurance 下 G5 不介入
  Given AIOS_MODE 為 "runtime" 或 "assurance"
  When hook 收到合法的 mcp__gateway__simulate_action(actor 與 agent_type 相符、動作在名冊內)
  Then 結束碼為 0,且輸出與沒有 G5 時完全相同

Scenario: G0 至 G4 行為不變(回歸)
  Given 一組固定輸入:runtime 擋 Bash(G3)、runtime 擋非 AIOS 的 MCP 伺服器(G3)、runtime 無 agent_type 的 MCP 呼叫(G1)、actor 與 agent_type 不符(G1)、名冊外動作(G2)、非驗證者呼叫 append_review(G2)、build 寫入 var/(G4)、runtime 寫入 config/(G4)、讀取 .env(G4)、無法解析的輸入在 runtime(G0)
  When 以修改後的 hook 執行
  Then 每一組的結束碼與觸發的規則代號,與修改前的實作相同

Scenario: 測試隔離
  Given 執行本工單新增的測試
  Then 每個測試以 tempfile.TemporaryDirectory 作為 CLAUDE_PROJECT_DIR,並以子行程方式執行 hook
  And 臨時目錄內放一份必要的 config/agents/roster.yaml 副本
  And 不寫入共用的 var/,不開任何網路埠
```

## XAIOS-12 [M1] T00-6b 建置模式 hook 的資料目錄隔離

As a 在同一台機器上以多個工作樹並行開發本儲存庫的開發者, I want 建置模式(`AIOS_MODE` 不是 `runtime`、`assurance`)下的 `posttool_trace.py` 與 `pretool_guard.py` 完全不寫 `var/<tenant>/spool`, so that 開發期的拒絕與追蹤紀錄不會在多個工作樹之間互相混寫,也不會污染之後的產品資料。

```gherkin
Scenario: 建置模式下 trace hook 不寫 spool
  Given 一個臨時專案目錄,CLAUDE_PROJECT_DIR 指向它,AIOS_MODE 未設定
  When 以 stdin 餵入 mcp__gateway__simulate_action 的 PostToolUse 輸入並執行 posttool_trace.py
  Then 結束碼為 0
  And 臨時目錄下不存在 var/ 目錄,也沒有任何 spool 檔案

Scenario: 建置模式下守衛拒絕時不寫 spool,但仍拒絕並顯示原因
  Given 臨時專案目錄,AIOS_MODE=build,AIOS_TENANT=demo-tw-mfg
  When 以 Write 工具寫入 var/demo-tw-mfg/x.json 的 PreToolUse 輸入執行 pretool_guard.py
  Then 結束碼為 2
  And stderr 含 "DENIED by control G4"
  And 臨時目錄下不存在 var/demo-tw-mfg/spool

Scenario Outline: 非 runtime、assurance 的任何 AIOS_MODE 值都視為建置模式
  Given AIOS_MODE 為 <mode>(未設定、build、dev、空字串)
  When 執行會觸發拒絕的 pretool_guard.py 與會被追蹤的 posttool_trace.py
  Then 兩者都不在臨時專案目錄建立 var/<tenant>/spool 下的任何檔案
  And 守衛結束碼仍為 2

Scenario Outline: runtime 與 assurance 模式的 spool 行為不變
  Given AIOS_MODE 為 <mode>(runtime、assurance),AIOS_RUN_ID=r1,AIOS_TENANT=t1,臨時專案目錄
  When 執行 posttool_trace.py(tracker 工具呼叫),再執行 pretool_guard.py 觸發 G3(Bash 呼叫)
  Then var/t1/spool/r1.jsonl 存在
  And 其中有 kind=tool_call 與 kind=guard_denial 兩行,皆為合法 JSON
  And 每行含 ts、tenant_id、case_id、run_id、actor、kind、summary、data 欄位
  And 守衛結束碼為 2

Scenario: 建置模式不改變守衛的放行與拒絕決定
  Given AIOS_MODE=build
  When 分別餵入一個應放行的呼叫(Read README.md)與一個應拒絕的呼叫(Write var/x)
  Then 前者結束碼為 0 且 stderr 為空
  And 後者結束碼為 2
```
