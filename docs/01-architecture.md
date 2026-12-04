# 01 — 框架架構與協調模型

## 1. 總體圖像

```
                        ┌─────────────────────────────┐
                        │        人類監督者            │
                        │  （放行 gate / 回答 HUMAN-  │
                        │    INPUT / 看報告）          │
                        └──────────┬──────────────────┘
                                   │ Jira UI / 報告
                                   ▼
   ┌───────────────────────────────────────────────────────┐
   │                    Jira（唯一事實來源）                 │
   │   Epic / Story / Sub-task ・ 狀態機 ・ 自訂欄位 ・ 留言  │
   └──────────┬────────────────────────────────────────────┘
              │ jira-skill (jira.py)
              ▼
   ┌──────────────────────────┐        ┌──────────────────┐
   │  Orchestrator（主代理）    │───────▶│  GitHub          │
   │  Claude Code main session │  PR/CI │  repo + Actions  │
   │  （v3：每台機器一個）       │        │  claim/<KEY> 鎖  │
   └───┬──────┬──────┬────┬───┘        └──────────────────┘
       ▼      ▼      ▼    ▼
   ┌──────┐┌──────┐┌─────┐┌────────┐┌─────────┐
   │需求分 ││開發  ││測試 ││Reviewer││Reporter │  ← 子代理
   │析代理 ││代理  ││代理 ││(唯讀)  ││(Haiku)  │
   └──────┘└──────┘└─────┘└────────┘└─────────┘
```

> **v3**：圖中的 orchestrator 可以有 2～3 個（各在一台機器、各自一個 Claude 帳號與 Jira 帳號），平行處理同一個
> repo 與 Jira 專案；只有一個時就是 v2 的樣子。多 session 的完整規格在 [docs/09](09-multi-session.md)，本文件只放
> 與協調模型直接相關的摘要。

## 2. 三層資訊架構

| 層 | 載體 | 內容 | 存活期 |
|----|------|------|--------|
| **持久層** | Jira 工單 + Git repo（含 `claim/*` 分支） | 需求、決策、程式碼、狀態、指標事件、誰持有哪張票 | 永久 |
| **會話層** | Orchestrator context | 目前看板快照、本次 session 的計畫 | 單一 session |
| **任務層** | Subagent context | 單一工單的執行細節 | 單一委派 |

**規則：任何需要跨 session 存活的資訊，必須在產生的當下寫入持久層。** 這是整個框架容錯能力的來源——orchestrator 隨時可以死掉重來。

## 3. Agent 間協調：為什麼不讓 agent 直接對話

Agent 之間**只透過 Jira 工單協調**，理由：

1. **可恢復**：對話狀態存在 context 裡，context 會消失；工單不會。
2. **可稽核**：人類能在看板上看到完整決策鏈。
3. **降低對模型能力的要求**：Sonnet 級模型跟隨「讀工單→做事→寫工單」的機械流程，比維護多方對話狀態可靠得多。
4. **可插拔**：新模組的 agent 只要遵守工單協議就能加入，不需要認識其他 agent。

## 4. 工單認領協議（防止搶單）

v2 用 Jira 欄位加 5 秒回讀做樂觀鎖，那不是原子操作（Jira 沒有 compare-and-swap），多台機器同時認領時會
撞單。v3 把鎖移到 git：**一張票的鎖 = 遠端分支 `claim/<KEY>`**，tip 是含機器與 session ID 的空 commit。
`git push` 對已存在的同名分支推不同 commit 會被伺服器以 non-fast-forward 拒絕——這是真正的原子互斥。

```
CLAIM    python scripts/claim.py acquire <KEY> --machine <m> --session <s>
HEARTBEAT 每完成一個子步驟（至少每 10 分鐘）：claim.py heartbeat <KEY> …
RELEASE  票進入停泊狀態（Awaiting Gate / Blocked / Done）或 session 收尾：claim.py release <KEY> …
RECLAIM  心跳超過 60 分鐘 → 視為死鎖，任何需要它的 session 可 takeover；lead 負責 reap 清理並留言 [RECOVERY]
```

- 另有兩種系統租約（鍵以 `_` 開頭，不計入 WIP）：`_lead`（lead 租約）與 `_session-<machine>`（一台機器同時
  只有一個 session）。
- WIP：每台機器持有的 claim 數受 `wip_per_session` 限制，另有可選的全域上限 `wip_global`。
- Jira 的 `Agent Lock` 欄位若存在只作顯示，不影響判斷。
- 單機也照用（成本極低）：行為與 v2 相同，且之後加第二台機器時不需改流程。

