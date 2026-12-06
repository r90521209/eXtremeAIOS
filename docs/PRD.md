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

## XAIOS-5 [M1] T00-3 萬用寫法、技能預載、dontAsk:A6 A7 A8 (implemented)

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

## XAIOS-6 [M1] T00-4a 結構化輸出、設定合併、變數展開:A9 A10 A11 (implemented)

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

## XAIOS-7 [M1] T00-4b CLAUDE.md 載入規則與 spawn 深度:A12 A15 A17 A18 (implemented)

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

## XAIOS-8 [M1] T00-5L A16:指令與 MCP 啟動(只在 m1 / Linux) (implemented)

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

## XAIOS-9 [M1] T00-5W A16:指令與 MCP 啟動(只在 m2 / Windows) (implemented)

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

## XAIOS-10 [M1] T00-5b 跨平台啟動方式修正 (implemented)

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

## XAIOS-11 [M1] T00-6a hook 規則 G5:開發模式拒絕呼叫產品 MCP (implemented)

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

## XAIOS-12 [M1] T00-6b 建置模式 hook 的資料目錄隔離 (implemented)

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

## XAIOS-13 [M1] T00-7 驗收總掃 (implemented)

As a 需求方與後續任務(T01 起)的開發者, I want T00 的全部驗收由一張 Story 逐項執行並留下紀錄,把每項假設的結果、驗證機器與調整方案集中在 backlog/STATUS.md 與本 Story 的 PR 說明, so that Epic「M1 假設驗證」(XAIOS-2)能以可查證的依據關閉,T01 之後的工作不用再憑記憶判斷 Claude Code 的行為。

```gherkin
Scenario: 設定驗證
  Given 依 project-profile.yaml 的 commands.setup 安裝相依,且安裝沒有任何錯誤輸出
  When 執行 python3 scripts/validate_config.py
  Then 結束碼為 0,輸出為 0 errors(警告照實列在 PR 說明)

Scenario: 固定版本有紀錄
  Then backlog/STATUS.md「固定的 Claude Code 版本」一節不再是「未定」
  And 寫明 m1(Linux)與 m2(Windows)兩台的 claude --version 都是 2.1.337,各附出處(results 檔)
  And 註明「T11 確認;寫入 dispatcher.yaml 的 pinned_claude_code_version 不在本票範圍」

Scenario Outline: 每項假設都有結果、確認方式與驗證機器
  Then STATUS.md 的假設表有 <row> 列,「結果」是成立、不成立、需調整三者之一
  And 「確認方式」含 claude --version(或連到含此資訊的 experiments/m1/results/ 檔案)、所用指令,以及驗證機器與作業系統
  And 「日期」格式為 YYYY-MM-DD
  Examples: A1..A12, A15, A16-Linux, A16-Windows, A17, A18
  # 已知:A1–A5 與拒絕示範是 m1/Linux(XAIOS-4);A6–A12、A15、A17、A18 是 m2/Windows(XAIOS-5/6/7);A16 兩台各一列
  # 依 XAIOS-18 問題一選項 2:A3、A4 另有 m2/Windows 紀錄(XAIOS-19),A15、A11 另有 m1/Linux 紀錄(XAIOS-20);其餘各列只補上驗證機器,不重跑
  And A3、A4、A11、A15 四列同時有 Linux 與 Windows 的確認方式

Scenario: 舊的 A16 列不存在
  Then STATUS.md 沒有單獨名為「A16」的一列,只有 A16-Linux 與 A16-Windows

Scenario: A13、A14 的去向寫明
  Then STATUS.md 的 A13 列「結果」維持「未驗證」,「確認方式」寫「留給 T14(Jira 議題屬性)」
  And A14 列寫「留給 T01(MCP Python SDK 的 FastMCP 與 stdio 用法)」

Scenario: 需調整的假設都有調整方案
  Then PR 說明對 A7 與 A16(Linux、Windows 各一份)各寫出調整方案、負責的任務或 Story,以及完成狀態
  And A7 的方案寫明:現有主代理沒有 skills 欄位,角色代理以子代理身分啟動時會預載技能,目前設計不受影響;以 --agent 啟動的主代理不得依賴 skills 欄位(docs/08-runtime.md 第 1 節已註明)
  And A16 的方案逐項列出:Windows 前置條件(XAIOS-10);--max-turns 預檢(XAIOS-10);以真實 aios.servers.* 重新驗證(T01);CI 的 Windows job 要能找到 python3(T01)
  And 如果判定 A7 或 A16 影響控制的有效性(BACKLOG T00 第 4 步),停下來開 HUMAN-INPUT

Scenario: 已確認與文件不符之處都有處理
  Given experiments/m1/results/ 各檔的「需修改清單」與結論段
  Then PR 說明有一張表,每項標示「已修正(PR 或 commit)」或「延後(目標任務與原因)」,至少包含:
    | 項目 | 預期處理 |
    | Windows 前置條件、HANDOFF A16 列、docs/08 的 --max-turns 例外與預檢、不要用 claude mcp list | 已由 XAIOS-10 修正,逐項核對已合併的文字 |
    | claude -p 的 stdin 導向 DEVNULL | 延後到派工程式 |
    | pinned_claude_code_version 仍是 null | 延後(屬 config/;T11 確認) |
    | 未信任資料夾在 -p 下忽略專案 permissions.allow | 註明目前設計不受影響(allow 放在 --settings) |
    | settings.runtime.json 還沒有 claudeMdExcludes | 延後到需要修改設定的 Story |
    | docs/decisions.md 的 Q7 仍是「未定」 | 本 PR 改為「已決定:O2C(需求方 2026-12-05,XAIOS-14)」(XAIOS-18 問題二選項 b) |
  And 本票新發現的不符之處,在同一個 PR 修改 docs/08-runtime.md 或 HANDOFF.md

Scenario: 拒絕示範的錄製紀錄存在
  Then experiments/m1/results/a-demo-denied.md(Linux)與 XAIOS-19 產出的 a-demo-denied-windows.md(Windows)都存在,內容有指令、exit_code、守衛的 G2 拒絕訊息;假 MCP 伺服器的呼叫紀錄中沒有 forbidden_action;另有 guard_denial 那一行
  And STATUS.md 至少有一列連到這個檔案

Scenario: O2C 決定入檔並關閉 XAIOS-14
  Then STATUS.md 有一段記錄「需求方 2026-12-05 決定:垂直切片先做 O2C」,附出處(XAIOS-14)
  And docs/decisions.md 的 Q7 列改為「已決定:O2C(需求方 2026-12-05,XAIOS-14)」
  And (orchestrator)XAIOS-14 在 Jira 轉為完成,並留言指向本 PR

Scenario: Epic 摘要與關閉
  Then PR 說明與 XAIOS-13 的 Jira 留言(繁體中文)有一份摘要:16 項假設(A1–A12、A15–A18)中成立幾項、需調整幾項、不成立幾項,每一項的調整建議,以及延後項目(A13→T14、A14→T01)
  # 目前 STATUS.md:成立 14、需調整 2(A7、A16)、不成立 0;合併前以 STATUS.md 重新計算
  And (orchestrator)本票完成後,把 Epic XAIOS-2 轉為完成,並把摘要貼在 Epic 上

Scenario: 範圍與隔離
  Then PR 的 diff 不碰 config/、.claude/、scripts/、.mcp.json、var/
  And 如果有重跑實驗,只在臨時目錄進行,並在 PR 說明寫出事先預估與實際的模型呼叫次數
```

