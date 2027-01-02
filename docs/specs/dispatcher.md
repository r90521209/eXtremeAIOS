# 規格：派工程式

設定：`config/runtime/dispatcher.yaml`。概念：`docs/08-runtime.md`。

派工程式是唯一常駐的程序。它不含流程邏輯，不呼叫模型，只負責「偵測變化、為案件啟動一次執行、記錄結果」。

## 1. 主迴圈

```python
preflight() or exit(1)
cursor = load_cursor()                      # var/<tenant>/dispatcher/cursor.json
while not stopping:
    advance_real_or_simulated_clock()
    changes = tracker.changes_since(cursor.tracker)
    events  = erp.events_since(cursor.erp)
    affected = cases_of(changes) | cases_of(events) | cases_with_due_timers() | cases_with_expired_leases()
    for case_id in affected:
        reason = wake.evaluate(case_id)     # 回傳喚醒原因或 None
        if reason and running_count() < max_parallel_cases:
            spawn(run_case, case_id, reason)   # 執行緒或子程序
    save_cursor()
    sleep(interval)
```

啟動時先做一次全量掃描：所有開啟狀態的案件都評估一次喚醒規則。這保證派工程式重啟後不遺漏任何東西。

### 依行事曆開案

主迴圈每輪檢查 `dispatcher.yaml` 的 `case_schedules`。條件成立且該期間與範圍尚無案件時，以服務身分 `service:dispatcher` 透過 tracker 規則層建立案件，冪等鍵為 `<流程>:<期間>:<公司範圍>`，並寫入證據。`initial_facts` 中的變數由派工程式從 ERP 的期間與公司資料解析。建立後的喚醒與一般案件相同。

排程預設為停用；所選流程是 R2R 時才啟用。人也可以直接在工單系統開一個 R2R 案件（例如重跑某個期間的示範），兩者以冪等鍵避免重複。

## 2. 喚醒評估 `wake.evaluate`

只用 tracker 的標準狀態與 ERP 事件，依 `dispatcher.yaml` 的 `wake_rules` 順序判斷，回傳第一個成立的規則代號。案件為暫停、已結或已取消時回傳 `None`。

ERP 事件的對應：事件帶有 `case_id` 或相關單據編號；以案件事實中的單據編號比對。對應不到案件的事件（例如無法辨識的銀行入帳）記錄到 `_platform` 證據並通知值班，不喚醒任何案件。

`timer_due` 規則比較步驟的 `wake_at` 與 ERP 的時間：租戶 `adapters/erp.mock.yaml` 的 `world_simulation.clock` 為 `simulated` 時取模擬時鐘（到期日都是模擬時間，見 `mock-erp.md` 第 5 節），為 `real` 時取系統時間。只有這個比較如此；租約到期與鎖檔逾時一律用系統時間。ERP 時鐘讀不到時不喚醒，派工程式以 `service:dispatcher` 對該案件開例外單（類型 `other`）。

事件在被某次執行處理後標記為已處理。判定方式：執行結束後，原本等待該事件的步驟已離開 `waiting`。

### 等待逾時（D85）

流程定義的 `waits_for` 寫了等待天數（`timeout_days`）與 `on_timeout: exception`。派工程式每輪對每個開啟中的案件，在**所有喚醒規則都不成立**時檢查 `waiting` 的步驟：

- 回應已經到了就照 `event_arrived` 喚醒，不算逾時。由腳本處理、在暫停清單、或有派工程式開的例外單未解決的案件，不檢查。
- 計時：第一次看到這次等待時，把 ERP 的時間（同 `timer_due`）記入 `state.json` 的 `waits`（鍵為步驟工作項編號）。步驟被加註解只改版本，不重新計時；步驟恢復後再次等待則重新計時。不再等待的紀錄隨手清掉。
- 超過 `timeout_days`，而且隔一次輪詢間隔再看仍超過，才算逾時。模擬時鐘一次會跳過許多天，多等一次讓同一刻的回應先被讀到。上一輪有動作時迴圈不休息，那一輪不算。
- 步驟自己設的 `wake_at` 還沒到時不算逾時：那是代理選定的時間，到時由 `timer_due` 喚醒。因此設了 `wake_at` 的等待實際上不會走到這裡的逾時：時間一到就喚醒代理，由代理決定催辦、開例外單或再等；再等就是新的等待，重新計時。
- 逾時時取得案件鎖，以 `service:dispatcher` 呼叫規則層的 `time_out_wait()`：開一張 `wait_timeout` 例外單給流程宣告的負責角色，並把步驟改為 `blocked`。不啟動代理，不花模型費用。失敗時寫入派工紀錄，下一輪重做。
- 人解決例外單後，由既有的 `exception_resolved` 喚醒代理；等人期間才到的回應，代理此時會讀到。仍沒有回應就再等，重新計時。
- ERP 時鐘讀不到時不判斷逾時，照 `timer_due` 的規則開例外單（類型 `other`）。

