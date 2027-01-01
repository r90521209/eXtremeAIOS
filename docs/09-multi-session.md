# 09 — 多機多 session 協議（v3）

> 本文件是 v3 新增能力的完整規格：2～3 台機器、每台手動啟動一個 Claude Code session，平行處理
> 同一個 GitHub repo 與 Jira 專案。只有一台機器時，一切等同 v2（§1「單機模式」）。
> 規則的可執行部分都實作在 `scripts/`，有離線測試（`tests/`）；本文件說明「為什麼」與「怎麼用」。

## 1. 兩種模式

| | 單機模式（solo） | 多機模式（multi） |
|---|---|---|
| 判定 | repo 內沒有 `config/agents.yaml` | 有 `config/agents.yaml` |
| 身分檢查 | 全部略過 | `scripts/identity_check.py` 通過才能啟動 |
| 機器 ID | 固定 `solo` | 啟動時指定（`--machine` / `$SDLC_MACHINE_ID`），須已登記 |
| 角色 | 唯一的 session 自動同時是 lead 與 worker | 租約決定誰是 lead（§4） |
| 鎖 | 仍用 `claim/<KEY>`（機制相同，只是沒人競爭） | 同左 |
| 對人類的行為 | 與 v2 相同：一個 session、一個 Jira 帳號、gate 照舊 | gate 可有多位核准者 |

單機專案不需要做任何多機設定就能升級到 v3（見 `MIGRATION-v2-to-v3.md`）。之後新增第二台機器時，
才建立 `config/agents.yaml`，專案即切換為多機模式。

## 2. 身分模型：兩層 ID

```
機器身分  m1, m2, m3 …    穩定、人為登記在 config/agents.yaml
   │  對應 ── 一個 Jira 帳號（accountId）＋ 一個 Claude 帳號 ＋（共用的）GitHub 帳號
   └─ session 身分  orch-<yyyymmdd>-<rand4>   每次啟動新生成，隨 session 結束消失

agent-id = "<machine>/<session>"   例：m1/orch-20261127-a3f2   （單機模式：solo/orch-…）
```

- **一個機器身分同一時間只能有一個 session**：以 `claim/_session-<machine>` 租約實現（§3）。同一台機器誤開
  第二個 session 會被擋下，除非明確接手已死的前一個。
- **對應是一組，不可混用**：機器 `m1` 必須用登記給 `m1` 的 Jira 帳號與 Claude 帳號。啟動時
  `identity_check.py` 以 `jira.py whoami` 比對 accountId；用成別台機器（或人類）的帳號會被拒絕，並指出
  「你現在是 m2 的帳號」。
- **GitHub 帳號全機器共用一個**（`project-profile.yaml` 的 `github.account`，不寫死在框架中）。因此「誰做的」
  不靠 GitHub 帳號，而靠兩個標記：
  1. commit trailer：`Agent-Id: m1/orch-20261127-a3f2`（沒有 trailer = 人類）。**squash 合併會丟掉分支 commit 的 trailer**，
     所以 lead 合併時用 `--subject` 與 `--body-file` 把 `Agent-Id` 明確帶進合併 commit（見 `.claude/roles/lead.md`「Merge command」）；
  2. 每台機器設 `git config user.name sdlc-agent-<machine>`（email 用共用帳號的 noreply）。
- **Jira 留言**一律以 `[<agent-id>] ` 開頭。同一個 Jira 帳號被多台機器共用時（需在 `agents.yaml` 逐台標
  `shared_jira_account: true`），這個前綴是區分來源的唯一方法——所以建議每台機器各自一個帳號／API token。
- **Opus 額度按機器身分計**（每台是自己的 Claude 帳號）：`escalation_used` 事件帶 `machine` 欄位，session
  只數自己機器的次數。
- agent 的 Jira 帳號**不可**出現在 `supervisors`（agent 不能核准自己的 gate），bootstrap 會檢查。

## 3. 認領協議（claim）