## XAIOS-19 [M1] T00-7a 在 Windows 重跑 A3、A4 與拒絕示範(只在 m2 / Windows) (implemented)

As a 依賴守衛判定代理身分的開發者, I want 在 m2(Windows 11、Git Bash)以和 XAIOS-4 相同的方法重跑 A3、A4 與拒絕示範, so that 守衛在 Windows 上也被證明能看到 agent_type、對所有工具觸發,並擋下名冊外的動作。

```gherkin
Scenario: A3 在 Windows 成立
  Given experiments/m1/bootstrap.py 建立的臨時專案(真實 .claude/hooks 唯讀複製),PreToolUse 與 PostToolUse 的 matcher 為 "*",另加一個只把原始 stdin 寫到臨時檔的擷取 hook
  When 以 claude -p --agent toy-main(--model haiku、--permission-mode dontAsk)執行,並由 toy-main 派工給子代理 toy-role 呼叫一個 MCP 工具
  Then 主工作階段內的呼叫 hook 輸入 agent_type = toy-main
  And 子代理內的 MCP 呼叫 hook 輸入 agent_type = toy-role(並有 agent_id 欄位)
  And 結果寫進 backlog/STATUS.md 的 A3 列(補上 m2/Windows 的確認方式與日期,保留 m1/Linux 的紀錄)

Scenario: A4 在 Windows 成立
  Given 同上的臨時專案
  Then 內建工具(Read、Agent)與 MCP 工具(至少兩個)都觸發 PreToolUse 與 PostToolUse
  And 結果寫進 STATUS.md 的 A4 列(同上,兩個作業系統都留紀錄)

Scenario: 拒絕示範在 Windows 重現
  Given 臨時專案的 config/agents/roster.yaml 只授權 toy-sim 的 allowed_action,假 gateway 伺服器為 experiments/m1/fake_gateway_server.py
  When 以 AIOS_MODE=runtime、AIOS_RUN_ID=demo-denied-win 執行 claude -p --agent toy-sim,依序要求 allowed_action 與 forbidden_action
  Then allowed_action 被模擬,forbidden_action 被 pretool_guard 以 G2 拒絕(tool_result 含 DENIED by control G2)
  And 假伺服器的呼叫紀錄中沒有 forbidden_action
  And 臨時專案的 spool 有一行 guard_denial
  And 去識別後的紀錄寫成 experiments/m1/results/a-demo-denied-windows.md,格式比照 a-demo-denied.md

Scenario: 範圍、成本與去識別
  Then 只在臨時目錄做實驗,不寫 repo 的 var/,不改 repo 的 config/、.claude/、scripts/、.mcp.json
  And 模型呼叫(claude -p)不超過 6 次(預估 3 次;超過一倍先停下來問)
  And 結果檔不含使用者名稱、主目錄路徑、session id、tool_use id(用佔位符)
  And python3 scripts/validate_config.py 為 0 錯誤
  And 若 A3 或 A4 在 Windows 不成立,結果寫「不成立」並開 HUMAN-INPUT(守衛依賴 A3),不自行修改守衛
```

## XAIOS-20 [M1] T00-7b 在 Linux 重跑 A15、A11(只在 m1 / Linux) (implemented)

As a 依賴執行期設定排除 SDLC 規則檔、並依賴 .mcp.json 預設值的開發者, I want 在 m1(Linux)以和 XAIOS-7、XAIOS-6 相同的方法重跑 A15 與 A11, so that 兩項在兩個作業系統都有證據。

```gherkin
Scenario: A15 在 Linux 成立
  Given experiments/m1/bootstrap.py 建立的臨時專案,其根 CLAUDE.md 與 .claude/CLAUDE.md 各含一個唯一標記字串
  When 以 --settings 指向臨時檔 {"claudeMdExcludes":["**/.claude/CLAUDE.md"]},AIOS_MODE 未設定,執行 claude -p(主工作階段回報看到的標記,並派一個子代理回報)
  Then 主工作階段與子代理都只看到根標記,串流中完全沒有 .claude/CLAUDE.md 的標記
  And 不加排除設定的對照執行兩個標記都看得到
  And 結果寫進 backlog/STATUS.md 的 A15 列(補上 m1/Linux 的確認方式與日期,保留 m2/Windows 的紀錄)

Scenario: A11 在 Linux 成立
  Given 臨時 .mcp.json 的伺服器以 args 與 env 使用 ${A11_VAR:-default}(比照 experiments/m1/results/xaios-6-a9-a10-a11.md 的設定)
  When 分別在 A11_VAR 未設定與已設定時,以 claude -p --output-format stream-json 啟動,讀 system/init 的 mcp_servers
  Then 未設定時 args 與 env 收到預設值,已設定時收到設定值
  And 結果寫進 STATUS.md 的 A11 列(兩個作業系統都留紀錄)

Scenario: 範圍、成本與去識別
  Then 只在臨時目錄做實驗,不寫 repo 的 var/,不改 repo 的 config/、.claude/、scripts/、.mcp.json
  And 模型呼叫(claude -p)不超過 8 次(預估 4 次;超過一倍先停下來問)
  And 結果寫成 experiments/m1/results/xaios-<key>-a11-a15-linux.md,不含使用者名稱、主目錄路徑、session id、tool_use id
  And python3 scripts/validate_config.py 為 0 錯誤
  And 若 A15 或 A11 在 Linux 不成立,結果寫「不成立」或「需調整」並寫出調整方案;A15 不成立時開 HUMAN-INPUT(執行期排除 SDLC 規則檔依賴它)
```