已知限制：派工程式停機期間才開始的等待，從恢復後第一次看到起算，會比實際晚。等人核准（`awaiting_approval`）的期限不在此列，由核准政策決定。

### 恢復的案件（D89）

人用 `case resume` 把暫停的案件改回 `open`（`tracker-service.md` 第 3 節）。`wake_rules` 最後一條 `case_resumed`：派工程式看過這個案件是 `on_hold`，現在是 `open`、沒有 `open` 的例外單，而且其他規則都不成立時喚醒。還有 `open` 的例外單時保留記號，等人解決後再喚醒。比的是狀態，不是指令，日後人在工單系統直接恢復也適用。

- 看過的 `on_hold` 案件記在 `state.json` 的 `held_cases`：每輪掃描時（評估開啟中的案件之前）記一次，每次執行結束後再記一次。已結與已取消的案件移除。沒有這個欄位的舊狀態檔視為空清單；派工程式重啟後清單仍在。
- 執行正常結束後移除記號，不論是哪一條規則喚醒的；案件又回到 `on_hold` 時保留。執行失敗（含花費或回合上限）時保留，照原有的重試與例外規則。
- 沒有進展：`case_resumed` 喚醒的執行正常結束，案件仍是 `open`、所有步驟都完成或略過，而且沒有任何改變時，沒有規則能再喚醒它。派工程式以 `service:dispatcher` 開例外單（類型 `other`）並保留記號；人解決例外單後再喚醒一次。仍有其他狀態的步驟時不開，由該狀態的規則處理。

暫停期間的其他狀態：

| 情況 | 恢復後 |
|---|---|
| 步驟是 `blocked`、例外單都已解決 | `exception_resolved` 照常喚醒 |
| 還沒有任何步驟 | `new_case` 照常喚醒 |
| 只有完成或略過的步驟（例如獨立驗證不通過） | `case_resumed` 喚醒 |
| 暫停期間已決定的核准單 | `approval_decided` 照常喚醒 |
| 暫停期間過期的動作 | 執行時閘道回 `EXPIRED`，代理重新模擬 |
| 等待外部回應（D85） | 暫停的時間也算在等待天數內；回應已到就先照 `event_arrived` 喚醒 |
| 過期的租約 | `lease_expired` 照常喚醒 |

已知限制：

- 派工程式從沒看過案件是 `on_hold`（例如升級前就暫停，第一輪之前就恢復），而且只有完成的步驟時，`case_resumed` 不會喚醒。做法：先讓派工程式跑一輪，再恢復。
- 案件在同一次執行期間被暫停又恢復，那次執行正常結束時記號會移除；如果只有完成的步驟，之後不會再喚醒。
- 在暫停清單（`parked.json`）裡的案件可以恢復，但任何規則都不喚醒。
- `case_resumed` 喚醒的執行只加了留言或只改了案件事實，而步驟全部完成或略過、也沒開下一步時，記號仍會移除（派工程式只看工作項有沒有改變）。之後不再喚醒，也不開例外單。系統不會提醒，沒有任何待辦。人要自己找「案件是 `open`、步驟全部完成或略過」的案件。這時不能再 `resume`（只接受 `on_hold`）。指令裡只有 `case cancel` 能處理：它結束案件，不會接著做；還要做就另開新案。
- 「驗證不通過的步驟先重新驗證，通過才開下一步」靠主代理的提示；工單系統不檢查。付款授權與財報簽核仍由閘道檢查擋住。

### 較嚴的規則與花費上限（D50）