鎖是 git 分支 `claim/<KEY>`，由 `scripts/claim.py` 操作，**不碰工作目錄與目前分支**（只用 `commit-tree` +
`push`）。

```
認領   claim.py acquire KEY --machine m1 --session S [--steal-stale]
心跳   claim.py heartbeat KEY ...        # 在 claim 分支上再加一個空 commit
釋放   claim.py release KEY ...          # 在 tip 上推一個「已釋放」空 commit（fast-forward），不刪分支（D80）
接手   claim.py takeover KEY ...         # 僅當心跳過期（claim_stale_minutes，預設 60）
清理   claim.py reap KEY                 # lead 專用：把過期的他人 claim 標為已釋放
刪除   claim.py cleanup                  # 排程工作流程 claim-cleanup.yml 專用：刪除已釋放超過 10 分鐘的分支
總覽   claim.py list                     # 全部 claim、年齡、是否過期、各機器 WIP
```

**為什麼這是真正的互斥**：claim 分支的 tip 是一個含 `Claim-Machine/Claim-Session/Claim-Nonce` 的空 commit，
每次 SHA 都唯一。兩台機器同時 `git push` 同名分支時，第二個會被 git 以 non-fast-forward 拒絕——這是
git 伺服器端的原子比較，不是「寫了再回讀」的樂觀鎖。已在真實 GitHub（Free、私有 repo）驗證：同名不同
commit 被拒、持有者連續心跳可 fast-forward、刪除可行。**唯一的陷阱**：若兩邊推送完全相同的 SHA 會都
成功，所以 commit 必須含機器與 session ID（腳本已處理）。

過期判定看 tip commit 的 committer 時間。各機器時鐘的小誤差（秒級）相對於 60 分鐘門檻可以忽略。

接手同樣建立在 fast-forward 上（新 commit 以舊 tip 為父）：兩台同時接手同一個過期鎖，只有一台成功；
被接手的舊 owner 下一次 `heartbeat` 會得到 exit 4（`lost`），**必須立刻停止該票的工作**。

退出碼：`0` 成功、`1` 錯誤、`2` 已被別人持有、`3` WIP 已滿、`4` 不是 owner／已失去、`5` 尚未過期。

### 系統租約（同一機制，鍵以 `_` 開頭，不計入 WIP）

| 鍵 | 用途 | 過期 |
|---|---|---|
| `_session-<machine>` | 一台機器同時只有一個 session | `claim_stale_minutes` |
| `_lead` | lead 租約（§4） | `lead_stale_minutes`（預設 15） |

### 一張票的 claim 生命週期

`認領` → 工作（每個子步驟後心跳；至少每 `heartbeat_minutes` 一次）→ 票進入「停泊狀態」
（Awaiting Gate／Blocked／Done）或 session 收尾時 `釋放`。Awaiting Gate 之後的 gate 處理不需要 claim
（由 lead 處理）；被駁回退回的票重新變成可認領。

Jira 的 `Agent Lock` 欄位若存在，僅作**顯示**（寫入 `<machine>/<session>`），不影響任何判斷。

## 4. 角色：所有 session 對等，lead 靠租約

所有 session 都是 worker，能認領**逐票工作**：需求（Refining）、設計（Designing）、開發、測試、review。
其中一個 session 另外持有 **lead 租約**（`claim/_lead`），專管不能平行的**單例工作**：

| lead 專屬 | 原因 |
|---|---|
| 處理 gate（`gate_decision.py`、推進狀態） | 避免兩個 session 對同一 gate 重複動作 |
| G2 合併：一次一張、先 `gh pr update-branch` 等 CI 再 merge | main 沒有分支保護，序列化由 lead 負責 |
| 合併 housekeeping PR（規則 4c） | 同上 |
| PRD 更新、session 報告、週回顧 | 單一寫入者 |
| `reap` 過期 claim、stale 恢復 | 避免兩個 session 同時清理 |
| 比對各 session 的 `gates.yaml` 雜湊（偵測不一致，只警告） | 見 §7 |