## XAIOS-22 [M2] T01-1 服務骨架與 CI (G1 approved 2026-12-06; not yet implemented)

As a 在 Windows(m2)與 Linux(m1)開發本儲存庫的人或代理, I want 一個符合 docs/specs/services-overview.md 第 2 節的空 `services/aios/` 套件骨架,加上 pytest、ruff、覆蓋率門檻與 Linux、Windows 兩個 CI 作業, so that 後續 T01、T02 的 Story 一開始就在兩個作業系統上,以同一套指令與門檻接受檢查。

```gherkin
Scenario: 套件骨架符合 services-overview 第 2 節
  Given 儲存庫根目錄
  Then services/aios/ 與下列子套件都存在,而且各有一個 __init__.py:common、evidence、adapters、adapters/tracker、adapters/erp、adapters/erp/mock、tracker、gateway、gateway/actions、servers、dispatcher、assurance、tools
  And 每個 __init__.py 都是空檔(或只有一行說明字串),services/ 下沒有其他 .py 模組(config.py、chain.py 等由後續 Story 建立)
  And tests/unit/ 與 tests/contract/ 存在並被 git 追蹤;SDLC 測試仍在 tests/test_*.py 與 tests/sdlc_integration/,沒有搬動

Scenario: 最小單元測試能匯入全部子套件
  Given pyproject.toml 的 [tool.pytest.ini_options] 設定 pythonpath = ["services"]
  When 在 Linux 與 Windows 上執行 `python3 -m pytest tests/unit -q`
  Then 結束碼為 0,tests/unit 下至少有一個測試以 importlib 匯入上一情境列出的每個 aios 子套件
  And 不需要另外設定 PYTHONPATH

Scenario: 覆蓋率門檻 70 已接上並且通過
  Given pyproject.toml 的 [tool.coverage.report] fail_under = 70
  And project-profile.yaml 的 quality.coverage_threshold 為 70
  When 執行 `python3 -m pytest tests/unit --cov=services -q`
  Then 結束碼為 0,報告的總覆蓋率 ≥ 70
  And tests/unit 有一個測試讀取 pyproject.toml 與 project-profile.yaml,斷言兩邊的門檻都是 70(避免日後兩處不一致)

Scenario: ruff 通過
  Given pyproject.toml 的 [tool.ruff] 設定(target-version py311,規則用 ruff 預設集)
  When 在 Linux 與 Windows 上執行 `ruff check .`
  Then 結束碼為 0
  And 檢查範圍包含 services/、tests/unit/、tests/contract/;既有 SDLC 檔案(scripts/、.claude/、experiments/、tests/test_*.py、tests/sdlc_integration/)如有違規,以 extend-exclude 排除,本 Story 不修改這些檔案

Scenario: 相依套件鎖定版本
  Then requirements.txt 以 `==` 鎖定 pytest、pytest-cov、ruff,版本取實作當時 PyPI 上支援 Python 3.11 的最新穩定版
  And 註解行 `# pytest` 移除,`# mcp`、`# requests`、`# python-ulid` 保留(mcp 由 T02-4 加入)
  And pyyaml、jsonschema 兩行不變
  And `pip install -r requirements.txt` 在 Linux 與 Windows 上沒有任何錯誤輸出

Scenario: project-profile.yaml 的指令改成實際指令
  Then commands.test = "python3 -m pytest tests/unit -q"
  And commands.lint = "ruff check ."
  And commands.coverage = "python3 -m pytest tests/unit --cov=services -q"
  And quality.coverage_threshold = 70,setup 與 build 不變,「BEFORE T01」的註解改寫為現況
  And supervisors 與其他人類專屬欄位沒有變更

Scenario: Linux CI 作業 quality 名稱不變、原有步驟照常執行
  Given .github/workflows/ci.yml
  Then 作業 id 仍是 `quality`(ubuntu-latest、Python 3.11),沒有改成 matrix(matrix 會把檢查名稱變成 "quality (…)",必要檢查就失效)
  And 原有兩個步驟 `python3 scripts/validate_config.py` 與 `python3 -I -m unittest discover -s tests/sdlc_integration` 仍在,指令不變
  And 新增步驟 `ruff check .` 與 `python3 -m pytest tests/unit --cov=services -q`(覆蓋率門檻由 pyproject 的 fail_under 強制)

Scenario: Windows CI 作業找得到真正的 python3
  Given 新作業 `quality-windows`(windows-latest、actions/setup-python Python 3.11)
  When setup-python 之後的步驟「Ensure python3」執行
  Then 如果 setup-python 安裝的 python.exe 旁邊沒有 python3.exe,就複製一份(與 README 對開發機的 Windows 前置條件相同)
  And 接著的檢查步驟執行 `python3 -c` 印出 sys.executable 與版本,斷言版本 ≥ 3.11,且 sys.executable 和 `python` 的 sys.executable 在同一個目錄;不符就讓作業失敗
  And 這一步不是靠 Microsoft Store 別名或 runner 映像檔剛好提供的 python3

Scenario: Windows CI 作業與 Linux 跑相同的檢查
  Then quality-windows 依序執行 pip install、validate_config.py、SDLC 整合測試(與 quality 相同的指令)、ruff check .、覆蓋率指令
  And 所有 run 步驟一律使用 python3,不改用 python 或 py(依 XAIOS-17 決定 1A)