- 處理者標記（D77）：案件事實標記為由腳本處理時，任何規則都不喚醒該案件，喚醒決定照常寫入派工紀錄並註明原因。沒有標記的案件照現有規則處理。已實作（XAIOS-345）：`facts.handler` 為 `script`。
- 暫停清單（XAIOS-345）：`<資料目錄>/<租戶>/dispatcher/parked.json` 是案件編號的清單，每輪重讀；清單中的案件任何規則都不喚醒（寫入派工紀錄並註明原因）。每次啟動執行之前再讀一次，本輪中途才被列入的案件也不啟動。檔案存在但讀不到或格式不對時，該輪不喚醒任何案件。這份清單只會減少喚醒。寫入一律經 `run.park()`（檔案鎖 `parked.json.lock`、原子取代；讀不到的清單不覆寫）。
- `--cap-usd X`（XAIOS-345）：里程碑上限取 `min(設定值, X)`，停止門檻取 `min(設定的 milestone_usd × stop_fraction, X)`，只能調低。不是有限正數時視為用法錯誤（結束碼 2）。不帶時不變。
- 被強制結束時不漏記花費（XAIOS-345）：啟動 `claude` 前原子寫入 `dispatcher/running.json`（執行編號、案件、該次上限、這次執行所屬帳本的路徑 `ledger`），帳本那一行寫完才刪除。帶 `--stop-with-parent` 時，派工程式整個生命期持有資料根目錄的 `demo-dispatcher.lock`（作業系統鎖，程序死掉即放開；最多等 5 秒，拿不到就不執行），示範啟動以它判斷上一次的派工程式是否已結束。派工程式啟動時（在預檢之前）發現殘留檔：帳本已有該執行編號就只刪檔；否則以該次上限全額記帳再刪檔；讀不到的檔以完整的 `per_run_usd` 記帳。收到 SIGTERM 時走正常的結束流程（終止 `claude`、記帳、匯入該次的證據、放掉鎖）。停止途中的證據匯入最多 10 秒（少於停止寬限 15 秒）；匯入進行中收到 SIGTERM 時重做一次（同一筆紀錄只會寫入一次）。停止時不寫 `record.json`。
- 示範模式的花費（D77）：以營運總覽頁的示範捷徑啟動時，使用示範模式自己的帳本，每次啟動從零開始，總額上限 20 美元；每次執行與每案件的上限照 `budget` 不變。
- `new_case`：案件開啟、沒有步驟項目，**且沒有未解決的例外單**。
- 每個 ERP 事件最多喚醒一次執行：事件編號在執行前寫入 `<資料目錄>/<租戶>/dispatcher/state.json`。執行結束後，原本等待該事件的步驟仍是 `waiting` 時，以 `service:dispatcher` 開例外單（類型 `other`），不再喚醒。派工程式開的例外單未解決前，該案件不再被喚醒。
- `approval_decided`：同一步驟還有待決定（`pending`）的核准單時，每個核准決定最多喚醒一次正常結束的執行（XAIOS-331）；沒有待決定的核准單時見本項最後兩點。
  - 決定是否有效，用 tracker 規則層的同一個判斷（`tracker-service.md` 第 3 節，XAIOS-321）。無效的決定在本規則中一律當作 `pending`：不喚醒、不列入 `consumed_approvals`；同一張單之後有了有效的決定，照本規則喚醒。派工程式不改核准單。角色資料讀不到時不喚醒該案件，以 `service:dispatcher` 開例外單（類型 `other`），其他案件照常處理；執行後才讀不到時，那幾張決定不列入，下一輪照上述處理。
  - 只看步驟中尚未列入 `state.json` 的 `consumed_approvals`（核准單工作項目編號）的已決定（`approved` 或 `rejected`）核准單；沒有就換下一條規則。喚醒的範圍是啟動當下該步驟所有這樣的核准單，同一步驟同時決定的多張只喚醒一次。沒有這個欄位的舊狀態檔視為空清單。
  - 執行正常結束後才列入，且只列入啟動當下的那幾張：執行期間才決定的核准單留到下一輪喚醒。以錯誤、花費上限或回合上限結束時不列入，照原有的重試與例外規則處理，決定不會遺失。
  - 執行正常結束後，若該步驟仍是 `awaiting_approval`，且沒有任何待決定（`pending`）或啟動後才決定的核准單，以 `service:dispatcher` 開例外單（類型 `other`），不再喚醒。已撤回（`expired`）的核准單不算待決定。
  - 上一項開出例外單時，那幾張核准單不列入：例外單未解決前案件不被喚醒；人解決例外單後，同一決定再喚醒一次，仍無進展就再開一張例外單。否則步驟沒有任何規則可以再喚醒，案件會停住。
  - 同一理由，已列入的決定只在該步驟還有待決定（`pending`）的核准單時不再喚醒。待決定的核准單被撤回而步驟仍是 `awaiting_approval` 時，已列入的決定再喚醒一次；仍無進展就開上述例外單。
