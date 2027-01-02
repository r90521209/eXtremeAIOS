# 06 — 監督者手冊（給人類）

> 你是這套系統的人類監督者（可以有好幾位核准者）。本文件是你的日常操作指南。

## 1. 首次啟動

1. 依 docs/04 完成實例化（Phase A/B/C，含冒煙驗證）
2. 確認 gates.yaml 全部 `manual`（初期建議）
3. 在專案 repo 開 Claude Code，輸入 `/sdlc:start`
4. Orchestrator 會跑 bootstrap（含身分檢查）→ 報告看板現況 → 開始工作
5. Session 結束時你會收到 session 報告（工單進度、gate 待放行、Blocked、token 用量估計）

**多台機器**：每台機器各開一個 session，各自 `/sdlc:start`。誰是 lead 由租約自動決定（也可加 `--role lead|worker`
指定）；細節見 §9 與 docs/09。只有一台機器時什麼都不用設定。

## 2. 你的日常介面

你只需要三個介面：

| 介面 | 用途 |
|------|------|
| **Jira 看板** | 看整體進度；放行 gate（留言 `GATE APPROVED` / `GATE REJECTED: 理由`）；回答 HUMAN-INPUT 工單（直接在工單留言回答，狀態改回原階段） |
| **Claude Code session** | 啟動工作循環（`/sdlc:start`）；下達新方向；即時介入 |
| **報告** | session 報告（每次 session 結束）＋週回顧報告（metrics/ 目錄） |

### 常用指令

| 指令 | 功能 |
|------|------|
| `/sdlc:start [--machine m1] [--role lead\|worker]` | Bootstrap + 身分檢查 + 進入主循環 |
| `/sdlc:status` | 只看現況報告（含各機器的 claim、lead 是誰、是否有過期鎖），不做事 |
| `/sdlc:gate` | 只處理待放行 gate（需持有 lead 租約；驗證 auto gate、整理 manual gate 報告） |
| `/sdlc:recover` | 只跑恢復程序（過期 claim、半成品分支） |
| `/sdlc:report` | 產出 session 報告 / 觸發週回顧 |

## 3. 放行一個 gate（manual 模式）

1. 工單進入 `Awaiting Gate`，留言區有 gate 報告（第一行 `[GATE REPORT G1] <KEY>`；自動條件逐項結果 + 產出摘要 + agent 的風險提示 + 目前核准者清單與門檻）
2. 你檢視報告（G1 看需求規格；G1b 看設計文件；G2 看 PR diff + review 結論）
3. 在工單留言，**第一行**寫：
   - `GATE APPROVED`（可接著寫備註）→ 核准；
   - 或 `GATE REJECTED: <具體理由>` → 駁回，工單退回，你的理由成為修正輸入
4. **誰的留言算數**：只有 `gates.yaml` 該 gate 的 `approvers`（預設是 `project-profile.yaml` 的 `supervisors`）。
   - `min_approvals` 預設 1；設成 2 時需要兩位**不同**的核准者各自留言
   - **任何一位核准者駁回就是駁回**，不管已有多少人核准
   - 只算最近一份 gate 報告**之後**的留言；報告被重發（例如修正後）就要重新核准
   - 非核准者的留言、以及以 `[` 開頭的 agent 留言都不算（agent 在報告內寫的「請留言 GATE APPROVED」也不會被誤判）
5. auto gate 若設了 `hold_minutes`，核准者可在窗口內留言 `GATE HOLD` 把這張票改成人工放行
6. 想加速：放行後直接在 lead 的 Claude Code 說「處理剛放行的 gate」

## 4. 介入的時機與方式

| 情境 | 動作 |
|------|------|
| HUMAN-INPUT 工單 | 盡快回答——這是 agent 唯一主動求助的管道，回應速度決定吞吐量 |
| 工單 Blocked > 3 天 | Session 報告會標紅;檢視原因，通常是需求問題或環境問題 |
| 同一工單 reopen ≥ 3 | Escalation 已自動觸發；若高階模型診斷仍失敗，考慮親自看或把 Story 拆更小 |
| Agent 行為偏離 | 直接在 session 中糾正，並且**把糾正沉淀為文件修改**（改 CLAUDE.md / agent 定義 / 模板），否則下個 session 會重犯 |
| 想改需求方向 | 改 Jira 工單（Backlog 增刪、Epic 描述），不要只口頭告訴 agent——P1 原則 |

