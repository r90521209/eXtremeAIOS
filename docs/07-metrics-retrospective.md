# 07 — 指標與回顧機制

> 目的：讓「框架運作得好不好」變成可觀測的事實，而非感覺；並提供漸進開放 auto gate 的數據依據。

## 1. 指標事件（event sourcing）

所有 agent 在關鍵動作發生時產生一行 JSON 事件（append-only，不修改歷史）。事件同時也是稽核軌跡。
v3 起**每張票每台機器一個檔**：`metrics/events/<KEY>.<machine>.jsonl`（lead 與 worker 都會替同一張票寫事件，只分「每張票」一檔還是會衝突，
第一次雙機測試就發生了）；session 級事件（`session_start`／`session_end` 等）寫進
`metrics/events/_session-<machine>.jsonl`。兩台機器因此不會編輯同一個檔，不再有 v2 的「兩個 metrics 分支互相衝突」。

### 事件 schema

```json
{
  "ts": "2026-07-08T10:23:45Z",
  "event": "stage_transition",
  "ticket": "PROJ-42",
  "agent": "m1/orch-20260708-a3f2",
  "machine": "m1",
  "session": "orch-20260708-a3f2",
  "data": { }
}
```

`ts` 為 ISO 8601 UTC；`ticket` 在 session 級事件為 `null`；`data` 依事件類型而定。

### 核心事件類型

| event | data 內容 | 由誰發 |
|-------|-----------|--------|
| `session_start` / `session_end` | role(lead/worker/solo)、tokens_estimate、tickets_touched | orchestrator |
| `lead_acquired` / `lead_lost` | previous（接手時）| orchestrator |
| `claim_acquired` / `claim_released` | — | worker |
| `claim_lost` | reason(taken_over/global_wip) | worker |
| `claim_reaped` | was_machine, was_session | lead |
| `stage_transition` | from, to | orchestrator |
| `gate_review` | gate, mode(auto/manual), result(approved/rejected), criteria_results, approvals（人數）| lead |
| `reopen` | stage, reason_summary | orchestrator |
| `human_intervention` | kind(gate_reject/human_input_answer/manual_fix), ticket | orchestrator |
| `escalation_used` | reason, outcome（**機器身分在 `machine` 欄位**，Opus 額度按它計）| orchestrator |
| `blocked` / `unblocked` | reason | orchestrator |
| `error` | summary | 任何 agent |

模組可依 module.yaml 宣告新增事件類型（例：architecture 模組的 `design_completed`、`design_rejected`），
命名一律 lower_snake_case，schema 必須相容。

### 如何寫入（`scripts/emit_event.py` + `scripts/housekeeping.py`）

**不要手寫 JSON，也不要用 shell heredoc 追加**。v2 的做法（Write 一個暫存檔再 `cat >> events.jsonl`）會在
Windows 上反覆跳確認提示，且所有 session 寫同一個檔。v3：

```
python scripts/emit_event.py stage_transition --ticket PROJ-42 --machine m1 --session <S> from=Ready to="In Progress"
python scripts/emit_event.py session_start --machine m1 --session <S> role=worker
```

- 指令列只有 `key=value`（數字／true／false／null 會被解析，其餘為文字），**沒有大括號與引號組合**，所以不會觸發
  shell 安全啟發式，一條 `Bash(python scripts/emit_event.py *)` 規則即可涵蓋。
- 事件進入**未追蹤的本機緩衝** `.tmp/events/<KEY>.<machine>.jsonl`：不會被切換分支影響，也不可能混進某張 story 的 diff。
- 在釋放 claim 時、以及 session 收尾時，執行
  `python scripts/housekeeping.py flush --machine m1 --session <S>`：它在**獨立的 git worktree**（`.tmp/hk-<machine>`）
  上建立分支 `hk/<machine>-<session>`，把緩衝追加進 `metrics/events/`，通過白名單防護（只允許 `metrics/`、
  `docs/PRD.md`、`docs/design/*.{md,html}`、`docs/session-report-*.md`）後 push 並開 PR，成功才清空緩衝。
  因為不碰共用的工作目錄，v2 規則 4e／7b／7c 描述的「housekeeping 提交落在 story 分支」整類失誤不再可能發生。
- lead 依 CLAUDE.md 規則 4c 合併這些 housekeeping PR（單機模式就是同一個 session 自己合併）。

沿用 v2 的舊檔：升級後 `metrics/events.jsonl`（若存在）保留為唯讀歷史，reporter 與 `events/` 一併讀取。

## 2. 派生指標（週回顧時由 reporter 聚合）

| 指標 | 定義 | 健康方向 |
|------|------|----------|
| **一次通過率** | reopen=0 就到 Done 的 Story ÷ 完成 Story 數 | ↑，目標 ≥ 70% |
| **人工介入率** | human_intervention 次數 ÷ 完成 Story 數 | ↓（gate 全 manual 期間扣除例行放行） |
| **階段停留時間** | 各狀態的中位停留時長 | 發現瓶頸用 |
| **Gate 駁回率** | rejected ÷ (approved+rejected)，分 gate 統計 | ↓；連續低駁回是開 auto 的依據（docs/06 §5） |
| **Escalation 頻率** | escalation_used ÷ 完成 Story 數 | 穩定低值；飆高=Story 太大或需求品質差 |
| **Silent failure 檢查** | 存在 >3 天無事件且非 Done/Backlog 的工單數 | **必須為 0**，>0 直接列入報告紅色區 |
| **Token 效率** | session tokens_estimate ÷ 該 session 完成的階段轉換數 | 趨勢觀察 |
| **每機器拆分**（v3） | 以上各項依 `machine` 欄位分組；另列各機器高階模型使用次數對 `max_uses_per_week` | 發現某台機器長期卡關或額度吃緊 |
| **claim 健康度**（v3） | `claim_lost`、`claim_reaped` 次數；`stale` 回收次數 | 應接近 0；偏高＝session 常死或心跳太稀 |

## 3. 週回顧流程

每週（或每完成一個 Epic）由人類觸發 `/sdlc:report weekly`（lead 執行）：

1. reporter（Haiku）聚合 `metrics/events/*.jsonl`（與舊的 `events.jsonl`，若存在） → 產出 `metrics/retro-<date>.md`（模板：templates/retro-report.md）
2. 內容：指標表 + 趨勢對比上週 + 紅色區（silent failure、長期 Blocked、escalation 失敗）+ **流程改善建議**（例：某類 Story 反覆 reopen → 建議需求模板加一節）
3. 人類裁決建議 → 採納的落實為文件/config 修改並 commit
4. 回顧報告本身入 git，形成框架演化史

## 4. 「運作良好」的判定基準（初始值，可調）

- 一次通過率 ≥ 70% 且趨勢不降
- Silent failure = 0
- 人工介入率逐週下降（排除 manual gate 例行放行）
- 每張 Story 的端到端時間中位數穩定或下降
- 高階模型用量佔比 < 5%（token 估計），且每台機器每週不超過 `max_uses_per_week`

連續 4 週達標 → 框架進入穩定狀態，可依 docs/06 §5 推進 auto gate。