完整規格、退出碼、失敗情境見 [docs/09](09-multi-session.md) §3–§5、§9。

## 5. 觸發模式

框架支援兩種啟動方式，目前以 (a) 為主：

**(a) 人工啟動 session（預設）**
人類在每台要工作的機器上各開一個 Claude Code → `/sdlc:start`（可加 `--role lead|worker`）→ orchestrator 跑 bootstrap → 進入主循環直到 token 預算用盡或無工作可做 → 產出 session 報告後乾淨結束。

**(b) Webhook 觸發（預留擴充）**
Jira Automation 規則偵測特定狀態變化（例如工單進入 `Ready`）→ 呼叫外部端點 → 以 headless 模式啟動 Claude Code（`claude -p "<觸發指令>"`）處理單一事件。模組介面已預留 `triggers` 欄位（見 docs/05）。**注意**：webhook 模式下每次啟動都是冷啟動，bootstrap 成本高，只適合單一、明確、小顆粒的事件處理（如：gate 自動驗證、報告生成），不適合開放式開發工作。

## 6. GitHub 整合模型

- **一張 Story = 一個分支 = 一個 PR**。分支命名：`story/<JIRA-KEY>-<slug>`。
- PR description 必含 Jira key(讓 Jira smart link 自動關聯）與驗收條件 checklist。
- CI（GitHub Actions）是 P2「判斷外化」的執行者：lint、測試、覆蓋率門檻都在 CI 定義，agent 不能繞過。
- CI 設定本身由實例化流程建立（docs/04），框架只規定「必須存在且 gate 依賴它」。
- **commit 帶 `Agent-Id: <machine>/<session>` trailer**（沒有 trailer = 人類）；每台機器設
  `git config user.name sdlc-agent-<machine>`。所有機器共用一個 GitHub 帳號（`project-profile.yaml` 的
  `github.account`），所以歸屬靠 trailer，不靠帳號。
- **只有 lead 合併 PR，一次一個**（先 `gh pr update-branch` 等 CI 再 merge），把共用熱點檔案（router、
  requirements、CSS…）的互相衝突序列化。「重疊」指不同 Story 碰到同一個共用檔案，不是 Story 重複。
- **平行委派多個 developer/tester 時，每個委派必須各自跑在獨立的 git worktree**（Claude Code Agent 工具的
  `isolation: "worktree"`），不可共用同一份本機 checkout。原因：多個 subagent 各自在同一顆工作目錄
  `git checkout` 不同分支時會互相踩——A 尚未 commit 的變更可能被 B 的 checkout 直接覆蓋掉，即使兩者最終
  都能用 `git stash`／`cherry-pick` 自行搶救回來，也不該讓這種競態發生。單一委派（一次只處理一張票）不受影響，
  只有「同時」委派多張票的開發/測試工作時才需要 worktree 隔離。

## 7. 模型分層架構（成本控制）

詳細路由在 `config/models.yaml`，架構原則：

```
決策密度高、錯誤代價高  ──▶  高階模型（限量使用，逐次記錄用量）
  例：需求歧義裁決、架構級 trade-off、連續失敗 3 次的疑難排解

主流程                  ──▶  Sonnet
  例：orchestrator、開發、測試、review

例行、格式化、彙整       ──▶  Haiku
  例：狀態同步、報告彙整、指標聚合、工單格式檢查
```

Orchestrator 委派時依 models.yaml 的 routing 表選擇子代理（子代理定義檔已固定 model 欄位），**不得**自行升級模型層級；需要高階模型時走 escalation 流程（docs/02 §7）。

## 8. 安全邊界

- 子代理工具權限最小化：reviewer/analyst 類唯讀（Read/Grep/Glob），只有 developer/tester 有寫入與 Bash。
- 憑證（Jira API token、GitHub token）存在各機器本機（jira-skill 的 `~/.config/jira/`、`gh auth`），**永不**寫入
  工單、留言、commit。每台機器用自己的 Jira 帳號與 token，外洩或撤銷時互不影響。
- **身分**：bootstrap 以 `scripts/identity_check.py` 驗證「這台機器登入的 Jira／GitHub 帳號」與登記一致，
  agent 帳號不得同時是 gate 核准者。
- **main 的保護**：GitHub Free 的私有 repo 沒有 branch protection／rulesets，所以 v3 **不依賴平台層防線**，
  改用規則（CLAUDE.md 規則 4）＋每台機器 `settings.local.json` 的 `git push … main` deny 規則＋只有 lead 合併。
  這是**已接受的風險**，不是疏漏；詳見 docs/09 §6。升級方案後可再加平台保護，框架無須修改。