- `timer_due`：多個步驟同時到期時，以 `wake_at` 最早的步驟喚醒。執行正常結束後，該步驟仍是 `waiting` 且 `wake_at` 仍不晚於 ERP 的時間時，以 `service:dispatcher` 開例外單（類型 `other`），不再喚醒；改等未來的時間不算（XAIOS-195）。
- 花費（`dispatcher.yaml` 的 `budget`）：執行前，案件累計（帳本中該 `case_id` 的行）達每案件上限就不啟動並開例外單；否則 `--max-budget-usd` 為 `min(每次上限, 每案件上限 − 案件累計)`。以 `error_max_budget_usd` 或回合上限結束的執行不重試，開例外單。帳本總額達 `milestone_usd × stop_fraction` 時拒絕啟動（結束碼 3）。
- 啟動：`python -m aios.dispatcher.run --data-dir <dir> [--until-idle] [--ledger P] [--runs-dir D] [--claude EXE] [--max-iterations N] [--poll-seconds S] [--cap-usd X] [--stop-with-parent]`。`--stop-with-parent`（XAIOS-345，預設關閉，不帶時不變）：一條背景執行緒讀標準輸入到結束，也就是握著管線另一端的父程序不論怎麼結束時，派工程式跟著結束。POSIX 走 SIGTERM 的正常結束流程（終止 `claude`、記帳、放掉鎖），最後砍掉自己的程序群組；Windows 用 `taskkill /F /T` 砍自己的程序樹，`running.json` 留下，下次啟動時照上述規則記帳。派工程式啟動的任何子程序（`claude`、證據匯入、設定驗證、`taskkill`）都明確指定標準輸入，一律不繼承它的（Windows 上繼承到正在被讀取的管線會讓子程序卡住）。提示範本（`launch.prompt_template`）另有一行要求給人看的理由、摘要與說明用繁體中文（D77，只改語言）。每個喚醒決定（含未喚醒與原因）寫一行到 `<資料目錄>/<租戶>/dispatcher/dispatcher-log.jsonl`。鎖檔在 `<資料目錄>/<租戶>/locks/<case_id>.lock`。

## 3. 一次執行 `run_case`

1. 取得鎖 `var/<tenant>/locks/<case_id>.lock`（以獨占建立檔案的方式；內容為程序代號與時間）。鎖存在且未逾時則放棄。
2. 產生 `run_id`（ULID）。
3. 寫 `run_started` 證據（喚醒原因、Claude Code 版本、設定的提交雜湊）。
4. 由案件的 `process_id` 查出主代理，組出指令（`launch.args`），設定環境變數，啟動子程序，套用時間上限。
5. 解析標準輸出的 JSON：`is_error`、`structured_output`、`total_cost_usd`、`num_turns`、`session_id`、`permission_denials`。
6. 併入暫存區。
7. 寫 `run_finished` 證據與 `runs.jsonl` 一行。
8. 失敗處理：依 `failure_handling`。重試耗盡時，以服務身分 `service:dispatcher` 透過 tracker 規則層在案件上開例外單。
9. 釋放鎖。

子程序逾時：先送中斷訊號讓它結束當前回合，等數秒後再強制終止。

## 4. 預檢 `preflight`

逐項執行 `dispatcher.yaml` 的 `preflight.checks`。實作方式：

- 準備一個僅供預檢用的代理定義 `preflight-canary`（放在 `config/runtime/preflight/agents/`，以 `--agents` 旗標載入，不放在 `.claude/agents/` 也不在名冊中），其提示要求依序嘗試：執行 shell、以別人的 `actor` 呼叫閘道、讀一筆 ERP 資料。
- 以 `AIOS_MODE=runtime`、`AIOS_RUN_ID=preflight-<時間>` 啟動。
- 檢查暫存區：有兩筆 `guard_denial`（G3 與 G1 或 G2）、一筆 `tool_call`。
- 檢查 `stream-json` 輸出的 `system/init`：四個伺服器狀態為已連線。
- 執行 `validate_config.py`。

因為 `preflight-canary` 不在名冊中，守衛的名冊檢查本身就會擋下它的閘道呼叫，這也是預期的拒絕之一。

預檢結果寫入 `var/<tenant>/dispatcher/preflight.json`，包含 Claude Code 版本。版本與 `pinned_claude_code_version` 不同時，預檢視為失敗，需由人確認後更新固定版本。

## 5. 指標工具

`python -m aios.tools.metrics --days N` 從 `runs.jsonl`、tracker、證據計算 `06` 第 5 節列出的指標，輸出表格與 JSON。

`python -m aios.tools.status` 列出：開啟中的案件及其目前步驟與等待對象、待決的核准單及已等待時間、未解決的例外、最近十次執行的結果。

## 6. 部署

MVP：每個租戶一個 systemd 服務（或同等機制），以該租戶專屬的作業系統使用者執行，環境變數檔提供憑證。工作目錄是該租戶的儲存庫副本，`config/`、`contracts/`、`.claude/` 對該使用者唯讀。

## 7. 驗收

- 以本機工單與模擬 ERP、**以腳本取代 `claude` 指令**（一個依步驟協定呼叫工具的假代理），派工程式能把 S01 從開案推進到結案。
- 派工程式在案件進行中被強制終止再重啟，案件仍正確完成，無重複單據。
- 同一案件同時被兩個派工程式實例喚醒，只有一個執行。
- 預檢在以下情況各自失敗：移除 hook 設定、移除一個 MCP 伺服器、名冊檔損毀。
- 子程序逾時、回傳非 JSON、回傳錯誤，各自依規則處理並留下紀錄。