**取得方式**（`/sdlc:start`，預設自動）：先 `acquire _session-<machine>`；再 `acquire _lead --steal-stale`
——沒人持有就成為 lead；有活著的 lead 就當 worker；lead 租約過期（15 分鐘沒心跳）則自動接手。
`--role lead|worker` 可手動覆寫：`--role worker` 永不搶 lead；`--role lead` 在已有活著的 lead 時拒絕，不強搶。
lead 每次主循環迭代都心跳 `_lead`；收到 exit 4（被接手）就降為 worker。**單機模式的唯一 session 自動
持有 lead 租約**，所以流程與 v2 相同。

worker 與 lead 的細則見 `.claude/roles/worker.md`、`.claude/roles/lead.md`。

## 5. WIP 限制

| 限制 | 設定（`config/topology.yaml`） | 說明 |
|---|---|---|
| 每台機器 | `wip_per_session`（預設 2） | 該機器同時持有的 claim 數，永遠生效 |
| 全域 | `wip_global`（選填，預設不限） | 所有機器加總的上限；建議 ≈ 機器數 × `wip_per_session` |
| 每 session 完成數 | 無上限（D46，需求方 2026-12-12，XAIOS-153） | session 只受 WIP 限制，Jira 有工作就不停 |

一個 session 實際可再接的數量 = `min(每機剩餘額度, 全域剩餘額度)`，所以**不會讓單機接得比 v2 多**。

**全域額度的競爭**：不同票的 claim 是不同分支，git 不會讓它們互相衝突，兩台機器可能同時看到「還剩 1 格」
而都認領成功。對策：認領後等 `claim_settle_seconds`（預設 3 秒）再重新計數；超過上限時，依
（開始時間、機器 ID、票號）排序，排在上限之外的那個自動釋放並回報 exit 3；`heartbeat` 時也會做同樣檢查，
補上 3 秒窗口漏掉的極端情況。這是機率性防護，不是絕對保證。

## 6. main 的保護（Free 方案的誠實說明）

GitHub Free 的私有 repo **沒有** branch protection、rulesets、merge queue（API 回 403）。框架接受這個限制，
改以規則加機器端設定防護：

- 規則：agent 不得直接 push main、不得 merge 未過 gate 的 PR、不得 force push（CLAUDE.md 規則 4）。
- 每台機器的 `.claude/settings.local.json`（範本 `settings.local.example.json`）含四條 `git push … main` 的
  deny 規則——這是唯一的機械防線，每台機器都要設。
- 人類或擁有 repo 權限的任何人仍可直接 push main；這是接受的風險，不是疏漏。
- 升級到 Pro／公開 repo／組織方案後可加上 branch protection，框架不需修改。

合併一律只由 lead 執行，且一次一個，而且**只能透過 `scripts/merge_pr.py`**（設定檔 deny 了直接的 `gh pr merge`）：它拒絕合併，除非 CI 已完成且全綠、
分支 CLEAN、（Story）G2 的 gate 判定為 approved、（housekeeping）檔案都在白名單內；合併時帶 `--match-head-commit` 與 `Agent-Id` trailer。

## 7. gate 的多核准者

細節在 docs/02 §4，由 `scripts/gate_decision.py` 判定。要點：`approvers` 預設為全專案 `supervisors`，
`min_approvals` 預設 1，任一核准者的 `GATE REJECTED` 即否決，只計最近一份 gate 報告之後的留言，同一人
重複只算一次，非核准者與以 `[` 開頭的 agent 留言一律不算。auto gate 的條件必須可由機器驗證；
`hold_minutes`（預設關）提供「最後反對窗口」。各 session 的 `gates.yaml` 若內容不同（有人改了檔案但某台
還沒 pull），lead 會警告——只偵測，不阻擋。

## 8. 指標與 housekeeping

