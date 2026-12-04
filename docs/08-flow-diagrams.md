# 08 — 流程圖（Flow Diagrams）

> 本文件是既有文字描述的視覺化補充，不是新規格。狀態機的權威定義仍是
> `docs/02-sdlc-workflow.md`（核心）與各模組的 `module.yaml`（模組擴充）；
> 這裡的圖若與文字描述不一致，以文字描述為準，並回頭修正本文件。

## 1. 系統協調拓樸（原圖，未變動）

> 對應 `docs/01-architecture.md` §1。畫的是「誰跟誰通訊」的靜態拓樸，
> 不分核心/模組——orchestrator 委派哪些子代理，取決於當時啟用了哪些模組。

```mermaid
flowchart TB
    Human["人類監督者<br/>（放行 gate / 回答 HUMAN-INPUT / 看報告）"]
    Jira["Jira（唯一事實來源）<br/>Epic / Story / Sub-task・狀態機・自訂欄位・留言"]
    Orch["Orchestrator（主代理）<br/>Claude Code main session<br/>（v3：每台機器一個，見第 6 節）"]
    GitHub["GitHub<br/>repo + Actions"]

    Human -->|Jira UI / 報告| Jira
    Jira -->|jira-skill（jira.py）| Orch
    Orch -->|PR / CI| GitHub

    Orch --> Analyst["需求分析代理"]
    Orch --> Dev["開發代理"]
    Orch --> Tester["測試代理"]
    Orch --> Reviewer["Reviewer（唯讀）"]
    Orch --> Reporter["Reporter（Haiku）"]
```

## 2. 核心狀態機（原始設計流程，未變動）

> 對應 `docs/02-sdlc-workflow.md` §2。**這是框架 v1 的核心骨架**——刻意
> 最小化，只有需求→開發→測試→Review 四段，任何模組都不能修改這張圖本身，
> 只能透過 hook「插入」新階段（見下一節）。

```mermaid
flowchart LR
    Backlog --> Refining
    Refining -->|G1| Ready
    Ready --> InProgress["In Progress"]
    InProgress --> Testing
    Testing --> InReview["In Review"]
    InReview -->|G2| Done

    Backlog -.-> Blocked
    Refining -.-> Blocked
    Ready -.-> Blocked
    InProgress -.-> Blocked
    Testing -.-> Blocked
    InReview -.-> Blocked
    Blocked -.->|Resume| Refining

    classDef gate fill:#f5e6a8,stroke:#8a6d00
```

## 3. 擴充後的完整流程（核心 + architecture 模組）

> 這張圖疊加了 `modules/architecture/`（已實作，`modules-enabled.yaml`
> 預設已啟用）帶入的
> `Designing` 階段與 `G1b` gate，對應 `modules/architecture/module.yaml` 的
> `hooks: post_ready → insert_stage`。**這是模組啟用後"實際跑的"流程**，
> 跟第 2 節的原始核心流程是兩回事——原始流程沒有消失，是被模組在
> `post_ready` 這個掛勾點插入了新階段。若停用 architecture 模組，流程會
> 回到第 2 節的樣子。

```mermaid
flowchart LR
    Backlog --> Refining
    Refining -->|G1| Designing["Designing<br/>(architect agent)"]
    Designing -->|G1b| Ready
    Ready --> InProgress["In Progress"]
    InProgress --> Testing
    Testing --> InReview["In Review"]
    InReview -->|G2| Done

    Backlog -.-> Blocked
    Refining -.-> Blocked
    Designing -.-> Blocked
    Ready -.-> Blocked
    InProgress -.-> Blocked
    Testing -.-> Blocked
    InReview -.-> Blocked
    Blocked -.->|Resume| Refining

    Designing -->|G1b 駁回| Designing

    classDef gate fill:#f5e6a8,stroke:#8a6d00
    classDef module fill:#dce8fa,stroke:#2c5c9e
    class Designing module
```

差異對照（相對於第 2 節原始流程）：

| 項目 | 核心（無模組） | + architecture 模組 |
|---|---|---|
| G1 放行後去哪 | 直接進 `Ready` | 先進 `Designing` |
| 新增 gate | 無 | `G1b`（Designing → Ready，manual） |
| 新增 agent | 無 | `architect`（見 `modules/architecture/agents/architect.md`） |
| developer 的輸入 | 需求規格 | 需求規格 + `docs/design/<KEY>.md` |
| reviewer 的輸入 | 需求規格 + PR diff | + `docs/design/<KEY>.md`（checklist 新增「Design conformance」段） |

## 4. Orchestrator 主迴圈（每個 session 的執行順序）

> 對應 `.claude/CLAUDE.md`「Main loop priority order」，目前只以文字列表
> 存在，這裡做成流程圖方便理解實際跑起來的優先序（單機 = lead + worker 全做；多機的角色分岔見第 5.3 節）。**這是單一 session
> 一輪 loop 內部的決策順序，不是狀態機**——每一輪都會重新從第 1 步跑起，
> 直到沒有工作或觸發 wrap-up 條件。