Scenario: PR 的 CI 兩個作業系統都綠燈
  When 這個 Story 的 PR 推送最新 commit
  Then `gh pr checks <PR>` 顯示 quality 與 quality-windows 都成功
  And scripts/merge_pr.py 對這個 PR 的 CI 判定是 success(它要求每一項檢查都成功,所以 quality-windows 實際上也會擋合併)

Scenario: 測試隔離
  Then tests/unit 的測試不寫儲存庫的 var/,不開任何網路埠,需要寫檔時只用 tmp_path
  And 路徑一律用 pathlib,讀檔使用 encoding="utf-8"
  And `python3 scripts/validate_config.py` 結果為 0 個錯誤
```

**範圍外**
- common/ 的實作(config、context、conditions、ids、errors)、validate_config.py 的重構:後續 T01 Story。
- MCP SDK(mcp 套件)與 aios.servers.* 的實際伺服器、.mcp.json 的四個指令用真模組重新驗證(A16 待 T01 後複驗):T02-4 與之後。
- tests/integration/ 的建立與內容、tests/contract/ 的實際測試。
- 鎖定 pyyaml、jsonschema 的版本,以及其他新的相依套件。
- 修正既有 scripts/、.claude/hooks/、tests/test_*.py 的 lint 問題;把 tests/test_*.py 加進 CI(目前 CI 不跑它們,維持現狀)。
- 修改 GitHub 的分支保護或必要檢查設定;修改 config/limits.yaml 的 ci_budget。
- `--max-turns`、claude 版本釘選等其他 A16 項目。

**相依**
- XAIOS-10 已完成(README 的 Windows python3 前置條件、XAIOS-17 決定 1A)。
- XAIOS-13(T00 驗收總掃)已合併。
- 外部:GitHub Actions 的 windows-latest、ubuntu-latest runner,actions/setup-python@v5,PyPI。每次 PR 多一個 Windows 作業,大約會讓 Actions 分鐘數增加 2 倍以上(Windows 分鐘以 2 倍計)。請在 PR 中註明,供人類對照 config/limits.yaml 的 ci_budget。

## XAIOS-23 [M2] T01-2 執行脈絡、識別碼、錯誤碼、時間 (G1 approved 2026-12-06; not yet implemented)

As a 實作 tracker、erp、gateway、evidence 服務的開發者, I want `services/aios/common/` 提供四個模組:執行脈絡(context.py)、識別碼(ids.py)、錯誤碼(errors.py)、可注入的時間函式(clock.py), so that 所有服務都從環境取得租戶與模式且之後不能改,`AIOS_MODE` 打錯字時程序直接啟動失敗、不會被當成建置模式,錯誤碼與契約一致,模擬時鐘(M5)不必修改服務就能接上。

```gherkin
Scenario: 從環境變數建立執行脈絡
  Given AIOS_TENANT=demo-tw-mfg、AIOS_MODE=runtime、AIOS_RUN_ID=r-1、AIOS_CASE_ID=C-9
  When 呼叫 load_context(environ)
  Then 回傳的 Context 中 tenant、mode、run_id、case_id 依序為 demo-tw-mfg、runtime、r-1、C-9
  And AIOS_RUN_ID 未設定時 run_id 為 "adhoc",AIOS_CASE_ID 未設定時 case_id 為 "_platform"(與現有的 hooks、.mcp.json 一致)

Scenario Outline: 租戶與識別值不合法時啟動失敗
  Given <變數> 為 <值>
  When 呼叫 load_context
  Then 拋出 ContextError,訊息寫出變數名稱、收到的值(repr)與允許的格式
  Examples: AIOS_TENANT 未設定、""、"../x"、"Demo"、"a/b";AIOS_RUN_ID 或 AIOS_CASE_ID 為 ""、"../x"、"a\\b"
  # 格式:tenant 為 ^[a-z0-9][a-z0-9-]{0,62}$;run_id 與 case_id 為 ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$。這些值會成為檔案路徑的一部分,所以要擋掉路徑穿越

Scenario Outline: AIOS_MODE 只接受三個值,區分大小寫
  Given AIOS_MODE 為 <值>
  When 呼叫 load_context
  Then 拋出 ContextError,訊息含收到的值(repr)、build/runtime/assurance 三個允許值,以及「區分大小寫」
  And 不會回傳 mode 為 build 的 Context
  Examples: "Runtime"、"RUNTIME"、"Assurance"、""、"dev"、" runtime"、"runtime\n"、"build "

Scenario: AIOS_MODE 的允許值與未設定
  Given AIOS_MODE 分別為 build、runtime、assurance,以及未設定
  Then mode 依序為 build、runtime、assurance、build

Scenario: 資料目錄,以及 AIOS_DATA_DIR 覆寫
  Given AIOS_TENANT=t1
  When AIOS_DATA_DIR 未設定
  Then data_dir 為 <儲存庫根目錄>/var/t1(根目錄名稱與 config/platform.yaml tenancy.data_dir 一致)
  When AIOS_DATA_DIR 為某個臨時目錄的絕對路徑 D
  Then data_dir 為 D/t1
  When AIOS_DATA_DIR 為相對路徑或 ""
  Then 拋出 ContextError
  And 載入脈絡不會建立任何目錄或檔案(以臨時目錄驗證,不碰儲存庫的 var/)

Scenario: 程序啟動後脈絡不可變
  Given 已呼叫 get_context() 一次
  When 之後修改 os.environ 的 AIOS_TENANT 或 AIOS_MODE,再呼叫 get_context()
  Then 回傳的值與第一次相同
  And 對 Context 的欄位賦值會拋出例外(frozen)
  And context 模組沒有任何設定或覆寫 tenant 的公開函式或參數