## 5. 從 manual 漸進到 auto 的建議路徑

```
階段 0（啟用初期）   ：G1 manual、G2 manual
階段 1（G1 連續 10 次放行無駁回）：G1 → auto，G2 manual
階段 2（G2 連續 20 次放行無駁回，且 CI 覆蓋率門檻已達標穩定）：G2 → auto
                     此時 = 「全自動跑 SDLC，人只看報告」
任何階段出現嚴重誤放 → 立即退回 manual，檢討 auto 條件是否要加嚴（改 gates.yaml 的 criteria）
```

eXtremeAIOS 於 2026-12-08 依 D33 直接把 G2 改為 auto（hold 10 分鐘），沒有等階段 2 的條件（G2 連續 20 次放行無駁回）；G1 的 hold 同日由 20 分鐘縮短為 10 分鐘。

切換方式：改 `config/gates.yaml` 的 `mode` 欄位，commit。只有人類能改這個檔（agent 規則禁止）。auto gate 的條件必須可由機器驗證（docs/02 §4.1）；
想要「最後反對窗口」就設 `hold_minutes`。

## 6. 成本控管

- `config/limits.yaml` 定義每 session 的工作量上限與收尾門檻——先從保守值開始，觀察幾個 session 的實際消耗再調。
- Session 報告含 token 用量估計與高階模型使用次數；週回顧含趨勢與每台機器的拆分。
- 多機時三個成本來源：每台機器各自的 Claude 額度（Opus 每台每週 5 次，單獨計）、**GitHub Actions 分鐘**（Free 方案共用、算在 repo 擁有者）、Jira API 呼叫。
- 成本異常的常見原因：Story 太大（拆！）、reopen 循環（看 escalation 是否正常觸發）、bootstrap 讀了太多非必要文件（檢查 CLAUDE.md 的 bootstrap 清單）。
- Rate limit 撞頂：limits.yaml 的 `pacing` 段有退避策略；長期撞頂 → 降低 WIP 上限。

## 7. 排錯速查