```mermaid
flowchart TD
    Start(["新一輪 loop"]) --> Blocked{"有 Blocked<br/>工單?"}
    Blocked -->|有,可解除| ResolveBlocked["嘗試解除"] --> Gate
    Blocked -->|有,不可解除| ConfirmNotified["確認人類已收到通知"] --> Gate
    Blocked -->|無| Gate

    Gate{"有 Awaiting<br/>Gate 工單?"}
    Gate -->|有| ProcessGate["處理 gate<br/>(auto: 驗證條件 / manual: 檢查人類留言)"]
    ProcessGate -->|G1 通過| UpdatePRD["委派 reporter<br/>更新 docs/PRD.md"] --> StaleLock
    ProcessGate -->|其他| StaleLock
    Gate -->|無| StaleLock

    StaleLock{"有過期鎖<br/>(>60min)?"}
    StaleLock -->|有| Recovery["執行 recovery 程序"] --> ReadyCheck
    StaleLock -->|無| ReadyCheck

    ReadyCheck{"WIP 未滿且有<br/>Ready 工單?"}
    ReadyCheck -->|有| DelegateDev["委派 developer<br/>(平行時用獨立 worktree)"] --> BacklogCheck
    ReadyCheck -->|無| BacklogCheck

    BacklogCheck{"有 Backlog<br/>且無 Ready 可做?"}
    BacklogCheck -->|有| DelegateAnalyst["委派 requirements-analyst"] --> WrapCheck
    BacklogCheck -->|無| WrapCheck

    WrapCheck{"達 wrap-up 條件<br/>或無工作?"}
    WrapCheck -->|是| End(["flush 到 Jira →<br/>session_end 事件 →<br/>session report"])
    WrapCheck -->|否| Start
```

## 5. v3：多 session 疊加圖

> 以下三張圖是 `docs/09-multi-session.md` 的視覺化；單機模式就是只有一個 session、它自動是 lead，圖退化成第 4 節。

### 5.1 認領（claim）流程——為什麼兩台同時搶不會撞單

```mermaid
sequenceDiagram
    participant A as 機器 m1 的 session
    participant B as 機器 m2 的 session
    participant G as GitHub（遠端 repo）
    A->>G: ls-remote claim/*（WIP 檢查）
    B->>G: ls-remote claim/*（WIP 檢查）
    A->>G: push 空 commit → claim/PROJ-7
    B->>G: push 另一個空 commit → claim/PROJ-7
    G-->>A: 成功（分支建立）
    G-->>B: 拒絕（non-fast-forward）→ exit 2，換下一張
    loop 工作中
        A->>G: heartbeat（fast-forward 新 commit）
    end
    A->>G: release（刪除 claim/PROJ-7）
```

### 5.2 lead 租約與接手

```mermaid
flowchart TD
    S(["/sdlc:start"]) --> I{"identity_check 通過?"}
    I -->|否| X(["拒絕啟動，回報錯誤"])
    I -->|是| M["acquire _session-&lt;machine&gt;"]
    M -->|exit 2| X2(["同機器已有 session，停止"])
    M -->|ok| R{"--role worker?"}
    R -->|是| W["當 worker"]
    R -->|否| L["acquire _lead --steal-stale"]
    L -->|取得（沒人，或舊 lead 超過 15 分鐘沒心跳）| Lead["當 lead（兼 worker）"]
    L -->|被活著的 lead 持有| W
    Lead -->|heartbeat 得到 exit 4（被接手）| W
```

### 5.3 主迴圈依角色分岔（對應第 4 節）

```mermaid
flowchart TD
    Start(["新一輪 loop"]) --> HB["heartbeat：lead 心跳 _lead；所有人心跳自己的 claim"]
    HB --> Role{"我是 lead?"}
    Role -->|是| LeadWork["Blocked → Awaiting Gate → 過期 claim／恢復<br/>→ G2 合併（一次一張）→ housekeeping PR"] --> WorkerWork
    Role -->|否| WorkerWork
    WorkerWork["認領可做的逐票工作<br/>（Ready／Designing／Refining／被退回）<br/>WIP 未滿才接"] --> Delegate["委派子代理 → 驗證 → 推進狀態 → 事件"]
    Delegate --> Wrap{"達 wrap-up 或無工作?"}
    Wrap -->|否| Start
    Wrap -->|是| End(["寫回 Jira → release claims → flush 事件 → session 報告"])
```

## 6. 圖表維護規則

- 這些圖是文字文件的**衍生品**，不是額外規格來源。修改流程時，先改
  `docs/02-sdlc-workflow.md` 或對應模組的 `module.yaml`，再回來同步圖。
- 新模組若插入新階段（`hook: post_ready|pre_refine|post_done|on_blocked`
  的 `insert_stage`），比照第 3 節的做法，在本檔追加一節「核心 + 該模組」
  的疊加圖，**不要修改第 2 節的原始核心圖**——原始圖是理解「拿掉所有模組
  之後框架長什麼樣子」的基準線，必須保持不變。