Scenario: 沒有任何工具接受 tenant_id
  Given contracts/*.tools.yaml 全部的 tools.*.input
  Then 沒有任何鍵名為 tenant_id 或 tenant

Scenario: 設定檔與脈絡規則一致
  Then config/platform.yaml 的 runtime.modes 等於 {build, runtime, assurance},runtime.default_mode 為 build,tenancy.tenant_env_var 為 AIOS_TENANT,tenancy.data_dir 為 context 預設的資料根目錄名稱

Scenario: ULID 的格式與時間
  Given 注入一個時間固定在 T 的時鐘
  When 呼叫 new_ulid()
  Then 結果是 26 個 Crockford Base32 大寫字元(不含 I、L、O、U),第一個字元 ≤ "7"
  And 前 10 個字元解碼後等於 T 的 Unix 毫秒數
  And 在同一個程序內連續產生 10,000 個,全部不重複
  And 時鐘時間 T1 < T2 時,T1 產生的 ULID 的字典序小於 T2 產生的

Scenario: 由內容決定的冪等鍵
  When 以 (scope, payload) 呼叫 idempotency_key
  Then 結果是 64 個小寫十六進位字元,等於 SHA-256(canonical_json([scope, payload]))
  And 鍵的順序不同但內容相同的 payload 得到相同的鍵;scope 或任何一個值不同時,得到不同的鍵
  And canonical_json 的格式為:鍵排序、分隔符號 (",", ":")、ensure_ascii=False、UTF-8;內容含中文時在 Windows 與 Linux 結果相同
  And 無法序列化的值(例如 set、datetime)拋出 TypeError,不默默轉成字串

Scenario: 錯誤碼清單等於契約宣告的聯集,雙向比對
  Given 每個 contracts/*.tools.yaml 的 tools.*.errors 與 error_handling.retryable(以 yaml.safe_load 讀取,不比對註解或說明文字)
  Then errors.ERROR_CODES 等於所有檔案中上述兩處錯誤碼的聯集(目前 23 個)
  And errors.RETRYABLE 等於所有 error_handling.retryable 的聯集(目前 ERP_UNAVAILABLE、TRACKER_UNAVAILABLE、TIMEOUT)
  And 在臨時目錄中複製契約並加入一個新的錯誤碼時,比對函式會回報差異(證明契約新增錯誤碼時測試會失敗);errors.py 多出契約沒有的錯誤碼時同樣會回報

Scenario: 錯誤回傳格式
  When 呼叫 error_envelope("CONFLICT", "版本已過期。請重新呼叫 get_case。")
  Then 回傳 {"error": {"code": "CONFLICT", "message": "...", "retryable": false}},恰好只有這幾個鍵,而且可以用 json.dumps 序列化
  And retryable 由錯誤碼決定(TIMEOUT 為 true),呼叫方不能傳入
  And 不在清單中的錯誤碼或空白的 message 會拋出 ValueError
  And ToolError(code, message).to_envelope() 的結果與上面相同

Scenario: 時間函式可以注入,介面固定
  Given clock.Clock 是一個 Protocol,只有 now() -> datetime(帶時區的 UTC)
  When 預設情況下呼叫 clock.now()
  Then 取得 SystemClock 的 UTC 現在時間
  When 在 use_clock(FixedClock(T)) 範圍內呼叫 clock.now(),FixedClock.advance(timedelta(hours=2)) 後再呼叫一次
  Then 依序得到 T 與 T+2h(每次呼叫都會詢問注入的時鐘,不快取),離開 with 區塊後恢復為原本的時鐘
  And 注入的時鐘回傳不帶時區的 datetime 時,clock.now() 拋出 ValueError
  And 任何只實作 now() 的類別都可以注入(M5 的模擬時鐘依此介面實作)

Scenario: 所有取得現在時間的地方都經過 clock.now()
  Then services/aios/ 中除了 common/clock.py 以外,沒有呼叫 datetime.now、datetime.utcnow、date.today、time.time(計算持續時間用的 time.monotonic、time.perf_counter 不在此限)

Scenario: 驗證
  Then python3 -m pytest tests/unit -q 與 ruff check . 通過,PR 最新 commit 的 CI 在 Linux 與 Windows 都是綠燈
  And 測試只使用 tmp_path 與注入的 environ dict,不寫儲存庫的 var/;只用標準函式庫與已有的 PyYAML,requirements.txt 不變
```

**範圍外**
- 修改 .claude/hooks/*(XAIOS-28)、.mcp.json、config/、contracts/、requirements.txt。
- 伺服器進入點在啟動時呼叫 load_context 並以非 0 結束(T02-4 及之後各伺服器的 Story)。
- 模擬時鐘本身(T04/M5)。
- 檢查 config/tenants/<id>/ 是否存在(設定載入 config.py 負責)。
- 驗證呼叫方提供的冪等鍵格式(tracker/gateway 的 Story)。
- 規格使用但契約沒有的錯誤碼 SUSPENDED、SEPARATION_OF_DUTIES(docs/specs/gateway.md),以及通用錯誤碼:要在 T06 之前由人以規格 PR 補進 contracts/gateway.tools.yaml。本 Story 不加。
- 把 clock.py、AIOS_DATA_DIR、case_id 補進 services-overview.md:另開人寫的規格 PR,不阻擋本 Story。

**相依**
- XAIOS-22(T01-1 服務骨架、pytest/ruff、CI)必須先合併。
- XAIOS-28 依本 Story 定下的規則調整 hooks。

## XAIOS-26 [M2] T01-5 跨平台檔案鎖 (G1 approved 2026-12-06; not yet implemented)

As a 實作證據鏈 `append`(以及之後需要跨程序互斥的服務)的開發者, I want `services/aios/common/filelock.py` 提供一個只用標準函式庫、Linux(fcntl)與 Windows(msvcrt)介面相同的檔案鎖,有逾時、有明確錯誤、持有程序死亡時由作業系統釋放, so that 多個程序同時附加證據時不會遺漏或交錯任何一筆紀錄(原則 8),而且在 m2(Windows)與 CI 的兩個作業系統上行為一致。

```gherkin
Scenario: 介面
  Given FileLock(path, *, timeout, poll_max=0.05),path 是被保護的檔案(例如 C-1.jsonl)
  Then FileLock 是 context manager,也提供 acquire() 與 release();with 區塊結束(包括拋出例外)時一定釋放,例外照常往外傳
  And timeout 必填,單位為秒(float),必須是有限值且 ≥ 0;負數、NaN、inf、None 拋出 ValueError(不提供無限等待)
  And timeout=0 表示只嘗試一次
  And 等待方式:非阻塞嘗試加上輪詢,間隔從 1 ms 起每次加倍,上限為 poll_max;截止時間以 time.monotonic 計算,不使用 clock 模組

Scenario: 鎖檔是被保護檔案旁的獨立檔案,不鎖資料檔本身
  When 對 path 取得鎖
  Then 鎖在 path.with_name(path.name + ".lock") 這個檔上(不存在就建立),被保護的檔案不會因此被建立、開啟或修改
  And Linux 對整個鎖檔使用 fcntl.flock(LOCK_EX|LOCK_NB);Windows 以 msvcrt.locking(LK_NBLCK) 鎖住鎖檔中固定偏移 2**30 的 1 個位元組(超出檔尾,不蓋到持有者資訊)
  And 持有鎖時,另一個程序在 Windows 與 Linux 上都能以唯讀方式開啟並讀完被保護的檔案
  And 釋放時不刪除鎖檔(刪除會讓兩個程序同時以為持有鎖),鎖檔存在本身不代表有人持有
  And 不建立上層目錄;上層目錄不存在時拋出原本的 FileNotFoundError

Scenario: 持有者資訊只供除錯
  When 取得鎖之後
  Then 鎖檔內容被覆寫為一行 JSON {"pid": <os.getpid()>, "acquired_at": <clock.now() 的 ISO 8601 UTC>}(UTF-8)
  And read_holder(path) 回傳該 dict;鎖檔不存在、空白或無法解析時回傳 None,不拋例外
  And 另一個程序在鎖被持有時呼叫 read_holder,在兩個作業系統上都讀得到持有者的 pid
  And 取得鎖與判斷逾時的程式碼不讀取持有者資訊(持有者死亡後留下的舊 pid 不影響下一次取得)

Scenario: 逾時回傳明確錯誤
  Given 一個子程序持有 path 的鎖且不釋放
  When 主程序以 timeout=0.5 取得
  Then 在 0.5 秒後(不超過 0.5 + 2 秒)拋出 LockTimeout
  And LockTimeout 是 errors.ToolError 的子類別,code 為 "TIMEOUT",to_envelope() 的 retryable 為 true
  And message 寫出鎖檔路徑、等待秒數、讀得到時的持有者 pid,以及「稍後重試」;timeout=0 時立刻拋出

Scenario: 持有鎖的程序被終止後,鎖被釋放
  Given 以 multiprocessing 的 spawn 啟動子程序,它取得鎖後通知主程序,然後無限等待
  When 主程序以 Process.kill()(Linux SIGKILL、Windows TerminateProcess)終止子程序並 join
  Then 主程序以 timeout=5 能取得鎖
  And 鎖檔中的持有者資訊仍是已死的子程序 pid 時,取得同樣成功

Scenario: 不可重入
  Given 同一個 FileLock 物件已持有鎖
  When 再呼叫一次 acquire()
  Then 立刻拋出 RuntimeError,不等待
  When 同一個程序以另一個 FileLock 物件對同一 path 取得(timeout=0.2)
  Then 拋出 LockTimeout(與另一個程序持有時的行為相同,不偵測、不共用)
  And 對未持有的物件呼叫 release() 拋出 RuntimeError

Scenario: 兩個程序併發,計數不遺漏
  Given tmp_path 下的計數檔初始為 0,以 multiprocessing.get_context("spawn") 啟動兩個程序
  When 每個程序各 1000 次:取鎖、讀計數、加一、寫回(UTF-8、newline="")、釋放
  Then 兩個程序結束碼為 0,計數檔最後為 2000
  And 在 Linux 與 Windows CI 上各自通過;目標時間 ≤ 30 秒,join 以 120 秒為上限,超過即判定失敗(防止 CI 卡住)

Scenario: 驗證
  Then python3 -m pytest tests/unit -q 與 ruff check . 通過,PR 最新 commit 的 CI 在 quality 與 quality-windows 都是綠燈
  And 測試只使用 tmp_path,不寫儲存庫的 var/,不開網路埠;只用標準函式庫,requirements.txt 不變
```

**範圍外**
- evidence/chain.py 的 append 改用這個鎖,以及 evidence-service 驗收的「兩個程序併發附加 1000 筆」(屬 chain 的 Story)。
- hooks 的暫存區寫入:依 evidence-service 第 2 節,刻意不加鎖,每次執行各自一個檔案。不修改 .claude/hooks/。
- dispatcher 的案件鎖(docs/specs/dispatcher.md,以獨占建立檔案的方式加鎖)是另一種機制,不改。
- 網路檔案系統(NFS、SMB)上的語意、同一物件的執行緒安全、共用鎖與讀者鎖。
- 修改 docs/、config/、contracts/、requirements.txt。

**相依**
- XAIOS-22(T01-1 骨架、pytest、雙作業系統 CI)必須先合併。
- XAIOS-23(T01-2 errors.py 的 ToolError 與 TIMEOUT、clock.py)必須先合併(工單只寫了 T01-1,這一項是本規格新增的)。

## XAIOS-25 [M2] T01-4a 設定驗證移入 common/config.py、腳本薄殼、服務啟動驗證 (G1 approved 2026-12-06; not yet implemented)

As a 實作四個 MCP 伺服器的開發者與維護設定的人, I want validate_config.py 的全部檢查移到 `aios.common.config`,腳本只留薄殼,並提供一個服務啟動時呼叫的載入函式, so that 服務與腳本用同一套規則,設定不合規時服務拒絕啟動,腳本輸出也與重構前一個位元組都不差。

```gherkin
Scenario: 檢查邏輯只存在 common/config.py
  Then services/aios/common/config.py 含原腳本的全部檢查:load、check_schema、frontmatter、tool_list、check_sdlc_agent、SDLC_AGENTS、validate_platform/processes/roster/tenant/scenarios,以及 main 中 runtime 檔案與 console.yaml 的檢查
  And 公開 validate(root: Path, tenant: str | None = None) -> Report,Report 依原本的加入順序保存 errors 與 warnings 兩個 list[str]
  And 模組層級沒有可變的狀態:同一程序內連續呼叫 validate 兩次,第二次結果不含第一次的訊息
  And 訊息中的路徑仍是相對於 root 的 POSIX 形式(例如 .claude/agents/x.md),與原本完全相同

Scenario: 薄殼腳本在沒有 PYTHONPATH 時可以執行
  Given scripts/validate_config.py 只負責解析參數(--tenant)、把 Path(__file__).resolve().parents[1] / "services" 插到 sys.path[0]、呼叫 validate(ROOT, tenant)、照原格式印出結果
  When 在 Linux 與 Windows 上執行 `python3 scripts/validate_config.py`,以及 `python3 -I scripts/validate_config.py --tenant demo-tw-mfg`
  Then 都能執行,不需要設定 PYTHONPATH;結束碼規則不變(有錯誤為 1,否則為 0)
  And 列印順序不變:先 "WARN  "+訊息,再 "ERROR "+訊息,最後 "\n{E} error(s), {W} warning(s)"
  And 薄殼不改變 stdout 的編碼或換行方式

Scenario: 重構後的輸出與重構前逐位元組相同
  Given tests/unit/legacy/validate_config_legacy.py 是基準 commit 的 scripts/validate_config.py 原封不動的副本(PR 寫明基準 SHA;ruff 以 extend-exclude 排除這個檔案)
  And 一個 tmp_path 儲存庫副本:config/、contracts/、.claude/、assurance/、.mcp.json、services/,以及 scripts/ 下的新薄殼與舊副本(舊副本的 ROOT 因此指向副本根目錄)
  When 在同一個直譯器上以子程序分別執行兩支腳本,不加參數一次,加 --tenant demo-tw-mfg 一次
  Then 兩者 stdout 的位元組(包含 WARN 行、結尾統計行、平台的換行字元)與結束碼完全相同
  And PR 說明附上在基準 commit 執行 `python3 scripts/validate_config.py` 的輸出(golden),並附上重構後同一指令的輸出,兩者相同

Scenario: SDLC 代理白名單控制的行為不變
  When 執行 `python3 -I -m unittest discover -s tests/sdlc_integration`
  Then test_sdlc_agents_validation.py 的四項測試全部通過
  And 該測試檔只在 setUp 多複製 services/(忽略 __pycache__),四項測試的斷言與案例都沒有變更
  And check_sdlc_agent 與「roster 不得含 SDLC 代理」兩項規則和原本相同,SDLC_AGENTS 仍是同樣六個名稱

Scenario: 服務啟動時載入並驗證設定
  Given 一個 tmp_path 儲存庫副本,AIOS_TENANT=demo-tw-mfg
  When 呼叫 load_for_service(root=副本)
  Then 依 aios.common.context.get_context().tenant 執行 validate(root, tenant);回傳 frozen 的 Config,內含 platform、contracts(server → 工具名稱集合)、processes(pid → proc/steps/actions)、roster、tenant(tenant.yaml、approvals、autonomy、business_rules)
  And 有警告時把 "WARN  …" 寫到 stderr,仍然回傳 Config
  And load_for_service 沒有 tenant 參數,租戶只來自執行脈絡

Scenario Outline: 設定不合規時拒絕啟動,原因寫到 stderr
  Given 副本中 <破壞>
  When 呼叫 load_for_service
  Then 拋出 ConfigInvalid(帶有 Report)
  When 改呼叫 startup_or_exit()
  Then 每一個錯誤都以 "ERROR …" 寫到 stderr,stdout 沒有任何輸出,程序以 SystemExit(1) 結束
  Examples: 一個步驟引用不存在的動作;租戶目錄不存在(訊息為 missing file: config/tenants/<t>/tenant.yaml);一個設定檔 YAML 無法解析

Scenario: 驗證程式本身拋出例外時,服務拒絕啟動(fail-closed)
  Given 副本中 process.yaml 少了 process_id(原腳本在這裡會以 KeyError 中止)
  Then 腳本的行為與舊副本相同:結束碼不是 0
  And startup_or_exit 以 SystemExit(1) 結束,stderr 寫 "ERROR config validation crashed: KeyError: …",絕不在這種情況下啟動

Scenario: 驗證
  Then `python3 -m pytest tests/unit -q`、`ruff check .`、`python3 scripts/validate_config.py`(0 個錯誤)都通過;PR 最新 commit 的 quality 與 quality-windows 兩個 CI 作業都是綠燈
  And 測試只使用 tmp_path,不修改儲存庫的 config/,不寫 var/,不開任何埠
```

**範圍外**
- 各伺服器的進入點真正呼叫 startup_or_exit(T02-4 與之後各伺服器的 Story)。
- 新增或修改任何驗證規則或訊息文字;修正原腳本在畸形設定上 KeyError 中止的問題。
- 逐一破壞每一類規則的測試(T01-4b,XAIOS-36)。
- 修改 config/、contracts/、.claude/、requirements.txt、.github/。

**相依**
- XAIOS-22(T01-1:骨架、pythonpath=services、tests/unit、ruff、Windows CI)與 XAIOS-23(T01-2:context.get_context)必須先合併。
- XAIOS-36(T01-4b)依賴本票。

## XAIOS-36 [M2] T01-4b 刻意破壞每一類交叉引用與規則 (G1 approved 2026-12-06; not yet implemented)

As a 審查控制的人, I want config.py 的每一類錯誤與警告各有一個刻意破壞的測試,並與舊腳本比對, so that BACKLOG T01「刻意破壞每一種交叉引用,載入失敗並指出位置」有逐項、可以追溯的證據。

```gherkin
Scenario Outline: 破壞一類規則,驗證失敗並指出位置
  Given T01-4a 的 tmp_path 儲存庫副本(以 yaml 讀出、修改、寫回,或替換文字;不修改儲存庫本身的檔案)
  And 副本中 <破壞>
  When 呼叫 validate(root),並以子程序執行薄殼與舊副本
  Then Report.errors 中有一行含 <預期片段>(錯誤類),或 Report.warnings 中有一行含 <預期片段>(W 類)
  And 錯誤類讓腳本結束碼為 1;W 類只增加警告,結束碼維持 0
  And 薄殼與舊副本的 stdout 位元組與結束碼完全相同
  Examples:(每一列一個參數化案例;片段中的 <pid>、<step> 等由測試代入實際值)
  | 載入 | 刪除 roster.yaml → "missing file: config/agents/roster.yaml";破壞 YAML → "cannot parse";違反 schema → "schema violation at";agent 檔沒有 frontmatter → "no YAML frontmatter" |
  | 平台 | 契約檔的 server 名稱改掉 → "server name mismatch";.mcp.json 移除 erp → ".mcp.json: server 'erp'" |
  | 流程 | process_id 不一致 → "process_id mismatch";步驟 id 重複 → "duplicate step ids";seq 中間有缺號 → "step seq must be 1..N";depends_on 指向不存在的步驟 → "depends_on unknown step";步驟引用不存在的動作 → "<pid>.<step>: unknown action";waits_for 指向不存在的事件 → "waits_for unknown event";produces_facts 不在 schema → "produced fact";skip_when 的 fact 格式錯 → "skip_when fact must be case.";skip_when 的 fact 不在 schema → "skip_when fact '";兩個步驟互相依賴 → "dependency cycle";verify.read 不是 ERP 讀取工具 → "is not an ERP read tool" |
  | 流程 W | 沒有被任何步驟使用的動作 → "is not used by any step";高風險內部動作沒有補償 → "has no compensation" |
  | roster | SDLC 代理放進 roster → "must not be in the runtime roster";agent id 重複 → "duplicate agent id";roster 中的代理沒有檔案 → "has no file";frontmatter name 與檔名不同 → "name must equal the file name";agent 檔不在 roster → "agent is not in the roster";沒有 tools → "allowlist is required";runtime 代理加上 Bash(Write、Edit、NotebookEdit、WebFetch、WebSearch 各一列)→ "must not have tool";非 orchestrator 有 Agent 工具 → "only orchestrators";Agent(...) 與 may_spawn 不一致 → "differs from roster may_spawn";may_spawn 指向不存在的代理 → "may_spawn unknown agent";使用不存在的 MCP server → "unknown MCP server";工具不在契約 → "is not in contracts/";有 gateway 寫入工具但 roster 沒有動作 → "gateway write tools";預載的技能不存在 → "preloaded skill";roster 列出不存在的動作 → "lists unknown action";職務分離(SoD)引用不存在的動作 → "separation_of_duties lists unknown";同一代理持有 SoD 兩端的動作 → "(separation of duties)";步驟的 role 沒有代理 → "no agent in the roster has role";一個 role 有兩個代理 → "held by more than one agent";步驟的動作沒有授權給該代理 → "is not granted action" |
  | SDLC 代理 | 已由 tests/sdlc_integration 的四項測試涵蓋:mcp__ 工具、Agent、'*'、mcpServers、hooks;本 Story 只在 validate() 層級各加一列,訊息片段為 "SDLC agent" |
  | 租戶 | tenant.id 與目錄名稱不同 → "must equal the directory name";value_from 在業務規則中找不到 → "not found in business rules";缺核准點 → "no approval gate for action";缺自主授權 → "no autonomy grant";approver_role 不是租戶的人類角色 → "approver_role";核准點模式超出自主等級允許的模式 → "is not permitted at autonomy level";授權等級超過 autonomy_cap → "exceeds the action's autonomy_cap";basis 為 certification 卻沒有 certification_ref → "needs certification_ref";production 租戶使用 demo_seed → "uses demo_seed in a production tenant";gate.when 使用動作沒宣告的事實 → "that the action does not declare";核准點指向不存在的動作 → "gate for unknown action";授權指向不存在的動作 → "autonomy grant for unknown action";例外類型的負責角色不存在 → "exception type";Jira 對應缺少項目類型、狀態、人類角色群組 → "no mapping for item type"、"no mapping for status"、"no group for human role";work_tracker 轉接器設定檔不存在 → "adapter config" |
  | 租戶 W | 高風險動作的核准點設為 off → "is off";Jira 欄位 id 仍是 TBD → "still has TBD Jira field ids" |
  | 保證 | process_id 不存在 → "unknown process_id";情境 id 重複 → "duplicate scenario ids";不存在的步驟、動作、human_decisions、例外類型 → "unknown step"、"unknown action"、"human_decisions for unknown action"、"unknown exception type";認證檔引用不存在的情境 → "unknown scenario";某流程沒有情境檔 → "no scenarios file for process" |
  | console 與 runtime | step_labels 缺步驟或多出不存在的步驟 → "has no label for step"、"has unknown step";警示指向不存在的例外類型 → "alerts on unknown exception type";by_role 欄位缺角色標籤 → "has no label for role";settings.runtime.json 無法解析 → "cannot parse config/runtime/settings.runtime.json" |

Scenario: 每一類都有測試,沒有遺漏
  Then 測試中有一份清單,列出 config.py 中每一個 err(...)、warn(...) 呼叫點各自對應的案例 id;一個測試以 AST 掃描 config.py,斷言呼叫點數量與清單相符(之後新增規則卻沒有加測試,就會失敗)
  And 因為 schema 先擋下、或舊程式在該處先拋出例外而無法單獨觸發的呼叫點,在清單中標為 unreachable 並寫明理由;不可用 skip 帶過,G2 審查會逐一檢查

Scenario: 驗證
  Then `python3 -m pytest tests/unit -q`、`ruff check .` 通過,CI 兩個作業系統都是綠燈
  And 只使用 tmp_path,不修改儲存庫的 config/,不寫 var/
```

**範圍外**
- 修改 config.py 的規則或訊息(測試發現真的 bug 時另開 Story,不在本 Story 修);修改 scripts/。

**相依**
- XAIOS-25(T01-4a)必須先合併(validate()、tmp 副本工具、舊副本)。