| 症狀 | 檢查 |
|------|------|
| 啟動時被 `identity_check` 拒絕 | 照 errors 原文處理：用錯機器的 Jira 帳號（`jira.py whoami`／`config use`）、站台不符、GitHub 登入不符（`gh auth status`）、機器沒登記、門檻大於核准者人數 |
| `jira.py` 版本過舊 | `git -C ~/.ai-skills/jira pull`，需 ≥ 1.2.2 |
| Agent 找不到工單／HTTP 401/403 | `jira.py whoami`；token 是否過期；JQL 是否含專案條件（無限制 JQL 會被 Jira 拒絕） |
| 工單卡在 Awaiting Gate | manual gate 等核准者；用 `jira.py get KEY --comments --ids --times | python scripts/gate_decision.py <G>` 看 `decision`、`need_more`、`ignored`（誰的留言沒算、為什麼） |
| gate 一直 `no-report` | 報告第一行不是 `[GATE REPORT <gate>] <KEY>`，或工單沒移到 Awaiting Gate |
| 兩個 session 在做同一張票 | 不該發生：`python scripts/claim.py list`；若真的發生，通常是有人手動改了 claim 分支或兩台共用同一個 session ID |
| `claim.py` exit 2／3／4／5 | 2 別人持有（換票）；3 WIP 已滿；4 你已不是 owner（立刻停手）；5 對方還沒過期（不可接手） |
| 某機器掛了、票卡著 | `claim.py list` 看 `stale`；60 分鐘後 lead 會 `reap`／任一 worker 可 `takeover` |
| 沒有 lead／gate 一直不動 | `claim.py list` 看 `_lead`；15 分鐘沒心跳會自動被接手；若所有 session 都用 `--role worker` 就沒人當 lead |
| PR 開了但 CI 沒跑 | GitHub Actions workflow 檔在 main 上嗎？有 PR 觸發設定嗎？（有 branch protection 時再核對 status check 名稱） |
| `merge_pr.py` 退出碼 6／7／8／9 | 6 CI 還沒完成或沒有 CI；7 CI 失敗；8 分支不是 CLEAN（落後先 `gh pr update-branch`）；9 G2 還沒核准。**不要繞過**，等待或處理原因 |
| 想知道有沒有人違規 | `python scripts/audit.py --since <日期>`（唯讀）；看 high／medium 的發現，`write-without-claim` 請對照工單留言再判斷 |
| `housekeeping.py` 退出碼 2 | 變更含白名單外的檔案（只允許 metrics/、docs/PRD.md、docs/design/*.{md,html}、docs/session-report-*.md）——檢查是不是誤把產品碼放進 housekeeping |
| `housekeeping.py` 退出碼 2 | 沒有推送，緩衝檔還在。原因寫在 `error`：有白名單以外的檔案，或列出的「檔名:行號」是衝突標記或不是合法的 JSON 事件。行號是要送出的檔案的行號；到內容的來源（`.tmp/events/`、`--add` 的檔案或 `hk/` 分支）改正後重跑 |
| `housekeeping.py` 退出碼 4 | 分支已推送，但查不到或開不了 PR（原因寫在 `error`）。緩衝檔還在，排除原因後重跑同一個指令就會補開 |
| 事件沒進 metrics/ | 看 `.tmp/events/` 是否還有緩衝檔，以及 `hk/` 分支的 PR 是否合併了。`housekeeping.py flush` 要確認 PR 已存在（或內容已在 main；加 `--no-pr` 時是推送成功）才清掉緩衝（退出碼 3＝push 被拒，4＝沒開成 PR） |
| `audit.py` 的 `checked.github` 有內容 | GitHub 沒有查完整：寫「NOT checked」是已合併的 PR 清單讀不到（這次沒有檢查任何 PR）；寫 only 100 是只查了 100 筆。「cannot be verified」的發現是某個 PR 讀不到，不代表它違規 |
| Session 中途死掉 | 直接重開 `/sdlc:start`——恢復程序處理殘局（claim 過期前，舊 session 的票要等過期或人類確認舊 session 已死） |
| Story 卡在 In Review 前、回報缺 GitHub 憑證 | 新環境第一次 `/sdlc:start` 前，先確認 `gh auth status` 已登入共用帳號 |
| 平行委派的 developer/tester 回報工作目錄被覆蓋、未 commit 變更消失 | 檢查委派時是否漏了 `isolation: "worktree"`（見 docs/01 §6） |
| Bash 指令一直卡在確認提示、且選單沒有「always allow」選項 | 通常是內容安全啟發式（JSON 內文的大括號+引號、或 `source` 讀檔執行）。改寫指令避開：事件用 `emit_event.py`（不放 JSON）；本機跑 Python venv 不要 `source .venv/Scripts/activate && <cmd>`，改直接呼叫 `.venv/Scripts/python.exe -m <cmd>` |

## 8. 框架本身的維護

- 框架文件的任何修改走 git（框架 repo 或專案內副本），commit message 說明動機。
- 每次週回顧的「流程改善建議」由你裁決是否採納；採納 = 修改對應文件。
- 框架升級（上游有新版）：看 CHANGELOG → 在冒煙專案驗證 → 再套用到正式專案。

## 9. 多機操作

| 想做的事 | 做法 |
|---|---|
| 看現在誰在做什麼 | `python scripts/claim.py list`（或 `/sdlc:status`）：每張票的持有機器、心跳年齡、是否過期；`_lead` 是誰 |
| 新增一台機器 | docs/04「新增一台機器」檢查清單；人類在 `config/agents.yaml` 加一筆，調整 `wip_global` |
| 暫停某台機器 | 讓它的 session 收尾結束即可（會釋放 claim）；若它已死，等 60 分鐘過期或請 lead `reap` |
| 指定誰當 lead | 想固定：主要那台用 `--role lead`，其他用 `--role worker`；平常用預設（自動） |
| 輪替某台機器的 Jira token | 在該機器重新 `jira.py config init`（同一帳號新 token）；帳號不變就不用動 `agents.yaml`。換帳號則要更新 `jira_account_id` |
| 把 agent 的 Jira 帳號誤放進 supervisors | bootstrap 會拒絕啟動——從 `supervisors` 拿掉 |
| 核准者名單變動 | 改 `project-profile.yaml`（或 gates.yaml 的 approvers）→ commit → 各機器 pull；lead 會警告各 session 的 gates.yaml 不一致 |
| 只剩一台機器了 | 可保留 `agents.yaml`（仍是多機模式、其他機器暫時不上線），或刪掉它回到單機模式 |
| 升級框架 | 看 CHANGELOG → 在冒煙專案驗證 → 再套用；從 v2 升級見 `MIGRATION-v2-to-v3.md` |