事件改為**每張票每台機器一個檔**：`metrics/events/<KEY>.<machine>.jsonl`，session 級事件在
`metrics/events/_session-<machine>.jsonl`。兩台機器不會改同一個檔，所以不再有 v2 規則 7d 的「兩個 metrics
分支互相衝突」。寫入流程：`emit_event.py`（無 JSON 指令列）→ 本機未追蹤緩衝 `.tmp/events/` →
`housekeeping.py flush`（獨立 worktree 與分支 `hk/<machine>-<session>`、白名單防護、開 PR）→ lead 依規則
4c 合併。因為用獨立 worktree，不會再發生「metrics commit 落在 story 分支上」。

## 9. 失敗情境

| 情境 | 結果 |
|---|---|
| 兩台同時認領同一張票 | 一台成功，另一台 exit 2（git 拒絕非 fast-forward） |
| session 中途死亡 | claim 停止心跳，60 分鐘後任何 session 可 `takeover`／lead `reap`；工作內容在 story 分支與 Jira，可續做 |
| 舊 owner 其實還活著（只是卡住） | 被接手後它的 `heartbeat` exit 4，規則要求立即停手；它的未推送工作不會被覆寫 |
| lead 死亡 | `_lead` 15 分鐘後可被任一 session 接手；gate 與合併會延遲最多一個租約週期 |
| 同機器開了第二個 session | `_session-<machine>` 擋下；確認舊的已死才加 `--same-machine` 接手 |
| 用錯 Jira／GitHub 帳號 | `identity_check.py` 拒絕啟動，訊息指出實際帳號對應哪台機器 |
| 全域 WIP 競爭超額 | 排序在後者自動釋放（§5） |
| 兩個 story 都改同一個共用檔（router、requirements、CSS…） | 序列化合併 + 每張 PR 合併前先 `update-branch`；衝突時該票退回 In Progress，由 worker 解衝突。**不做事前偵測** |
| gh／git push 暫時失敗 | claim.py 回 exit 1 並保持原狀；重試即可，心跳沒送出只會讓過期時鐘繼續走 |
| GitHub Actions 分鐘用完 | 見 `limits.yaml` `ci_budget`；先降 `wip_global` |

## 10. 已知限制

- Jira 沒有原子 CAS，所以鎖放在 git；Jira 欄位只是顯示。
- `wip_global` 的防超額是機率性的（§5）。
- Free 方案沒有平台層的 main 保護（§6）。
- 過期判定依賴 committer 時間；時鐘偏差遠大於 60 分鐘的機器不應加入。
- 任一機器持有 repo 寫入權限；信任邊界是「團隊內部」，不防惡意 session。

## 11. 第一次雙機測試學到的（已落實成腳本）

| 發現 | 對策 |
|---|---|
| lead 在 CI 未過時合併了 PR；事後同一次稽核又找出另一個同樣的合併 | `scripts/merge_pr.py` 是唯一合併途徑；`gh pr merge` 在設定中 deny |
| 某 worker 用 `--file` 加 `--field description=` 把自己和**別人持有的票**的描述清成空白 | jira-skill 1.2.2 拒絕同一欄位重複給值；規則 6 再次強調只寫自己持有的票（Jira 擋不住，所以靠稽核偵測） |
| lead 與 worker 都替同一張票寫事件，單檔衝突要手動解 | 事件檔改成「每張票每台機器一個」 |
| 跨 Jira 站台重用同一個專案 key，與舊產物（設計文件、PRD、事件）撞名 | 稽核 `key-collision`；規則：同一個 repo 內 key 不重用；換站台時先歸檔舊產物 |
| 沒有東西會主動檢查規則有沒有被遵守 | `scripts/audit.py`（唯讀）；lead 收尾時跑並寫進 session 報告 |
| squash 合併丟掉 `Agent-Id` | `merge_pr.py` 帶 trailer 並驗證 |

稽核的限制：「寫入時有沒有持有 claim」是從 agent 自己發的事件還原的，事件晚發或漏發會造成誤報（所以報告裡標明要對照工單留言）；
git 的 claim 分支被釋放後就不留歷史。
